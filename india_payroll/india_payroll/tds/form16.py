"""Form 16 records: the annual salary and tax figures of each employee.

Part A (the TDS certificate) comes from TRACES and Part B (the salary and tax
statement) goes with it. Neither can be fetched from here yet, so both are attached by
hand.
"""

import frappe
from frappe import _
from frappe.utils import flt

from india_payroll import telemetry


@frappe.whitelist()
def create_forms_for_return(return_name: str) -> int:
	"""Create a Form 16 record for each employee in a filed Q4 TDS Return."""
	ret = frappe.get_doc("TDS Return", return_name)
	ret.check_permission("write")
	if ret.quarter != "Q4":
		frappe.throw(_("Form 16 is generated from the Q4 return (which carries the annual annexure)."))

	created = 0
	for row in _salary_annexure(ret):
		if frappe.db.exists("Form 16", {"employee": row["employee"], "financial_year": ret.financial_year}):
			continue
		doc = frappe.get_doc(
			{
				"doctype": "Form 16",
				"employee": row["employee"],
				"pan": row["pan"],
				"company": ret.company,
				"tan": ret.tan,
				"financial_year": ret.financial_year,
				"tds_return": ret.name,
				"gross_salary": flt(row["gross_salary"]),
				"total_taxable_income": flt(row["taxable_income"]),
				"total_tax_deducted": flt(row["total_tax"]),
			}
		)
		doc.insert()
		created += 1

	if created:
		telemetry.on_form16_created(created)
	return created


def _salary_annexure(doc) -> list[dict]:
	"""Annual taxable salary + total tax per employee, from the latest Q4 slip."""
	annexure = []
	employees = list({d.employee for d in doc.deductees if d.employee})
	if not employees:
		return annexure

	fy_start, fy_end = frappe.db.get_value(
		"Fiscal Year", doc.financial_year, ["year_start_date", "year_end_date"]
	)

	for employee in employees:
		latest = frappe.get_all(
			"Salary Slip",
			filters={
				"employee": employee,
				"company": doc.company,
				"docstatus": 1,
				"start_date": [">=", fy_start],
				"end_date": ["<=", fy_end],
			},
			fields=["employee_name", "annual_taxable_amount", "total_income_tax", "gross_year_to_date"],
			order_by="end_date desc",
			limit=1,
		)
		if not latest:
			continue
		slip = latest[0]
		pan = frappe.db.get_value("Employee", employee, "pan_number")
		annexure.append(
			{
				"employee": employee,
				"name": slip.employee_name,
				"pan": (pan or "").strip().upper(),
				"gross_salary": flt(slip.gross_year_to_date),
				"taxable_income": flt(slip.annual_taxable_amount),
				"total_tax": flt(slip.total_income_tax),
			}
		)
	return annexure
