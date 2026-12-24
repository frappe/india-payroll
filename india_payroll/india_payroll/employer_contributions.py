"""Statutory employer contributions, for both the salary slip and CTC.

Each statute exposes ``get_employer_contributions()`` returning
``{salary_component: amount}``. Adding one means a function and a registry
entry; neither hook below changes.
"""

import frappe
from frappe.utils import flt
from hrms.payroll.doctype.salary_structure_assignment.salary_structure_assignment import PERIODS_PER_YEAR

from india_payroll.india_payroll import epf, esi, lwf
from india_payroll.india_payroll.utils import append_component_row, get_slip_ssa_values

CONTRIBUTION_SOURCES = (
	esi.get_employer_contributions,
	epf.get_employer_contributions,
	lwf.get_employer_contributions,
)

LEFT_OUT_OF_OFFER = (epf.EDLI_COMPONENT, epf.EPF_ADMIN_COMPONENT)

# assignment fields the sources read
CONFIG_FIELDS = (
	"is_person_with_disability",
	"epf_applicable",
	"contribute_on_actual_pf_wage",
	"eps_member",
	"employment_state",
	"lwf_exempted",
)


def compute_employer_contributions(earnings, config, *, paid_field="amount", company=None) -> dict:
	"""Every employer contribution for these earnings, keyed by component.

	Eligibility always reads ``default_amount``. The paid wage differs by
	context, so the caller names the field.
	"""
	amounts = {}
	for get_contributions in CONTRIBUTION_SOURCES:
		amounts.update(get_contributions(earnings, config, paid_field=paid_field, company=company))
	return amounts


def apply_regional_ctc_components(assignment, rows_by_type, data) -> None:
	"""Regional CTC hook -- without it, CTC understates the employer's cost."""
	earnings = rows_by_type.get("earnings") or []
	config = frappe._dict({field: assignment.get(field) for field in CONFIG_FIELDS})
	payroll_frequency = frappe.get_cached_value(
		"Salary Structure", assignment.salary_structure, "payroll_frequency"
	)
	config.update(
		# set for CTC only: a cost not due every period is spread over the year
		periods_per_year=PERIODS_PER_YEAR.get(payroll_frequency, 12),
		start_date=data.get("start_date"),
		end_date=data.get("end_date"),
		date_of_birth=_get_date_of_birth(assignment.employee),
	)
	# an assignment evaluates a full cycle, so full-cycle wage is the paid wage
	contributions = compute_employer_contributions(
		earnings, config, paid_field="default_amount", company=assignment.company
	)

	for component, amount in contributions.items():
		assignment.upsert_employer_contribution(rows_by_type, data, component, amount)


def _get_date_of_birth(employee):
	# a Job Offer prices an unsaved Employee document, not a saved one's name
	if isinstance(employee, str):
		return frappe.get_cached_value("Employee", employee, "date_of_birth")
	return employee.get("date_of_birth") if employee else None


def set_slip_employer_contributions(doc) -> None:
	"""Write the employer's statutory cost onto the salary slip.

	Informational only -- never affects gross, deduction or net pay.
	"""
	if not doc.salary_structure:
		return

	config = get_slip_ssa_values(doc, list(CONFIG_FIELDS))
	joining_date, relieving_date, date_of_birth = frappe.get_cached_value(
		"Employee", doc.employee, ["date_of_joining", "relieving_date", "date_of_birth"]
	)
	config.update(
		start_date=doc.start_date,
		end_date=doc.end_date,
		joining_date=joining_date,
		relieving_date=relieving_date,
		date_of_birth=date_of_birth,
	)
	amounts = compute_employer_contributions(doc.earnings, config, company=doc.company)

	for component, amount in amounts.items():
		doc.employer_contributions = [
			row for row in doc.employer_contributions if row.salary_component != component
		]
		if flt(amount) > 0 and frappe.db.exists("Salary Component", component):
			append_component_row(doc, "employer_contributions", component, amount)


def get_components_left_out_of_offer() -> tuple[str, ...]:
	return LEFT_OUT_OF_OFFER
