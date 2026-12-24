"""Build the Form 138 statement that the TXT and the defaults check are made from.

The API takes the facts as named fields: the deductor, the responsible person, and each
challan with its deductions. It works out line numbers, counts and totals itself. Codes
(state, section, deductor type, reason, minor head) are the ones in the annexures of
Protean's file format for Form 138. A value with no code there is refused, not guessed.
"""

import re

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate

from india_payroll.india_payroll.tds.csi import get_challan_rows
from india_payroll.india_payroll.tds.validators import NEW_ACT_FIRST_YEAR, QUARTERS, financial_year_start

DEFAULT_COUNTRY = "INDIA"
DEFAULT_DIALLING_CODE = "91"
BANK_CHALLAN = "C"

# Annexure 1 (and 5, for government deductors)
STATE_CODES = {
	"ANDAMAN AND NICOBAR ISLANDS": "01",
	"ANDHRA PRADESH": "02",
	"ARUNACHAL PRADESH": "03",
	"ASSAM": "04",
	"BIHAR": "05",
	"CHANDIGARH": "06",
	"DADRA AND NAGAR HAVELI AND DAMAN AND DIU": "07",
	"DELHI": "09",
	"GOA": "10",
	"GUJARAT": "11",
	"HARYANA": "12",
	"HIMACHAL PRADESH": "13",
	"JAMMU AND KASHMIR": "14",
	"KARNATAKA": "15",
	"KERALA": "16",
	"LAKSHWADEEP": "17",
	"MADHYA PRADESH": "18",
	"MAHARASHTRA": "19",
	"MANIPUR": "20",
	"MEGHALAYA": "21",
	"MIZORAM": "22",
	"NAGALAND": "23",
	"ODISHA": "24",
	"PONDICHERRY": "25",
	"PUNJAB": "26",
	"RAJASTHAN": "27",
	"SIKKIM": "28",
	"TAMIL NADU": "29",
	"TRIPURA": "30",
	"UTTAR PRADESH": "31",
	"WEST BENGAL": "32",
	"CHHATTISGARH": "33",
	"UTTARAKHAND": "34",
	"JHARKHAND": "35",
	"TELANGANA": "36",
	"LADAKH": "37",
	# The annexure uses an old name for one and misspells the other.
	"PUDUCHERRY": "25",
	"LAKSHADWEEP": "17",
	"LAKSHADWEEP ISLANDS": "17",
}

# Annexure 2: salary paid by the Union Government, another government, or anyone else.
# Whether staff of a statutory body, autonomous body or local authority are government
# employees is not something the deductor type tells.
SECTION_CODES = {"A": "1003", "S": "1001"} | dict.fromkeys("KMPTJBQF", "1002")

# Annexure 6
REASON_CODES = ("A", "C")

# Annexures 3 and 5 say which government deductors must give these.
STATE_CODE_REQUIRED = ("S", "E", "H", "N")
MINISTRY_CODE_REQUIRED = ("A", "D", "G")


def build_statement(doc, for_check: bool = False) -> dict:
	"""The statement for a TDS Return. `for_check` adds the facts only the defaults check takes."""
	deductor_type = _code(doc.deductor_type_code)
	section_code = _section_code(deductor_type)
	address = _address(doc, "deductor_")

	statement = {
		"deductor": {
			"name": _text(doc.deductor_name) or doc.company,
			"pan": doc.pan,
			"address": address,
			"email": _text(doc.deductor_email),
			"phone_country_code": _text(doc.deductor_contact_country_code) or DEFAULT_DIALLING_CODE,
			"phone_number": _phone(doc.deductor_contact_number),
			"deductor_type": deductor_type,
			"government_state_code": _state_code(doc.government_state_code, _("Government State Code")),
			"ministry_code": _text(doc.ministry_code),
			"ministry_name_other": _text(doc.ministry_name_other),
			"account_office_id": _text(doc.account_office_identification_number),
			"gstin": _text(doc.deductor_gstin),
		},
		"responsible_person": {
			"name": _text(doc.responsible_person_name),
			"designation": _text(doc.responsible_person_designation),
			"pan": _text(doc.responsible_person_pan),
			"address": {key: value or address[key] for key, value in _address(doc, "rp_").items()},
			"email": _text(doc.rp_email or doc.deductor_email),
			"phone_country_code": _text(doc.rp_contact_country_code or doc.deductor_contact_country_code)
			or DEFAULT_DIALLING_CODE,
			"phone_number": _phone(doc.rp_contact_number or doc.deductor_contact_number),
		},
		**_previous_statement(doc),
		"challans": [_challan(doc, challan, section_code, for_check) for challan in _challans(doc)],
	}
	return _without_blanks(statement)


def _address(doc, prefix: str) -> dict:
	return {
		"flat": _text(doc.get(f"{prefix}flat_door_block_number")),
		"post_office": _text(doc.get(f"{prefix}post_office")),
		"road": _text(doc.get(f"{prefix}road_street")),
		"area": _text(doc.get(f"{prefix}area_locality")),
		"district": _text(doc.get(f"{prefix}district")),
		"state": _state_code(doc.get(f"{prefix}state"), _("State")),
		"pincode": _text(doc.get(f"{prefix}postal_code")),
		"country": _text(doc.get(f"{prefix}country")) or DEFAULT_COUNTRY,
	}


def _challan(doc, challan, section_code: str, for_check: bool) -> dict:
	from india_payroll.india_payroll.tds.data_assembly import get_quarter_date_range

	rows = [row for row in doc.deductees if row.challan == challan.name]
	values = {
		"tax": _amount(_challan_tax(challan)),
		"interest": _amount(challan.interest),
		"fee": _amount(challan.fee),
		"others": _amount(challan.others),
		"entries": [_entry(row, challan, section_code, for_check) for row in rows],
	}
	if for_check and (used := previously_utilised(challan.name, doc.get("name"))):
		values["credit_used_elsewhere"] = _amount(used)

	if not flt(challan.deposit_amount):
		quarter_end = get_quarter_date_range(doc.financial_year, doc.quarter)[1]
		return {"nil_challan": True, "challan_date": str(quarter_end), **values}

	return {
		"nil_challan": False,
		"payment_mode": BANK_CHALLAN,
		"bsr_code": challan.bsr_code,
		"challan_serial_number": challan.challan_serial_no,
		"challan_date": _date(challan.challan_date),
		"minor_head": _minor_head(challan),
		**values,
	}


def _entry(row, challan, section_code: str, for_check: bool) -> dict:
	deducted, deposited = _payment_tax(row), _deposited(row)
	entry = {
		"pan": row.pan,
		"name": row.employee_name,
		"section_code": section_code,
		"deduction_deposited": deposited >= deducted,
		"date_of_payment": _date(row.date_of_payment),
		"amount_paid": _amount(row.amount_paid),
		"tax_deducted": _amount(deducted),
		"tax_deposited": _amount(deposited),
		"date_of_deduction": _date(row.date_of_deduction) if deducted else None,
		# The day the challan was paid, not the day the tax was deducted.
		"date_of_deposit": _date(challan.challan_date) if deposited else None,
		"reason_code": _reason_code(row),
		"certificate_number": _text(row.get("certificate_number")),
	}
	# An unticked box also means "not filled in", so only a ticked one is a fact.
	if for_check and cint(row.get("is_pan_operative")):
		entry["pan_operative"] = True
	return entry


# ------------------------------------------------------------------ codes
def _state_code(value, label: str) -> str | None:
	value = _text(value)
	if not value:
		return None
	if value in STATE_CODES.values():
		return value

	name = " ".join(re.sub(r"[^A-Z ]", " ", value.upper().replace("&", " AND ")).split())
	if name not in STATE_CODES:
		frappe.throw(
			_(
				"{0} '{1}' is not a state in the Form 138 format. Enter its full name, such as Karnataka."
			).format(label, value)
		)
	return STATE_CODES[name]


def _section_code(deductor_type: str | None) -> str | None:
	if not deductor_type:
		return None
	if deductor_type not in SECTION_CODES:
		frappe.throw(
			_(
				"Returns for Deductor Type {0} are not supported yet: Form 138 has separate section codes "
				"for government and other employees, and this type can have either."
			).format(deductor_type)
		)
	return SECTION_CODES[deductor_type]


def _reason_code(row) -> str | None:
	value = _text(row.get("reason_for_lower_deduction"))
	if not value:
		return None
	code = _code(value).upper()
	if code not in REASON_CODES:
		frappe.throw(
			_(
				"Row {0}: Reason for Lower Deduction '{1}' has no code in Form 138. Enter A for a "
				"certificate under section 395(1), or C for a higher rate because there is no PAN."
			).format(row.idx, value)
		)
	return code


def _minor_head(challan) -> str | None:
	match = re.search(r"\((\d{3})\)", challan.minor_head or "")
	return match[1] if match else None


def _code(value) -> str | None:
	"""'K' from 'K - Company'."""
	value = _text(value)
	return value.split(" - ", 1)[0].strip() if value else None


# ----------------------------------------------------- previous statement
def _previous_statement(doc) -> dict:
	"""Each Form 138 quotes the token number of the one filed before it."""
	if is_first_form_138_period(doc) or cint(doc.get("no_previous_statement")):
		return {"previous_statement_filed": False}

	token = _text(doc.previous_receipt_number)
	if not token:
		frappe.throw(
			_(
				"Enter the Previous Receipt Number: the token number of the last Form 138 filed for this "
				"TAN. If none was filed, tick 'No Earlier Form 138'."
			)
		)
	if not re.fullmatch(r"\d{15}", token):
		frappe.throw(_("Previous Receipt Number '{0}' must be a 15-digit token number.").format(token))
	return {"previous_statement_filed": True, "previous_receipt_number": token}


def is_first_form_138_period(doc) -> bool:
	return doc.quarter == "Q1" and financial_year_start(doc.financial_year) == NEW_ACT_FIRST_YEAR


def previous_quarter_token(doc) -> str | None:
	"""The token number of the return filed here for the quarter just before this one."""
	if is_first_form_138_period(doc):
		return None

	year, quarter = financial_year_start(doc.financial_year), QUARTERS.index(doc.quarter)
	wanted = (year, QUARTERS[quarter - 1]) if quarter else (year - 1, QUARTERS[-1])
	filed = frappe.get_all(
		"TDS Return",
		filters={
			"tan": doc.tan,
			"form_type": doc.form_type,
			"return_type": "Original",
			"quarter": wanted[1],
			"filing_status": ("in", ("Filed", "Accepted")),
			"token_number": ("is", "set"),
			"docstatus": ("<", 2),
		},
		fields=["financial_year", "token_number"],
	)
	return next((r.token_number for r in filed if financial_year_start(r.financial_year) == wanted[0]), None)


# ------------------------------------------------------------ completeness
def missing_details(doc) -> list[str]:
	"""Details Form 138 cannot go without, by the labels the form shows.

	The FVU would reject the statement for these only after the TXT and an OTP.
	"""
	deductor, person = _("Deductor"), _("Responsible Person")
	deductor_type = _code(doc.deductor_type_code)
	required = [
		(deductor, _("PAN"), doc.pan),
		(deductor, _("Deductor Type"), deductor_type),
		(deductor, _("Flat / Door / Block No."), doc.deductor_flat_door_block_number),
		(deductor, _("State"), doc.deductor_state),
		(deductor, _("PIN Code"), doc.deductor_postal_code),
		(deductor, _("Email"), doc.deductor_email),
		(deductor, _("Contact Number"), doc.deductor_contact_number),
		(person, _("Name"), doc.responsible_person_name),
		(person, _("Designation"), doc.responsible_person_designation),
		(person, _("PAN"), doc.responsible_person_pan),
	]
	if deductor_type in STATE_CODE_REQUIRED:
		required.append((deductor, _("Government State Code"), doc.government_state_code))
	if deductor_type in MINISTRY_CODE_REQUIRED:
		required.append((deductor, _("Ministry Code"), doc.ministry_code))
	return [f"{party}: {label}" for party, label, value in required if not _text(value)]


# ----------------------------------------------------------------- helpers
def _text(value) -> str | None:
	value = value.strip() if isinstance(value, str) else value
	return value or None


def _phone(value) -> str | None:
	"""At most 10 digits, without the country code."""
	return re.sub(r"\D", "", value or "")[-10:] or None


def _date(value) -> str | None:
	return str(getdate(value)) if value else None


def _amount(value) -> float:
	return flt(value, 2)


def _without_blanks(value):
	if isinstance(value, dict):
		return {k: _without_blanks(v) for k, v in value.items() if v is not None}
	if isinstance(value, list):
		return [_without_blanks(item) for item in value]
	return value


def _challans(doc) -> list:
	return get_challan_rows(doc.company, doc.financial_year, doc.quarter)


def _payment_tax(row) -> float:
	"""Tax a deduction contributes to its challan: TDS + surcharge + cess.

	Interest, fee and penalty sit in their own challan columns and are never part
	of the deductee-side total.
	"""
	return flt(row.tax_deducted) + flt(row.get("surcharge")) + flt(row.get("health_and_education_cess"))


def _deposited(row) -> float:
	return flt(row.get("tax_deposited")) or _payment_tax(row)


def _challan_tax(challan) -> float:
	"""The challan's tax component, excluding interest / fee / penalty / others."""
	return flt(challan.tds_amount) + flt(challan.surcharge_amount) + flt(challan.education_cess)


# ------------------------------------------------- challans vs deductions
def previously_utilised(challan: str, current_return: str | None = None) -> float:
	"""Tax already drawn from a challan by other *submitted* TDS Returns."""
	if not challan:
		return 0.0
	total = frappe.db.sql(
		"""
		SELECT SUM(
			IFNULL(d.tax_deducted, 0)
			+ IFNULL(d.surcharge, 0)
			+ IFNULL(d.health_and_education_cess, 0)
		)
		FROM `tabTDS Return Deductee` d
		INNER JOIN `tabTDS Return` r ON r.name = d.parent
		WHERE d.challan = %(challan)s
			AND r.docstatus = 1
			AND (%(current)s IS NULL OR r.name != %(current)s)
		""",
		{"challan": challan, "current": current_return},
	)
	return flt(total[0][0]) if total and total[0] else 0.0


def challan_payment_mismatches(doc) -> list[str]:
	"""Explain any disagreement between the challans and the deductions.

	A challan may hold *more* tax than the return draws from it — the balance simply
	stays available for another return. Only over-drawing is an error: previously
	utilised plus what this return allocates cannot exceed the tax actually deposited.
	"""
	allocated = {}
	for row in doc.deductees:
		entry = allocated.setdefault(row.challan or None, {"deducted": 0.0, "rows": 0})
		entry["deducted"] += _payment_tax(row)
		entry["rows"] += 1

	problems = []
	if unlinked := allocated.pop(None, None):
		problems.append(
			_("{0} deduction row(s) totalling {1} are not linked to any challan.").format(
				unlinked["rows"], unlinked["deducted"]
			)
		)

	for challan in _challans(doc):
		label = _("Challan {0} (BSR {1})").format(challan.challan_serial_no, challan.bsr_code)

		# An unused or partly used challan is legitimate, so only the total drawn
		# across returns is checked.
		entry = allocated.pop(challan.name, None) or {"deducted": 0.0, "rows": 0}
		earlier = previously_utilised(challan.name, doc.get("name"))
		available = _challan_tax(challan)
		drawn = earlier + entry["deducted"]

		if drawn - available > 1:
			problems.append(
				_(
					"{0}: only {1} of tax was deposited (TDS {2} + surcharge {3} + cess {4}), but {5} "
					"is being claimed against it — {6} already utilised by earlier returns plus {7} "
					"from the {8} deduction row(s) here. That is {9} too much."
				).format(
					label,
					available,
					flt(challan.tds_amount),
					flt(challan.surcharge_amount),
					flt(challan.education_cess),
					drawn,
					earlier,
					entry["deducted"],
					entry["rows"],
					drawn - available,
				)
			)

	for name, entry in allocated.items():
		problems.append(
			_("{0} deduction row(s) point at challan {1}, which is not in this quarter.").format(
				entry["rows"], name
			)
		)

	return problems
