"""TDS challan lookups on TRACES, through Sandbox.

Sandbox logs in to TRACES as the deductor with the TAN's TRACES password and hands
back a short-lived deductor session. The challan calls carry that session's token,
which identifies the TAN. We keep the tokens in the site cache until they expire and
never store the password.

    POST /tds/traces/deductors/authenticate                -> deductor session for a TAN
    POST /tds/traces/deductors/refresh                     -> renew the session
    POST /tds/compliance/traces/deductors/challan          -> one challan by BSR, serial, date
    POST /tds/compliance/traces/deductors/challans/search  -> challans by deposit date range

A challan the bank has not reported to the department is missing here as well,
which is what leaves a CSI empty and fails the FVU. Checking before filing
catches that while there is still time to take it up with the bank.
"""

import time
from datetime import datetime

import frappe
from frappe import _
from frappe.utils import add_months, flt, get_last_day, getdate, now_datetime

from india_payroll.india_payroll.tds.csi import IST, _epoch_ms, get_csi_date_range
from india_payroll.india_payroll.tds.sandbox_client import SandboxAPIError
from india_payroll.india_payroll.tds.validators import validate_tan

TRACES_AUTH_ENDPOINT = "tds/traces/deductors/authenticate"
TRACES_REFRESH_ENDPOINT = "tds/traces/deductors/refresh"
CHALLAN_ENDPOINT = "tds/compliance/traces/deductors/challan"
CHALLAN_SEARCH_ENDPOINT = "tds/compliance/traces/deductors/challans/search"
TRACES_AUTH_ENTITY = "in.co.sandbox.tds.compliance.traces.authentication.request"
CHALLAN_ENTITY = "in.co.sandbox.tds.compliance.challan.request"
CHALLAN_SEARCH_ENTITY = "in.co.sandbox.tds.compliance.challan.search"
SEARCH_PAGE_SIZE = 50
NOT_FOUND = "Not Found"
EXPIRY_MARGIN_MS = 60_000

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
	"""There is no usable TRACES session for the TAN, so the password is needed."""


def start_traces_session(client, tan: str, password: str) -> None:
	"""Log in to TRACES as the deductor and keep the session's tokens."""
	tan = validate_tan(tan, "TAN")
	if not password:
		frappe.throw(_("Enter the TRACES password for TAN {0}.").format(tan))

	try:
		response = client.request(
			"POST",
			TRACES_AUTH_ENDPOINT,
			json_body={"@entity": TRACES_AUTH_ENTITY, "tan": tan, "password": password},
		)
	except SandboxAPIError as e:
		if "invalid credentials" in str(e).lower():
			raise TracesCredentialsRequired(
				_("TRACES rejected the password for TAN {0}. Enter the current one.").format(tan)
			) from e
		raise
	_save_session(tan, _data(response))


def end_traces_session(tan: str) -> None:
	frappe.cache.delete_value(_session_key(tan))


def fetch_challan(client, tan: str, bsr_code: str, challan_serial: str, paid_date, **log) -> dict | None:
	"""The challan as TRACES has it, or None when TRACES has no such challan."""
	try:
		response = _traces_request(
			client,
			tan,
			CHALLAN_ENDPOINT,
			{
				"@entity": CHALLAN_ENTITY,
				"bsr_code": normalize_bsr(bsr_code),
				"challan_serial": normalize_serial(challan_serial),
				"paid_date_epoch": _epoch_ms(paid_date),
			},
			**log,
		)
	except SandboxAPIError as e:
		if "challan not found" in str(e).lower():
			return None
		raise
	return _data(response)


def search_challans(client, tan: str, from_date, to_date, **log) -> list[dict]:
	"""Every challan TRACES has for the TAN with a deposit date in the range, across all pages."""
	challans = []
	page = 0
	while True:
		response = _traces_request(
			client,
			tan,
			CHALLAN_SEARCH_ENDPOINT,
			{
				"@entity": CHALLAN_SEARCH_ENTITY,
				"from_date_epoch": _epoch_ms(from_date),
				"to_date_epoch": _epoch_ms(to_date),
				"page_number": page,
				"page_size": SEARCH_PAGE_SIZE,
			},
			**log,
		)
		data = _data(response)
		challans.extend(data.get("data") or [])
		page += 1
		if page >= (data.get("totalPages") or 0):
			return challans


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


def _traces_request(client, tan: str, endpoint: str, body: dict, **log) -> dict:
	tan = validate_tan(tan, "TAN")
	session = _active_session(client, tan)
	try:
		response = client.request(
			"POST", endpoint, json_body=body, authorization=session["access_token"], **log
		)
	except SandboxAPIError as e:
		if not _is_session_rejection(e):
			raise
		end_traces_session(tan)
		if not session.get("used"):
			raise
		raise TracesCredentialsRequired(
			_("The TRACES session for TAN {0} has ended. Enter the TRACES password to continue.").format(tan)
		) from e

	if not session.get("used"):
		session["used"] = True
		_cache_session(tan, session)
	return response


def _active_session(client, tan: str) -> dict:
	"""The TAN's session, renewed when its access token has run out, or asks for the password."""
	session = frappe.cache.get_value(_session_key(tan))
	now = _now_ms()
	if session and session["access_token_expiry"] > now + EXPIRY_MARGIN_MS:
		return session

	if session and session["refresh_token_expiry"] > now + EXPIRY_MARGIN_MS:
		try:
			response = client.request("POST", TRACES_REFRESH_ENDPOINT, authorization=session["refresh_token"])
		except SandboxAPIError as e:
			if not _is_session_rejection(e):
				raise
		else:
			return _save_session(tan, _data(response), used=session.get("used"))

	end_traces_session(tan)
	raise TracesCredentialsRequired(_("Enter the TRACES password for TAN {0} to check challans.").format(tan))


def _save_session(tan: str, data: dict, used: bool = False) -> dict:
	if not data.get("access_token") or not data.get("refresh_token"):
		frappe.throw(_("Sandbox did not return a TRACES session for TAN {0}.").format(tan))

	session = {
		"access_token": data["access_token"],
		"refresh_token": data["refresh_token"],
		"access_token_expiry": int(data.get("access_token_expiry") or 0),
		"refresh_token_expiry": int(data.get("refresh_token_expiry") or 0),
		"used": bool(used),
	}
	_cache_session(tan, session)
	return session


def _cache_session(tan: str, session: dict) -> None:
	ttl = (max(session["access_token_expiry"], session["refresh_token_expiry"]) - _now_ms()) // 1000
	if ttl > 0:
		frappe.cache.set_value(_session_key(tan), session, expires_in_sec=ttl)


def _session_key(tan: str) -> str:
	return f"india_payroll:traces_session:{tan}"


def _is_session_rejection(error: SandboxAPIError) -> bool:
	message = str(error).lower()
	return "(401)" in message or "(403)" in message


def _now_ms() -> int:
	return int(time.time() * 1000)


def _data(response) -> dict:
	if not isinstance(response, dict):
		return {}
	return response.get("data") or {}


def normalize_bsr(value) -> str:
	return str(value or "").strip().zfill(7)


def normalize_serial(value) -> str:
	return str(value or "").strip().zfill(5)


def paid_date(challan: dict):
	"""The deposit date of a TRACES challan, on the IST calendar."""
	epoch = challan.get("paid_date_epoch")
	if epoch is None:
		return None
	return datetime.fromtimestamp(epoch / 1000, tz=IST).date()


def challan_key(bsr_code, challan_serial, deposit_date) -> tuple:
	return normalize_bsr(bsr_code), normalize_serial(challan_serial), getdate(deposit_date)


def traces_key(challan: dict) -> tuple:
	return challan_key(challan.get("bsr_code"), challan.get("challan_serial"), paid_date(challan))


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

	consumption = challan.get("consumption_details") or {}
	values.update(
		traces_status=challan.get("status") or "",
		traces_cin=challan.get("challan_identification_number"),
		traces_amount=flt(challan.get("total_amount")),
		traces_claimed_amount=flt(consumption.get("claimed_amount")),
		traces_available_amount=flt(consumption.get("available_amount")),
	)
	return values


def new_challan_values(challan: dict) -> dict:
	"""TDS Challan fields for a challan found on TRACES but not yet recorded."""
	breakdown = challan.get("tax_breakdown") or []
	values = {
		"challan_date": paid_date(challan),
		"bsr_code": normalize_bsr(challan.get("bsr_code")),
		"challan_serial_no": normalize_serial(challan.get("challan_serial")),
		"deposit_amount": flt(challan.get("total_amount")),
		"tds_amount": sum(flt(row.get("tax_amount")) for row in breakdown),
		"surcharge_amount": sum(flt(row.get("surcharge")) for row in breakdown),
		"education_cess": sum(flt(row.get("cess")) for row in breakdown),
	}
	if challan.get("minor_head") in MINOR_HEADS:
		values["minor_head"] = MINOR_HEADS[challan["minor_head"]]
	values.update(traces_values(challan))
	return values


def challan_sections(challan: dict) -> list[str]:
	breakdown = challan.get("tax_breakdown") or []
	sections = [str(row["section"]).strip() for row in breakdown if row.get("section")]
	if not sections and challan.get("section_code"):
		sections = [str(challan["section_code"]).strip()]
	return sections


def tds_type(challan: dict) -> str | None:
	"""Salary or Non-salary when every section on the challan is one kind, else Hybrid."""
	sections = [*challan_sections(challan), str(challan.get("section_code") or "").strip()]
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
		"deposit_date": paid_date(challan),
		"amount": flt(challan.get("total_amount")),
		"cin": challan.get("challan_identification_number"),
		"status": challan.get("status"),
		"minor_head": challan.get("minor_head"),
		"section": ", ".join(challan_sections(challan)),
		"tds_type": tds_type(challan),
	}


@frappe.whitelist(methods=["POST"])
def set_traces_password(company: str, password: str) -> None:
	from india_payroll.india_payroll.tds.sandbox_client import SandboxTDSClient

	frappe.has_permission(
		"TDS Challan", "write", doc=frappe.get_doc({"doctype": "TDS Challan", "company": company}), throw=True
	)
	tan = frappe.db.get_value("Company", company, "tan")
	if not tan:
		frappe.throw(
			_("Company {0} has no TAN. Set it in the company's TDS Deductor Details.").format(company)
		)
	start_traces_session(SandboxTDSClient(), tan, password)
