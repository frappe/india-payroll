import frappe


def execute():
	"""Professional Tax is deductible from salary income under Section 16(iii) in the old regime."""
	if frappe.db.exists("Salary Component", "Professional Tax"):
		frappe.db.set_value("Salary Component", "Professional Tax", "exempted_from_income_tax", 1)
