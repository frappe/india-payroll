# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

import frappe
from erpnext.setup.doctype.employee.test_employee import make_employee
from frappe.utils import flt, getdate
from hrms.payroll.doctype.salary_slip.test_salary_slip import make_salary_component
from hrms.payroll.doctype.salary_structure.salary_structure import make_salary_slip
from hrms.payroll.doctype.salary_structure.test_salary_structure import (
	create_salary_structure_assignment,
	make_salary_structure,
)
from hrms.tests.utils import HRMSTestSuite

from india_payroll.india_payroll.esi import (
	EMPLOYEE_ESI_RATE,
	EMPLOYER_ESI_RATE,
	ESI_EMPLOYEE_COMPONENT,
	ESI_EMPLOYER_COMPONENT,
	ESI_WAGE_CEILING,
	ESI_WAGE_CEILING_DISABILITY,
	esi_wage,
	get_contribution_period_start,
	get_esi_split,
	is_esi_wage_component,
)
from india_payroll.india_payroll.report.esic_register import esic_register
from india_payroll.install import create_esi_components

# A single formula-based earning component used across all ESI tests.
# Using a dedicated component (not the shared "Basic Salary") prevents
# interference with other test suites that may set up "Basic Salary"
# with different settings.  The formula ``base`` ensures that when
# ``base=gross_pay`` on the SSA the slip's gross_pay equals gross_pay
# exactly — no extra HRA / Special Allowance rows that would inflate it.
_ESI_BASIC_COMPONENT = "ESI Test Basic"
_ESI_TEST_EARNINGS = [
	{
		"salary_component": _ESI_BASIC_COMPONENT,
		"abbr": "ESIB",
		"formula": "base",
		"type": "Earning",
		"amount_based_on_formula": 1,
		"depends_on_payment_days": 0,
	}
]

# A prorating earning (depends_on_payment_days=1) for LOP scenarios: its slip
# `amount` is reduced by payment days while `default_amount` stays at the full
# monthly value — exactly the case the ESI coverage test must handle.
_ESI_LOP_COMPONENT = "ESI LOP Basic"
_ESI_LOP_EARNINGS = [
	{
		"salary_component": _ESI_LOP_COMPONENT,
		"abbr": "ESILOP",
		"formula": "base",
		"type": "Earning",
		"amount_based_on_formula": 1,
		"depends_on_payment_days": 1,
	}
]

# Basic plus an allowance outside ESI wages: gross 25,000 crosses the ceiling
# while the ESI wage of 15,000 stays under it.
_ESI_HRA_COMPONENT = "ESI Test HRA"
_ESI_BASIC_AND_HRA_EARNINGS = [
	*_ESI_TEST_EARNINGS,
	{
		"salary_component": _ESI_HRA_COMPONENT,
		"abbr": "ESIHRA",
		"amount": 10_000,
		"type": "Earning",
		"depends_on_payment_days": 0,
	},
]

_ESI_FIXED_PAY_COMPONENT = "ESI Test Fixed Pay"
_ESI_FIXED_PAY_EARNINGS = [
	{
		"salary_component": _ESI_FIXED_PAY_COMPONENT,
		"abbr": "ESIFP",
		"formula": "base",
		"type": "Earning",
		"amount_based_on_formula": 1,
		"depends_on_payment_days": 0,
	}
]


class TestESI(HRMSTestSuite):
	def setUp(self):
		self.TEST_EMPLOYEE_EMAILS = [
			"test_esi_eligible@indiapayroll.com",
			"test_esi_exact_ceiling@indiapayroll.com",
			"test_esi_above_ceiling@indiapayroll.com",
			"test_esi_disability@indiapayroll.com",
			"test_esi_disability_above@indiapayroll.com",
			"test_esi_disabled_setting@indiapayroll.com",
			"test_esi_net_pay@indiapayroll.com",
			"test_esi_lop_eligibility@indiapayroll.com",
			"test_esi_lop_contribution@indiapayroll.com",
			"test_esi_missing_employer_component@indiapayroll.com",
			"test_esi_wage_basis@indiapayroll.com",
			"test_esi_no_wage_component@indiapayroll.com",
			"test_esi_period_raise@indiapayroll.com",
			"test_esi_period_new@indiapayroll.com",
			"test_esi_period_draft@indiapayroll.com",
			"test_esi_period_cancelled@indiapayroll.com",
			"test_esi_period_never_covered@indiapayroll.com",
			"test_esi_period_register@indiapayroll.com",
		]
		create_esi_components()
		self._ensure_esi_test_components()
		self._cleanup()

	def _ensure_esi_test_components(self):
		"""
		Ensure the ESI-specific salary components exist.
		Runs only when a component is absent so it is fast on subsequent runs.
		"""
		if not frappe.db.exists("Salary Component", _ESI_BASIC_COMPONENT):
			make_salary_component(_ESI_TEST_EARNINGS, False, ["_Test Company"])
		if not frappe.db.exists("Salary Component", _ESI_LOP_COMPONENT):
			make_salary_component(_ESI_LOP_EARNINGS, False, ["_Test Company"])
		if not frappe.db.exists("Salary Component", _ESI_HRA_COMPONENT):
			make_salary_component(_ESI_BASIC_AND_HRA_EARNINGS, False, ["_Test Company"])
		if not frappe.db.exists("Salary Component", _ESI_FIXED_PAY_COMPONENT):
			make_salary_component(_ESI_FIXED_PAY_EARNINGS, False, ["_Test Company"])

	def _cleanup(self):
		"""
		Delete salary slips and structure assignments for every test employee
		so that tests are fully re-runnable without leaving stale data.
		"""
		for email in self.TEST_EMPLOYEE_EMAILS:
			# Salary Slip stores employee_name which equals the email in test fixtures
			frappe.db.delete("Salary Slip", {"employee_name": email})
			# Salary Structure Assignment uses the employee docname
			emp = frappe.db.get_value("Employee", {"employee_name": email}, "name")
			if emp:
				frappe.db.delete("Salary Structure Assignment", {"employee": emp})

	def _make_salary_slip(
		self,
		email: str,
		structure_name: str,
		gross_pay: float,
		posting_date: str = "2026-04-01",
		start_date: str = "2026-04-01",
		end_date: str = "2026-04-30",
		gender: str = "Male",
		earnings: list | None = None,
	):
		"""
		Create a salary slip whose gross_pay is exactly `gross_pay`.

		The salary structure contains only the ESI-specific "ESI Test Basic"
		component (formula: ``base``) with no HRA, Special Allowance or other
		earnings that would inflate the gross beyond the intended value.  The
		SSA ``base`` is set to ``gross_pay``, so the slip's gross equals
		``gross_pay`` naturally without any manual row override.

		Deductions are also omitted from the structure so that Professional
		Tax, TDS, etc. cannot affect net_pay assertions in ESI tests.
		"""
		employee = make_employee(email, company="_Test Company", gender=gender)

		# Do NOT pass employee= here; we create the SSA ourselves below with
		# the correct base so make_salary_structure never auto-creates one at
		# the 50,000 default.
		salary_structure = make_salary_structure(
			structure_name,
			"Monthly",
			company="_Test Company",
			currency="INR",
			earnings=earnings or _ESI_TEST_EARNINGS,
			deductions=[],
		)

		create_salary_structure_assignment(
			employee,
			salary_structure.name,
			from_date=start_date,
			company="_Test Company",
			base=gross_pay,
		)

		salary_slip = make_salary_slip(
			salary_structure.name,
			employee=employee,
			posting_date=posting_date,
		)
		salary_slip.start_date = start_date
		salary_slip.end_date = end_date

		return employee, salary_slip

	def _set_ssa(self, employee: str, values: dict) -> str:
		"""Set India Payroll statutory config on the employee's salary structure assignment."""
		ssa = frappe.db.get_value(
			"Salary Structure Assignment", {"employee": employee}, "name", order_by="from_date desc"
		)
		frappe.db.set_value("Salary Structure Assignment", ssa, values)
		return ssa

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_eligible_employee_esi_applied(self):
		"""
		An employee whose gross wages are below the ₹21,000 ceiling should
		have an employee ESI deduction row (0.75% of gross) and an employer
		contribution row (3.25% of gross) injected on the salary slip.
		"""
		gross = 15_000.0
		_, salary_slip = self._make_salary_slip(
			"test_esi_eligible@indiapayroll.com",
			"Test ESI Eligible Structure",
			gross,
		)
		salary_slip.insert()

		emp_rows = [d for d in salary_slip.deductions if d.salary_component == ESI_EMPLOYEE_COMPONENT]

		self.assertEqual(len(emp_rows), 1, "Employee ESI deduction row must be present")

		self.assertAlmostEqual(emp_rows[0].amount, flt(gross * EMPLOYEE_ESI_RATE, 2), places=2)  # 112.50

		employer_rows = [
			d for d in salary_slip.employer_contributions if d.salary_component == ESI_EMPLOYER_COMPONENT
		]
		self.assertEqual(len(employer_rows), 1, "Employer ESI contribution row must be present")
		self.assertAlmostEqual(employer_rows[0].amount, flt(gross * EMPLOYER_ESI_RATE, 2), places=2)  # 487.50

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_employee_esi_applied_when_employer_component_missing(self):
		"""
		The employee's 0.75% deduction must not depend on the employer component.
		A site missing "Employer State Insurance" still owes the employee share,
		and gating both together silently dropped it from every slip.
		"""
		frappe.db.delete("Salary Component", {"name": ESI_EMPLOYER_COMPONENT})
		self.assertFalse(frappe.db.exists("Salary Component", ESI_EMPLOYER_COMPONENT))

		gross = 15_000.0
		_, salary_slip = self._make_salary_slip(
			"test_esi_missing_employer_component@indiapayroll.com",
			"Test ESI Missing Employer Structure",
			gross,
		)
		salary_slip.insert()

		emp_rows = [d for d in salary_slip.deductions if d.salary_component == ESI_EMPLOYEE_COMPONENT]
		self.assertEqual(len(emp_rows), 1, "Employee ESI must apply without the employer component")
		self.assertAlmostEqual(emp_rows[0].amount, flt(gross * EMPLOYEE_ESI_RATE, 2), places=2)

		employer_rows = [
			d for d in salary_slip.employer_contributions if d.salary_component == ESI_EMPLOYER_COMPONENT
		]
		self.assertEqual(len(employer_rows), 0, "No employer row without the component")

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_employee_at_exact_ceiling_is_eligible(self):
		"""
		An employee earning exactly ₹21,000 (the wage ceiling) must be
		covered — the ceiling is inclusive (gross ≤ ceiling → eligible).
		"""
		gross = float(ESI_WAGE_CEILING)  # 21000
		_, salary_slip = self._make_salary_slip(
			"test_esi_exact_ceiling@indiapayroll.com",
			"Test ESI Exact Ceiling Structure",
			gross,
		)
		salary_slip.insert()

		emp_rows = [d for d in salary_slip.deductions if d.salary_component == ESI_EMPLOYEE_COMPONENT]
		self.assertEqual(len(emp_rows), 1, "Employee at exact ceiling must be eligible")

		self.assertAlmostEqual(emp_rows[0].amount, flt(gross * EMPLOYEE_ESI_RATE, 2), places=2)  # 157.50

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_employee_above_ceiling_no_esi(self):
		"""
		An employee whose gross wages exceed ₹21,000 must not have any ESI
		deduction rows on the salary slip.
		"""
		gross = 25_000.0  # > 21,000 standard ceiling
		_, salary_slip = self._make_salary_slip(
			"test_esi_above_ceiling@indiapayroll.com",
			"Test ESI Above Ceiling Structure",
			gross,
		)
		salary_slip.insert()

		self.assertEqual(len(self._esi_rows(salary_slip)), 0, "Employee above ceiling must not have ESI rows")
		self.assertEqual(len(self._employer_esi_rows(salary_slip)), 0)

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_person_with_disability_uses_higher_ceiling(self):
		"""
		A person with disability has an ESI wage ceiling of ₹25,000.
		Gross pay of ₹23,000 (above the standard ₹21,000 but ≤ ₹25,000)
		must still attract ESI contributions.
		"""
		gross = 23_000.0
		employee, salary_slip = self._make_salary_slip(
			"test_esi_disability@indiapayroll.com",
			"Test ESI Disability Ceiling Structure",
			gross,
		)
		self._set_ssa(employee, {"is_person_with_disability": 1})

		salary_slip.insert()

		emp_rows = [d for d in salary_slip.deductions if d.salary_component == ESI_EMPLOYEE_COMPONENT]
		self.assertEqual(
			len(emp_rows),
			1,
			"Person with disability earning 23,000 must be eligible (ceiling is 25,000)",
		)

		expected_emp = flt(gross * EMPLOYEE_ESI_RATE, 2)  # 172.50
		self.assertAlmostEqual(emp_rows[0].amount, expected_emp, places=2)

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_person_with_disability_above_disability_ceiling_no_esi(self):
		"""
		A person with disability earning above ₹25,000 must NOT have ESI
		deductions — the disability ceiling is itself a hard limit.
		"""
		gross = float(ESI_WAGE_CEILING_DISABILITY) + 1  # 25,001
		employee, salary_slip = self._make_salary_slip(
			"test_esi_disability_above@indiapayroll.com",
			"Test ESI Disability Above Ceiling Structure",
			gross,
		)
		self._set_ssa(employee, {"is_person_with_disability": 1})

		salary_slip.insert()

		self.assertEqual(
			len(self._esi_rows(salary_slip)), 0, "Person with disability above 25,000 must not have ESI rows"
		)
		self.assertEqual(len(self._employer_esi_rows(salary_slip)), 0)

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 0})
	def test_esi_not_applied_when_disabled(self):
		"""
		When ESIC is disabled in Payroll Settings, no ESI deduction rows
		must appear on the salary slip — even for an otherwise eligible employee.
		"""
		gross = 15_000.0
		_, salary_slip = self._make_salary_slip(
			"test_esi_disabled_setting@indiapayroll.com",
			"Test ESI Disabled Setting Structure",
			gross,
		)
		salary_slip.insert()

		self.assertEqual(
			len(self._esi_rows(salary_slip)), 0, "ESI must not be applied when setting is disabled"
		)
		self.assertEqual(len(self._employer_esi_rows(salary_slip)), 0)

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_net_pay_reduced_by_employee_esi(self):
		"""
		Net pay must be reduced by the employee's 0.75% share only. The employer's
		3.25% sits in employer_contributions and must not touch gross or net.
		"""
		gross = 20_000.0
		_, salary_slip = self._make_salary_slip(
			"test_esi_net_pay@indiapayroll.com",
			"Test ESI Net Pay Structure",
			gross,
		)
		salary_slip.insert()

		expected_employee = flt(gross * EMPLOYEE_ESI_RATE, 2)  # 150.0
		self.assertAlmostEqual(
			salary_slip.net_pay,
			gross - expected_employee,
			places=2,
			msg="net_pay must equal gross_pay minus the employee ESI share",
		)
		self.assertAlmostEqual(salary_slip.gross_pay, gross, places=2)

		employer_rows = [
			d for d in salary_slip.employer_contributions if d.salary_component == ESI_EMPLOYER_COMPONENT
		]
		self.assertAlmostEqual(employer_rows[0].amount, flt(gross * EMPLOYER_ESI_RATE, 2), places=2)  # 650.0

		emp_esi_in_deduction = sum(
			flt(d.amount) for d in salary_slip.deductions if d.salary_component == ESI_EMPLOYEE_COMPONENT
		)
		self.assertAlmostEqual(emp_esi_in_deduction, expected_employee, places=2)

	def _make_lop_salary_slip(self, email: str, structure_name: str, base: float):
		"""Build (uninserted) a salary slip whose single earning prorates with payment
		days, so LOP can be simulated by overriding payment_days/total_working_days."""
		employee = make_employee(email, company="_Test Company", gender="Male")
		salary_structure = make_salary_structure(
			structure_name,
			"Monthly",
			company="_Test Company",
			currency="INR",
			earnings=_ESI_LOP_EARNINGS,
			deductions=[],
		)
		create_salary_structure_assignment(
			employee,
			salary_structure.name,
			from_date="2026-04-01",
			company="_Test Company",
			base=base,
		)
		salary_slip = make_salary_slip(salary_structure.name, employee=employee, posting_date="2026-04-01")
		salary_slip.start_date = "2026-04-01"
		salary_slip.end_date = "2026-04-30"
		return salary_slip

	@staticmethod
	def _esi_rows(slip):
		return [d for d in slip.deductions if d.salary_component == ESI_EMPLOYEE_COMPONENT]

	@staticmethod
	def _employer_esi_rows(slip):
		return [d for d in slip.employer_contributions if d.salary_component == ESI_EMPLOYER_COMPONENT]

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_eligibility_uses_full_gross_not_prorated(self):
		"""
		Coverage is judged on the full monthly gross, not the LOP-prorated slip
		gross. A ₹22,000 earner stays out of ESI even in a month where LOP drops
		the paid gross below the ₹21,000 ceiling.
		"""
		slip = self._make_lop_salary_slip(
			"test_esi_lop_eligibility@indiapayroll.com", "Test ESI LOP Eligibility Structure", 22_000
		)
		slip.insert()

		# Full month: gross 22,000 > 21,000 → not covered.
		self.assertEqual(len(self._esi_rows(slip)), 0)

		# Simulate LOP: half the period unpaid → prorated gross 11,000 (< ceiling),
		# but the full wage is still 22,000, so the employee remains out of ESI.
		slip.total_working_days = 30
		slip.payment_days = 15
		slip.calculate_net_pay()

		self.assertAlmostEqual(slip.gross_pay, 11_000, places=2)
		self.assertEqual(
			len(self._esi_rows(slip)),
			0,
			"A high earner must stay out of ESI even when LOP drops the paid gross below the ceiling",
		)

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_contribution_levied_on_actual_paid_wages_under_lop(self):
		"""
		For a covered employee, the contribution is levied on the actual wages paid
		(the prorated gross), not the full gross: ₹20,000 earner with half-month LOP
		→ ESI on ₹10,000 = ₹400.
		"""
		slip = self._make_lop_salary_slip(
			"test_esi_lop_contribution@indiapayroll.com", "Test ESI LOP Contribution Structure", 20_000
		)
		slip.insert()

		# full month: employee ESI on 20,000 = 150
		self.assertAlmostEqual(self._esi_rows(slip)[0].amount, flt(20_000 * EMPLOYEE_ESI_RATE, 2), places=2)

		# Half-month LOP: still covered (full gross 20,000 ≤ ceiling), contribution on
		# the 10,000 actually paid = 75
		slip.total_working_days = 30
		slip.payment_days = 15
		slip.calculate_net_pay()

		self.assertAlmostEqual(slip.gross_pay, 10_000, places=2)
		self.assertAlmostEqual(self._esi_rows(slip)[0].amount, flt(10_000 * EMPLOYEE_ESI_RATE, 2), places=2)
		self.assertAlmostEqual(
			self._employer_esi_rows(slip)[0].amount, flt(10_000 * EMPLOYER_ESI_RATE, 2), places=2
		)

	def test_is_esi_wage_component_heuristic(self):
		for name in (
			"Basic",
			"Basic Salary",
			"BASIC WAGES",
			"Basic + DA",
			"Dearness Allowance",
			"D.A.",
			"Retaining Allowance",
			"Retaining Allowance (RA)",
			"RA",
			"R.A.",
			"Special Allowance",
			"Spl. Allowance",
			"ESI Test Basic",
		):
			self.assertTrue(is_esi_wage_component(name), f"{name!r} should be ESI wage")

		for name in (
			"House Rent Allowance",
			"HRA",
			"Conveyance Allowance",
			"Special Bonus",
			"Overtime",
			"Retention Bonus",
			"Arrear",
			"Fixed Pay",
			"",
			None,
		):
			self.assertFalse(is_esi_wage_component(name), f"{name!r} should not be ESI wage")

	def test_esi_wage_counts_only_basic_da_ra_and_special_allowance(self):
		earnings = [
			frappe._dict(salary_component="Basic", amount=10_000, default_amount=12_000),
			frappe._dict(salary_component="Dearness Allowance", amount=2_000, default_amount=2_400),
			frappe._dict(salary_component="Retaining Allowance", amount=1_000, default_amount=1_200),
			frappe._dict(salary_component="Special Allowance", amount=3_000, default_amount=3_600),
			frappe._dict(salary_component="House Rent Allowance", amount=6_000, default_amount=6_000),
			frappe._dict(salary_component="Basic", amount=5_000, additional_salary="HR-ADS-0001"),
			frappe._dict(salary_component="Basic", amount=900, statistical_component=1),
		]

		self.assertEqual(esi_wage(earnings, "amount"), 16_000)
		self.assertEqual(esi_wage(earnings, "default_amount"), 19_200)

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_esi_levied_on_wage_components_not_gross(self):
		"""Basic 15,000 + HRA 10,000: gross crosses the ceiling, the ESI wage does not."""
		_, salary_slip = self._make_salary_slip(
			"test_esi_wage_basis@indiapayroll.com",
			"Test ESI Wage Basis Structure",
			15_000,
			earnings=_ESI_BASIC_AND_HRA_EARNINGS,
		)
		salary_slip.insert()

		self.assertAlmostEqual(salary_slip.gross_pay, 25_000, places=2)
		self.assertAlmostEqual(
			self._esi_rows(salary_slip)[0].amount, flt(15_000 * EMPLOYEE_ESI_RATE, 2), places=2
		)
		self.assertAlmostEqual(
			self._employer_esi_rows(salary_slip)[0].amount, flt(15_000 * EMPLOYER_ESI_RATE, 2), places=2
		)

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_no_esi_without_a_wage_component(self):
		_, salary_slip = self._make_salary_slip(
			"test_esi_no_wage_component@indiapayroll.com",
			"Test ESI No Wage Component Structure",
			15_000,
			earnings=_ESI_FIXED_PAY_EARNINGS,
		)
		salary_slip.insert()

		self.assertEqual(len(self._esi_rows(salary_slip)), 0)
		self.assertEqual(len(self._employer_esi_rows(salary_slip)), 0)

	def test_get_esi_split_shares_sum_to_four_percent(self):
		split = get_esi_split(20_000)

		self.assertTrue(split.covered)
		self.assertAlmostEqual(split.employee, 150.0, places=2)
		self.assertAlmostEqual(split.employer, 650.0, places=2)
		self.assertAlmostEqual(split.total, 800.0, places=2)

	def test_get_esi_split_ceiling_is_inclusive(self):
		self.assertTrue(get_esi_split(ESI_WAGE_CEILING).covered)
		self.assertFalse(get_esi_split(ESI_WAGE_CEILING + 1).covered)

		self.assertTrue(get_esi_split(ESI_WAGE_CEILING_DISABILITY, is_person_with_disability=True).covered)
		self.assertFalse(
			get_esi_split(ESI_WAGE_CEILING_DISABILITY + 1, is_person_with_disability=True).covered
		)

	def test_get_esi_split_not_covered_is_all_zero(self):
		split = get_esi_split(ESI_WAGE_CEILING + 1)

		self.assertFalse(split.covered)
		self.assertEqual(split.employee, 0.0)
		self.assertEqual(split.employer, 0.0)
		self.assertEqual(split.total, 0.0)

	def test_get_esi_split_ceiling_gross_decides_coverage(self):
		"""Coverage follows ``ceiling_gross`` while the contribution follows ``gross``.

		This is what keeps an LOP month honest: a 22,000 earner paid 10,000 stays
		out of ESI, and a 20,000 earner paid 10,000 contributes on the 10,000.
		"""
		self.assertFalse(get_esi_split(10_000, ceiling_gross=22_000).covered)

		split = get_esi_split(10_000, ceiling_gross=20_000)
		self.assertTrue(split.covered)
		self.assertAlmostEqual(split.employee, 75.0, places=2)
		self.assertAlmostEqual(split.employer, 325.0, places=2)

	def _make_month_slip(self, email: str, gross_pay: float, start_date: str, end_date: str):
		"""Insert a slip for one month. The structure is named per month so that a
		second slip of the same employee can carry a different wage."""
		_, salary_slip = self._make_salary_slip(
			email,
			f"Test ESI Period {email.split('@')[0]} {start_date}",
			gross_pay,
			posting_date=start_date,
			start_date=start_date,
			end_date=end_date,
		)
		salary_slip.insert()
		return salary_slip

	def test_get_contribution_period_start(self):
		for date, expected in (
			("2026-04-01", "2026-04-01"),
			("2026-09-30", "2026-04-01"),
			("2026-10-01", "2026-10-01"),
			("2026-12-31", "2026-10-01"),
			("2027-01-01", "2026-10-01"),
			("2027-03-31", "2026-10-01"),
		):
			self.assertEqual(get_contribution_period_start(date), getdate(expected), date)

	def test_get_esi_split_already_covered_ignores_ceiling(self):
		split = get_esi_split(30_000, already_covered=True)

		self.assertTrue(split.covered)
		self.assertAlmostEqual(split.employee, 225.0, places=2)
		self.assertAlmostEqual(split.employer, 975.0, places=2)

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_coverage_continues_after_raise_within_period(self):
		email = "test_esi_period_raise@indiapayroll.com"
		self._make_month_slip(email, 16_000, "2026-10-01", "2026-10-31").submit()

		slip = self._make_month_slip(email, 30_000, "2026-11-01", "2026-11-30")

		self.assertAlmostEqual(self._esi_rows(slip)[0].amount, 225.0, places=2)
		self.assertAlmostEqual(self._employer_esi_rows(slip)[0].amount, 975.0, places=2)

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_coverage_does_not_carry_into_new_period(self):
		email = "test_esi_period_new@indiapayroll.com"
		self._make_month_slip(email, 16_000, "2026-09-01", "2026-09-30").submit()

		slip = self._make_month_slip(email, 30_000, "2026-10-01", "2026-10-31")

		self.assertEqual(len(self._esi_rows(slip)), 0)
		self.assertEqual(len(self._employer_esi_rows(slip)), 0)

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_draft_slip_does_not_carry_coverage(self):
		email = "test_esi_period_draft@indiapayroll.com"
		earlier = self._make_month_slip(email, 16_000, "2026-10-01", "2026-10-31")
		self.assertEqual(len(self._esi_rows(earlier)), 1)

		slip = self._make_month_slip(email, 30_000, "2026-11-01", "2026-11-30")

		self.assertEqual(len(self._esi_rows(slip)), 0)
		self.assertEqual(len(self._employer_esi_rows(slip)), 0)

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_cancelled_slip_does_not_carry_coverage(self):
		email = "test_esi_period_cancelled@indiapayroll.com"
		earlier = self._make_month_slip(email, 16_000, "2026-10-01", "2026-10-31")
		self.assertEqual(len(self._esi_rows(earlier)), 1)
		earlier.submit()
		earlier.cancel()

		slip = self._make_month_slip(email, 30_000, "2026-11-01", "2026-11-30")

		self.assertEqual(len(self._esi_rows(slip)), 0)
		self.assertEqual(len(self._employer_esi_rows(slip)), 0)

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_never_covered_stays_uncovered_within_period(self):
		email = "test_esi_period_never_covered@indiapayroll.com"
		self._make_month_slip(email, 30_000, "2026-10-01", "2026-10-31").submit()

		slip = self._make_month_slip(email, 30_000, "2026-11-01", "2026-11-30")

		self.assertEqual(len(self._esi_rows(slip)), 0)
		self.assertEqual(len(self._employer_esi_rows(slip)), 0)

	@HRMSTestSuite.change_settings("Payroll Settings", {"enable_esic": 1})
	def test_register_shows_raised_month_as_covered(self):
		email = "test_esi_period_register@indiapayroll.com"
		self._make_month_slip(email, 16_000, "2026-10-01", "2026-10-31").submit()
		slip = self._make_month_slip(email, 30_000, "2026-11-01", "2026-11-30")
		slip.submit()

		data = esic_register.get_data({"company": "_Test Company", "month": "November", "year": "2026"})
		row = next(r for r in data if r["employee"] == slip.employee)

		self.assertEqual(row["coverage_status"], "Covered")
		self.assertAlmostEqual(row["employee_esi"], 225.0, places=2)
		self.assertAlmostEqual(row["employer_esi"], 975.0, places=2)
