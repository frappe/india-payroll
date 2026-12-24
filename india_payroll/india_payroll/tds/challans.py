"""TDS challan lookups on TRACES.

Each call logs in to TRACES as the deductor, with the TAN's TRACES password in the call:

    POST /challans/lookup  -> one challan by BSR code, serial and date
    POST /challans/search  -> challans by deposit date range

Checking and importing are separate calls, so the password is kept, encrypted, in the
site cache for a few minutes. It is never stored in the database.

A challan the bank has not reported to the department is missing here as well,
which is what leaves a CSI empty and fails the FVU. Checking before filing
catches that while there is still time to take it up with the bank.
"""

import frappe
from frappe import _
from frappe.utils import add_months, flt, get_last_day, getdate, now_datetime
from frappe.utils.password import decrypt, encrypt

from india_payroll.india_payroll.tds.api_client import TDSAPIError, TDSClient
from india_payroll.india_payroll.tds.csi import get_csi_date_range
from india_payroll.india_payroll.tds.validators import validate_tan

NOT_FOUND = "Not Found"
PASSWORD_TTL = 15 * 60  # seconds

MINOR_HEADS = {
	"200": "TDS Payable by Taxpayer (200)",
	"400": "TDS Regular Assessment (400)",
}
# 192 and its FVU codes under the 1961 Act, 392 under the 2025 Act
SALARY_SECTIONS = {"192", "92A", "92B", "92C", "392"}
SALARY_TDS = "Salary"
HYBRID_TDS = "Hybrid"
NON_SALARY_TDS = "Non-salary"
TDS_TYPE_ORDER = (SALARY_TDS, HYBRID_TDS, NON_SALARY_TDS, None)


class TracesCredentialsRequired(frappe.ValidationError):
	"""There is no usable TRACES password for the TAN, so it must be asked for."""


def fetch_challan(client, tan: str, bsr_code: str, challan_serial: str, deposit_date, **log) -> dict | None:
	"""The challan as TRACES has it, or None when TRACES has no such challan."""
	return _traces_request(
		client,
		tan,
		"challans/lookup",
		{
			"bsr_code": normalize_bsr(bsr_code),
			"challan_serial": normalize_serial(challan_serial),
			"deposit_date": str(getdate(deposit_date)),
		},
		**log,
	).get("challan")


def search_challans(client, tan: str, from_date, to_date, **log) -> list[dict]:
	"""Every challan TRACES has for the TAN with a deposit date in the range."""
	return _traces_request(
		client,
		tan,
		"challans/search",
		{"from": str(getdate(from_date)), "to": str(getdate(to_date))},
		**log,
	)["challans"]


def get_search_range(company: str, financial_year: str, quarter: str) -> tuple:
	"""The quarter's last month is deposited in the month after it, even when no challan records that yet."""
	from india_payroll.india_payroll.tds.data_assembly import get_quarter_date_range

	start, end = get_csi_date_range(company, financial_year, quarter)
	return start, max(end, get_last_day(add_months(get_quarter_date_range(financial_year, quarter)[1], 1)))


def recorded_challan_keys(company: str) -> set:
	"""Challans already entered for the company, in any period, so they are not offered again."""
	return {
		challan_key(c.bsr_code, c.challan_serial_no, c.challan_date)
		for c in frappe.get_all(
			"TDS Challan",
			filters={"company": company, "docstatus": ("<", 2)},
			fields=["bsr_code", "challan_serial_no", "challan_date"],
		)
	}


def _traces_request(client, tan: str, path: str, body: dict, **log) -> dict:
	tan = validate_tan(tan, "TAN")
	password = _get_password(tan)
	if not password:
		raise TracesCredentialsRequired(
			_("Enter the TRACES password for TAN {0} to check challans.").format(tan)
		)
	try:
		return client.request("POST", path, {"tan": tan, "password": password, **body}, **log)
	except TDSAPIError as e:
		if e.code in ("password_invalid", "login_refused"):
			# Sent again, it would count towards the wrong logins that lock the account.
			forget_traces_password(tan)
		if e.code == "password_invalid":
			frappe.clear_last_message()  # the password prompt says it instead
			raise TracesCredentialsRequired(
				_("TRACES rejected the password for TAN {0}. Enter the current one.").format(tan)
			) from e
		raise


def _password_key(tan: str) -> str:
	return f"india_payroll:traces_password:{tan}"


def _get_password(tan: str) -> str | None:
	encrypted = frappe.cache.get_value(_password_key(tan), user=True, expires=True)
	return decrypt(encrypted) if encrypted else None


def keep_traces_password(tan: str, password: str) -> None:
	"""Keep the password for the user who typed it, long enough to check and then import."""
	frappe.cache.set_value(_password_key(tan), encrypt(password), user=True, expires_in_sec=PASSWORD_TTL)


def forget_traces_password(tan: str) -> None:
	frappe.cache.delete_value(_password_key(tan), user=frappe.session.user)


def normalize_bsr(value) -> str:
	return str(value or "").strip().zfill(7)


def normalize_serial(value) -> str:
	return str(value or "").strip().zfill(5)


def challan_key(bsr_code, challan_serial, deposit_date) -> tuple:
	return normalize_bsr(bsr_code), normalize_serial(challan_serial), getdate(deposit_date)


def traces_key(challan: dict) -> tuple:
	return challan_key(challan["bsr_code"], challan["challan_serial"], challan["deposit_date"])


def traces_values(challan: dict | None) -> dict:
	"""The TRACES fields a TDS Challan keeps, from a TRACES challan or its absence."""
	values = {"traces_checked_on": now_datetime()}
	if not challan:
		values.update(
			traces_status=NOT_FOUND,
			traces_cin=None,
			traces_amount=0,
			traces_claimed_amount=0,
			traces_available_amount=0,
		)
		return values

	amount = flt(challan["amount"])
	unclaimed = challan["status"] == "unclaimed"
	# TRACES gives no consumption for an unclaimed challan: all of it is available.
	consumption = challan.get("consumption") or {"available_amount": amount if unclaimed else 0}
	values.update(
		traces_status=challan["status"].upper(),
		traces_cin=challan["cin"],
		traces_amount=amount,
		traces_claimed_amount=flt(consumption.get("claimed_amount")),
		traces_available_amount=flt(consumption.get("available_amount")),
	)
	return values


def new_challan_values(challan: dict) -> dict:
	"""TDS Challan fields for a challan found on TRACES but not yet recorded."""
	breakup = challan.get("breakup") or []
	values = {
		"challan_date": getdate(challan["deposit_date"]),
		"bsr_code": normalize_bsr(challan.get("bsr_code")),
		"challan_serial_no": normalize_serial(challan.get("challan_serial")),
		"deposit_amount": flt(challan["amount"]),
		"tds_amount": sum(flt(row.get("tax")) for row in breakup),
		"surcharge_amount": sum(flt(row.get("surcharge")) for row in breakup),
		"education_cess": sum(flt(row.get("cess")) for row in breakup),
	}
	if challan.get("minor_head") in MINOR_HEADS:
		values["minor_head"] = MINOR_HEADS[challan["minor_head"]]
	values.update(traces_values(challan))
	return values


def challan_sections(challan: dict) -> list[str]:
	sections = [str(row["section"]).strip() for row in challan.get("breakup") or [] if row.get("section")]
	if not sections and challan.get("section"):
		sections = [str(challan["section"]).strip()]
	return sections


def tds_type(challan: dict) -> str | None:
	"""Salary or Non-salary when every section on the challan is one kind, else Hybrid."""
	sections = [*challan_sections(challan), str(challan.get("section") or "").strip()]
	salary = {s.upper() in SALARY_SECTIONS for s in sections if s}
	if not salary:
		return None
	if len(salary) > 1:
		return HYBRID_TDS
	return SALARY_TDS if True in salary else NON_SALARY_TDS


def summarize(challan: dict) -> dict:
	"""What the return's check dialog shows for a TRACES challan."""
	return {
		"bsr_code": normalize_bsr(challan.get("bsr_code")),
		"challan_serial": normalize_serial(challan.get("challan_serial")),
		"deposit_date": getdate(challan["deposit_date"]),
		"amount": flt(challan["amount"]),
		"cin": challan["cin"],
		"status": challan["status"].upper(),
		"minor_head": challan.get("minor_head"),
		"section": ", ".join(challan_sections(challan)),
		"tds_type": tds_type(challan),
	}


@frappe.whitelist(methods=["POST"])
def set_traces_password(company: str, password: str) -> None:
	frappe.has_permission(
		"TDS Challan", "write", doc=frappe.get_doc({"doctype": "TDS Challan", "company": company}), throw=True
	)
	tan = frappe.db.get_value("Company", company, "tan")
	if not tan:
		frappe.throw(
			_("Company {0} has no TAN. Set it in the company's TDS Deductor Details.").format(company)
		)
	keep_traces_password(tan, password)
