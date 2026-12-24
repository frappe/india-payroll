import frappe


def execute():
	"""
	Create the Employer Labour Welfare Fund salary component.

	The employer's share had no component to sit on, so it was missing from the
	salary slip and CTC. Re-runnable: existing components are skipped.
	"""
	from india_payroll.install import create_lwf_components

	create_lwf_components()
	frappe.clear_cache(doctype="Salary Component")
