# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

import frappe
from frappe.utils import flt, getdate

from india_payroll.india_payroll.company_settings import is_statutory_enabled
from india_payroll.india_payroll.utils import append_component_row, get_slip_ssa_values

LWF_SALARY_COMPONENT = "Labour Welfare Fund"
LWF_EMPLOYER_COMPONENT = "Employer Labour Welfare Fund"

# State-wise Labour Welfare Fund configuration (as of May 2026)
# Update this dict when the government notifies new rates and redeploy.

LWF_STATE_CONFIG = {
	# --- Monthly states ---
	"Haryana": {"employee": 34, "employer": 68, "frequency": "monthly"},
	"Kerala": {"employee": 50, "employer": 50, "frequency": "monthly"},
	"Punjab": {"employee": 5, "employer": 20, "frequency": "monthly"},
	"Chandigarh": {"employee": 5, "employer": 20, "frequency": "monthly"},
	# --- Half-yearly states (June + December) ---
	"Chhattisgarh": {"employee": 15, "employer": 45, "frequency": "half-yearly"},
	"Delhi": {"employee": 0.75, "employer": 2.25, "frequency": "half-yearly"},
	"Goa": {"employee": 60, "employer": 180, "frequency": "half-yearly"},
	"Gujarat": {"employee": 6, "employer": 12, "frequency": "half-yearly"},
	"Madhya Pradesh": {"employee": 10, "employer": 30, "frequency": "half-yearly"},
	"Maharashtra": {"employee": 25, "employer": 75, "frequency": "half-yearly"},
	"Odisha": {"employee": 20, "employer": 40, "frequency": "half-yearly"},
	"West Bengal": {"employee": 3, "employer": 30, "frequency": "half-yearly"},
	# --- Annual states (December only) ---
	"Andhra Pradesh": {"employee": 30, "employer": 70, "frequency": "annual"},
	"Karnataka": {"employee": 50, "employer": 100, "frequency": "annual"},
	"Tamil Nadu": {"employee": 20, "employer": 40, "frequency": "annual"},
	"Telangana": {"employee": 2, "employer": 5, "frequency": "annual"},
}

_HALF_YEARLY_MONTHS = frozenset({6, 12})  # June, December
_ANNUAL_MONTHS = frozenset({12})  # December only


def apply_lwf(doc, method=None) -> None:
	"""
	Salary Slip regional deduction hook (see apply_regional_deductions).

	Injects or removes the Labour Welfare Fund deduction based on:
	  • Whether LWF is enabled in Payroll Settings
	  • The employee's work state (from Salary Structure Assignment)
	  • The deduction month rule for that state's frequency
	  • Whether the employee is manually exempted (lwf_exempted field)

	The employer's share is written by ``employer_contributions``.
	"""
	if not is_statutory_enabled("lwf", doc.company):
		_remove_lwf_component(doc)
		return

	if not doc.salary_structure:
		return

	if not frappe.db.exists("Salary Component", LWF_SALARY_COMPONENT):
		frappe.msgprint(
			frappe._(
				"Salary Component <b>{0}</b> not found. "
				"Please reinstall the India Payroll app or create it manually."
			).format(LWF_SALARY_COMPONENT),
			indicator="orange",
			alert=True,
		)
		return

	ssa = get_slip_ssa_values(doc, ["employment_state", "lwf_exempted"])
	state_config = _get_applicable_state_config(ssa)

	if not state_config or not _is_deduction_month(state_config["frequency"], getdate(doc.start_date).month):
		# No LWF for this employee, or not a deduction month — remove any stale row
		_remove_lwf_component(doc)
		return

	employee_amount = flt(state_config["employee"], 2)
	_update_lwf_in_salary_slip(doc, employee_amount)


def get_employer_contributions(earnings, config, *, paid_field="amount", company=None) -> dict:
	"""Employer LWF, keyed by component. A flat amount per state, whatever the wage.

	Returns zero rather than omitting it, so a stale row gets cleared.

	A slip carries the full amount in the months it is due. CTC multiplies one
	period up to a year, so there (``periods_per_year`` is set) the yearly cost is
	spread evenly over the periods.
	"""
	state_config = _get_applicable_state_config(config) if is_statutory_enabled("lwf", company) else None
	if not state_config:
		return {LWF_EMPLOYER_COMPONENT: 0.0}

	amount = flt(state_config["employer"])
	frequency = state_config["frequency"]

	if periods_per_year := config.get("periods_per_year"):
		times_per_year = sum(_is_deduction_month(frequency, month) for month in range(1, 13))
		amount = amount * times_per_year / periods_per_year
	elif not _is_deduction_month(frequency, getdate(config.get("start_date")).month):
		amount = 0.0

	return {LWF_EMPLOYER_COMPONENT: amount}


def _get_applicable_state_config(ssa) -> dict | None:
	"""LWF rates for the assignment's state, or None if the state has no LWF or HR exempted the employee."""
	if ssa.get("lwf_exempted"):
		return None
	return LWF_STATE_CONFIG.get(ssa.get("employment_state"))


def _is_deduction_month(frequency: str, month: int) -> bool:
	"""Return True if `month` is a valid LWF deduction month for `frequency`."""
	if frequency == "monthly":
		return True
	if frequency == "half-yearly":
		return month in _HALF_YEARLY_MONTHS
	if frequency == "annual":
		return month in _ANNUAL_MONTHS
	return False


def _remove_lwf_component(doc) -> None:
	"""Remove the LWF salary component from deductions."""
	doc.deductions = [d for d in doc.deductions if d.salary_component != LWF_SALARY_COMPONENT]


def _update_lwf_in_salary_slip(doc, employee_amount: float) -> None:
	"""Replace any existing LWF deduction row with the flat amount for this period."""
	# Remove stale row first to avoid duplicates
	doc.deductions = [d for d in doc.deductions if d.salary_component != LWF_SALARY_COMPONENT]

	if employee_amount > 0:
		append_component_row(doc, "deductions", LWF_SALARY_COMPONENT, employee_amount)
