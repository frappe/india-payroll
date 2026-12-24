"""Shared validators and format helpers for the TDS filing feature."""

import re

import frappe
from frappe import _

PAN_PATTERN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
TAN_PATTERN = re.compile(r"^[A-Z]{4}[0-9]{5}[A-Z]$")

# Placeholders NSDL accepts in a deductee PAN column when a real PAN is unavailable.
PAN_PLACEHOLDERS = frozenset({"PANNOTAVBL", "PANAPPLIED", "PANINVALID"})

# The Income-tax Act 2025 renumbered the quarterly TDS/TCS statements with effect
# from 1 April 2026: 24Q -> 138, 26Q -> 140, 27Q -> 144, 27EQ -> 143.
# The new forms go with a "TY YYYY-YY" tax year.
NEW_ACT_FIRST_YEAR = 2026
FORM_CODES = {"24Q": "138", "26Q": "140", "27Q": "144", "27EQ": "143"}

# Quarter -> (month range within the Indian financial year Apr-Mar)
QUARTERS = ("Q1", "Q2", "Q3", "Q4")
QUARTER_MONTHS = {
	"Q1": (4, 5, 6),
	"Q2": (7, 8, 9),
	"Q3": (10, 11, 12),
	"Q4": (1, 2, 3),
}


def is_valid_pan(pan: str | None) -> bool:
	return bool(pan) and bool(PAN_PATTERN.match(pan.strip().upper()))


def is_valid_tan(tan: str | None) -> bool:
	return bool(tan) and bool(TAN_PATTERN.match(tan.strip().upper()))


def validate_pan(pan: str | None, label: str = "PAN") -> str:
	pan = (pan or "").strip().upper()
	if not is_valid_pan(pan):
		frappe.throw(_("{0} '{1}' is not a valid PAN (expected format AAAAA9999A).").format(label, pan))
	return pan


def validate_tan(tan: str | None, label: str = "TAN") -> str:
	tan = (tan or "").strip().upper()
	if not is_valid_tan(tan):
		frappe.throw(_("{0} '{1}' is not a valid TAN (expected format AAAA99999A).").format(label, tan))
	return tan


def is_valid_deductee_pan(pan: str | None) -> bool:
	pan = (pan or "").strip().upper()
	return is_valid_pan(pan) or pan in PAN_PLACEHOLDERS


def financial_year_start(fy: str) -> int:
	"""Return the starting calendar year of a financial-year label."""
	digits = re.findall(r"\d{4}", (fy or "").strip())
	if not digits:
		frappe.throw(_("Could not parse financial year from '{0}'.").format(fy))
	return int(digits[0])


def normalize_tax_year(fy: str) -> str:
	"""Return a tax year label, e.g. 'TY 2026-27'.

	Accepts '2026-27', '2026-2027', 'FY 2026-27' and ERPNext fiscal-year names.
	"""
	start = financial_year_start(fy)
	return f"TY {start}-{str((start + 1) % 100).zfill(2)}"


def uses_new_act(fy: str) -> bool:
	return financial_year_start(fy) >= NEW_ACT_FIRST_YEAR


def form_code(form_type: str, fy: str) -> str:
	"""Return the form's number in the given period."""
	if uses_new_act(fy):
		return FORM_CODES.get(form_type, form_type)
	return form_type
