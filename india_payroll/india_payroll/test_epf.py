# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

import frappe
from erpnext.setup.doctype.employee.test_employee import make_employee
from frappe.utils import add_days, flt, get_first_day
from hrms.payroll.doctype.salary_slip.test_salary_slip import (
	make_salary_component,
	mark_attendance,
)
from hrms.payroll.doctype.salary_structure.salary_structure import make_salary_slip
from hrms.payroll.doctype.salary_structure.test_salary_structure import (
	create_salary_structure_assignment,
	make_salary_structure,
)
from hrms.tests.utils import HRMSTestSuite

from india_payroll.india_payroll.epf import (
	EDLI_COMPONENT,
	EPF_ADMIN_COMPONENT,
	EPF_EMPLOYEE_COMPONENT,
	EPF_EMPLOYER_COMPONENT,
	EPF_EMPLOYER_COMPONENTS,
	EPF_PREVIOUS_WAGE_CEILING,
	EPF_WAGE_CEILING,
	EPS_COMPONENT,
	VPF_COMPONENT,
	cap_pf_wage,
	get_epf_wage_ceiling,
	get_epf_wage_ceilings,
	get_eps_ceilings,
	get_eps_wage,
)
from india_payroll.install import create_epf_components

# The earning component used as Basic across all EPF tests. Basic is
# PF-eligible (its name matches the Basic/DA heuristic); formula `base` keeps
# gross_pay equal to the SSA base for predictable assertions. Only Basic,
# Dearness Allowance, Retaining Allowance and Special Allowance count towards
# PF wage, see test_pf_wage_counts_only_basic_da_ra_and_special_allowance.
_EPF_BASIC_COMPONENT = "EPF Test Basic"
_EPF_TEST_EARNINGS = [
	{
		"salary_component": _EPF_BASIC_COMPONENT,
		"abbr": "EPFTB",
		"formula": "base",
		"type": "Earning",
		"amount_based_on_formula": 1,
		"depends_on_payment_days": 0,
	}
]

# A Basic that depends on payment days: HRMS prorates its `amount` for LOP
# while `default_amount` keeps the full monthly value.
_EPF_LOP_COMPONENT = "EPF Test Basic LOP"
_EPF_LOP_EARNINGS = [
	{
		"salary_component": _EPF_LOP_COMPONENT,
		"abbr": "EPFTBL",
		"formula": "base",
		"type": "Earning",
		"amount_based_on_formula": 1,
		"depends_on_payment_days": 1,
	}
]

_TEST_EMAILS = [
	"test_epf_below_ceiling@indiapayroll.com",
	"test_epf_all_earnings@indiapayroll.com",
	"test_epf_above_ceiling_capped@indiapayroll.com",
	"test_epf_above_ceiling_actual@indiapayroll.com",
	"test_epf_vpf@indiapayroll.com",
	"test_epf_vpf_amount@indiapayroll.com",
	"test_epf_vpf_amount_lop@indiapayroll.com",
	"test_epf_not_applicable@indiapayroll.com",
	"test_epf_disabled_setting@indiapayroll.com",
	"test_epf_net_pay@indiapayroll.com",
	"test_epf_preview@indiapayroll.com",
	"test_epf_lop_prorated@indiapayroll.com",
	"test_epf_lop_register_match@indiapayroll.com",
	"test_epf_revised_at_ceiling@indiapayroll.com",
	"test_epf_revised_above_ceiling@indiapayroll.com",
	"test_epf_split_month@indiapayroll.com",
	"test_epf_relieved_before_revision@indiapayroll.com",
	"test_epf_relieved_after_revision@indiapayroll.com",
	"test_epf_between_ceilings@indiapayroll.com",
	"test_epf_joined_mid_period@indiapayroll.com",
	"test_epf_joined_mid_month_register@indiapayroll.com",
	"test_epf_employer_on_slip@indiapayroll.com",
	"test_epf_employer_lop@indiapayroll.com",
	"test_epf_employer_ctc@indiapayroll.com",
	"test_epf_employer_not_applicable@indiapayroll.com",
	"test_epf_employer_structure_rows@indiapayroll.com",
	"test_epf_eps_member@indiapayroll.com",
	"test_epf_eps_age_58@indiapayroll.com",
	"test_epf_ncp_joiner_absent@indiapayroll.com",
]


class TestEPF(HRMSTestSuite):
	"""
	Covers the EPF rows injected onto the salary slip: the employee deduction
	from ``apply_epf`` and the employer EPF / EPS / EDLI / Admin contributions.
	"""

	def setUp(self):
		create_epf_components()
		self._ensure_epf_test_component()
		self._cleanup()

	def _ensure_epf_test_component(self):
		"""Create the EPF-specific basic earning component if absent."""
		if not frappe.db.exists("Salary Component", _EPF_BASIC_COMPONENT):
			make_salary_component(_EPF_TEST_EARNINGS, False, ["_Test Company"])

	def _cleanup(self):
		for email in _TEST_EMAILS:
			frappe.db.delete("Salary Slip", {"employee_name": email})
			emp = frappe.db.get_value("Employee", {"employee_name": email}, "name")
			if emp:
				frappe.db.delete("Salary Structure Assignment", {"employee": emp})
				frappe.db.set_value("Employee", emp, {"relieving_date": None, "date_of_birth": "1990-05-08"})

	def _make_salary_slip(
		self,
		email: str,
		structure_name: str,
		gross_pay: float,
		*,
		epf_applicable: bool = True,
		posting_date: str = "2026-04-01",
		start_date: str = "2026-04-01",
		end_date: str = "2026-04-30",
	):
		"""
		Create a salary slip whose Basic (PF-eligible) equals `gross_pay`.

		Sets epf_applicable on the Salary Structure Assignment so the hook treats
		the employee as opted into EPF deduction.
		"""
		employee = make_employee(email, company="_Test Company")

		salary_structure = make_salary_structure(
			structure_name,
			"Monthly",
			company="_Test Company",
			currency="INR",
			earnings=_EPF_TEST_EARNINGS,
			deductions=[],
		)

		ssa = create_salary_structure_assignment(
			employee,
			salary_structure.name,
			from_date=start_date,
			company="_Test Company",
			base=gross_pay,
		)
		# EPF opt-in now lives on the assignment, not the Employee master.
		frappe.db.set_value(
			"Salary Structure Assignment", ssa.name, "epf_applicable", 1 if epf_applicable else 0
		)

		salary_slip = make_salary_slip(
			salary_structure.name,
			employee=employee,
			posting_date=posting_date,
		)
		salary_slip.start_date = start_date
		salary_slip.end_date = end_date

		return employee, salary_slip

	def _make_lop_salary_slip(
		self,
		email: str,
		structure_name: str,
		base: float,
		lop_days: tuple = (10, 11, 12),
	):
		"""Salary slip for June 2026 with a payment-days-dependent Basic and real LOP."""
		if not frappe.db.exists("Salary Component", _EPF_LOP_COMPONENT):
			make_salary_component(_EPF_LOP_EARNINGS, False, ["_Test Company"])

		start = get_first_day("2026-06-01")
		employee = make_employee(email, company="_Test Company", date_of_joining="2020-01-01")
		frappe.db.set_value("Employee", employee, {"relieving_date": None, "status": "Active"})
		frappe.db.delete("Attendance", {"employee": employee})

		for day in lop_days:
			mark_attendance(employee, add_days(start, day), "Absent", ignore_validate=True)

		salary_structure = make_salary_structure(
			structure_name,
			"Monthly",
			company="_Test Company",
			currency="INR",
			earnings=_EPF_LOP_EARNINGS,
			deductions=[],
		)
		ssa = create_salary_structure_assignment(
			employee,
			salary_structure.name,
			from_date="2026-06-01",
			company="_Test Company",
			base=base,
		)
		frappe.db.set_value("Salary Structure Assignment", ssa.name, "epf_applicable", 1)

		salary_slip = make_salary_slip(salary_structure.name, employee=employee, posting_date="2026-06-30")
		salary_slip.start_date = "2026-06-01"
		salary_slip.end_date = "2026-06-30"

		return employee, salary_slip

	def _set_ssa(self, employee: str, values: dict) -> str:
		"""Set India Payroll statutory config on the employee's salary structure assignment."""
		ssa = frappe.db.get_value(
			"Salary Structure Assignment", {"employee": employee}, "name", order_by="from_date desc"
		)
		frappe.db.set_value("Salary Structure Assignment", ssa, values)
		return ssa

	@staticmethod
	def _amount(slip, table: str, component: str) -> float:
		row = next(
			(r for r in getattr(slip, table) if r.salary_component == component),
			None,
		)
		return flt(row.amount) if row else 0.0

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_at_ceiling_standard_12_percent(self):
		"""PF wage ₹15,000 (= ceiling) should deduct ₹1,800 (12%)."""
		gross = float(EPF_PREVIOUS_WAGE_CEILING)
		_, slip = self._make_salary_slip(
			"test_epf_below_ceiling@indiapayroll.com",
			"Test EPF At Ceiling Structure",
			gross,
		)
		slip.insert()

		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 1_800)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_pre_revision_ceiling_caps_at_15000(self):
		"""
		PF wage ₹25,000 with `contribute_on_actual_pf_wage` unset (default).
		Employee EPF capped at ₹15,000 → ₹1,800.
		"""
		gross = 25_000.0
		_, slip = self._make_salary_slip(
			"test_epf_above_ceiling_capped@indiapayroll.com",
			"Test EPF Above Ceiling Capped Structure",
			gross,
		)
		slip.insert()

		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 1_800)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_above_ceiling_contribute_on_actual(self):
		"""
		PF wage ₹25,000 with `contribute_on_actual_pf_wage = 1`.
		Employee EPF: 12% * 25,000 = ₹3,000.
		"""
		gross = 25_000.0
		employee, slip = self._make_salary_slip(
			"test_epf_above_ceiling_actual@indiapayroll.com",
			"Test EPF Above Ceiling Actual Structure",
			gross,
		)
		self._set_ssa(employee, {"contribute_on_actual_pf_wage": 1})
		slip.insert()

		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 3_000)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_vpf_percentage_mode(self):
		"""
		vpf_mode = Percentage, vpf_percentage = 5: 5% extra on the EPF base.
		Employee EPF: 12% * 15,000 = ₹1,800
		VPF:          5% * 15,000 = ₹750
		"""
		gross = float(EPF_PREVIOUS_WAGE_CEILING)
		employee, slip = self._make_salary_slip(
			"test_epf_vpf@indiapayroll.com",
			"Test EPF VPF Structure",
			gross,
		)
		self._set_ssa(employee, {"vpf_mode": "Percentage", "vpf_percentage": 5})
		slip.insert()

		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 1_800)
		self.assertEqual(self._amount(slip, "deductions", VPF_COMPONENT), 750)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{
			"enable_epf": 1,
			"enable_professional_tax": 0,
			"enable_esic": 0,
			"enable_lwf": 0,
			"payroll_based_on": "Leave",
		},
	)
	def test_vpf_amount_mode(self):
		"""
		vpf_mode = Amount, vpf_amount = ₹2,000: fixed lumpsum deduction
		regardless of PF wage. vpf_percentage is ignored.
		"""
		gross = float(EPF_PREVIOUS_WAGE_CEILING)
		employee, slip = self._make_salary_slip(
			"test_epf_vpf_amount@indiapayroll.com",
			"Test EPF VPF Amount Structure",
			gross,
		)
		self._set_ssa(employee, {"vpf_mode": "Amount", "vpf_amount": 2_000, "vpf_percentage": 5})
		slip.insert()

		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 1_800)
		self.assertEqual(self._amount(slip, "deductions", VPF_COMPONENT), 2_000)

	def test_wage_ceiling_follows_pay_period(self):
		"""₹15,000 up to 16 Sept 2026, ₹25,000 from 17 Sept, day-weighted across it."""
		self.assertEqual(get_epf_wage_ceiling("2026-08-01", "2026-08-31"), 15_000)
		self.assertEqual(get_epf_wage_ceiling("2026-09-01", "2026-09-16"), 15_000)
		self.assertEqual(get_epf_wage_ceiling("2026-09-17", "2026-09-30"), 25_000)
		self.assertEqual(get_epf_wage_ceiling("2026-10-01", "2026-10-31"), 25_000)
		self.assertEqual(get_epf_wage_ceiling("2026-10-01"), 25_000)

		# September 2026: 16 days at 15,000 and 14 days at 25,000.
		self.assertEqual(get_epf_wage_ceiling("2026-09-01", "2026-09-30"), 19_666.67)
		# Weekly period 14-20 Sept: 3 days old, 4 days revised.
		self.assertEqual(get_epf_wage_ceiling("2026-09-14", "2026-09-20"), 20_714.29)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_revised_ceiling_at_ceiling(self):
		"""October 2026, PF wage ₹25,000 (= revised ceiling) → ₹3,000."""
		_, slip = self._make_salary_slip(
			"test_epf_revised_at_ceiling@indiapayroll.com",
			"Test EPF Revised At Ceiling Structure",
			float(EPF_WAGE_CEILING),
			posting_date="2026-10-01",
			start_date="2026-10-01",
			end_date="2026-10-31",
		)
		slip.insert()

		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 3_000)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_revised_ceiling_caps_above_25000(self):
		"""October 2026, PF wage ₹40,000 without actual-wage opt-in → capped at ₹3,000."""
		_, slip = self._make_salary_slip(
			"test_epf_revised_above_ceiling@indiapayroll.com",
			"Test EPF Revised Above Ceiling Structure",
			40_000.0,
			posting_date="2026-10-01",
			start_date="2026-10-01",
			end_date="2026-10-31",
		)
		slip.insert()

		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 3_000)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_split_month_ceiling_september_2026(self):
		"""September 2026 straddles the revision: 12% of ₹19,666.67 → ₹2,360."""
		_, slip = self._make_salary_slip(
			"test_epf_split_month@indiapayroll.com",
			"Test EPF Split Month Structure",
			25_000.0,
			posting_date="2026-09-01",
			start_date="2026-09-01",
			end_date="2026-09-30",
		)
		slip.insert()

		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 2_360)

	def test_pf_wage_is_capped_under_each_ceiling(self):
		"""A wage between the two ceilings is capped at 15,000 only for the earlier days."""
		september = get_epf_wage_ceilings("2026-09-01", "2026-09-30")
		self.assertEqual(september, [(15_000, 16 / 30), (25_000, 14 / 30)])

		for pf_wage, expected in (
			(14_000, 14_000),
			(15_000, 15_000),
			(20_000, 17_333.33),
			(25_000, 19_666.67),
			(30_000, 19_666.67),
		):
			with self.subTest(pf_wage=pf_wage):
				self.assertEqual(cap_pf_wage(pf_wage, september), expected)

		self.assertEqual(cap_pf_wage(20_000, get_epf_wage_ceilings("2026-08-01", "2026-08-31")), 15_000)
		self.assertEqual(cap_pf_wage(20_000, get_epf_wage_ceilings("2026-10-01", "2026-10-31")), 20_000)

		# Relieved 20 Sept: 16 days capped at 15,000, 4 days at the full 20,000.
		relieved = get_epf_wage_ceilings("2026-09-01", "2026-09-30", relieving_date="2026-09-20")
		self.assertEqual(cap_pf_wage(20_000, relieved), 16_000)

		# Joined 7 Sept: capped like the whole period, not 15,000 * 10/24 + 20,000 * 14/24.
		joined = get_epf_wage_ceilings("2026-09-01", "2026-09-30", joining_date="2026-09-07")
		self.assertEqual(joined, september)
		self.assertEqual(cap_pf_wage(20_000, joined), 17_333.33)

	def test_eps_wage_follows_each_ceiling(self):
		"""EPS is earned only on the days whose ceiling the PF wage does not exceed."""
		september = get_epf_wage_ceilings("2026-09-01", "2026-09-30")

		for pf_wage, expected in (
			(14_000, 14_000),
			(20_000, 9_333.33),
			(25_000, 11_666.67),
			(30_000, 0),
		):
			with self.subTest(pf_wage=pf_wage):
				self.assertEqual(get_eps_wage(pf_wage, september), expected)

		self.assertEqual(get_eps_wage(20_000, get_epf_wage_ceilings("2026-08-01", "2026-08-31")), 0)
		self.assertEqual(get_eps_wage(20_000, get_epf_wage_ceilings("2026-10-01", "2026-10-31")), 20_000)

	def test_eps_member_keeps_eps_above_ceiling(self):
		for start, end, expected in (
			("2026-08-01", "2026-08-31", 15_000),
			("2026-09-01", "2026-09-30", 19_666.67),
			("2026-10-01", "2026-10-31", 25_000),
		):
			ceilings = get_epf_wage_ceilings(start, end)
			with self.subTest(start=start):
				self.assertEqual(get_eps_wage(30_000, ceilings, eps_member=True), expected)
				self.assertEqual(get_eps_wage(30_000, ceilings), 0)

		october = get_epf_wage_ceilings("2026-10-01", "2026-10-31")
		self.assertEqual(get_eps_wage(20_000, october, eps_member=True), 20_000)

	def test_eps_stops_at_58(self):
		june = get_epf_wage_ceilings("2026-06-01", "2026-06-30")

		self.assertEqual(get_eps_ceilings(june, "2026-06-01", "2026-06-30", date_of_birth="1990-05-08"), june)
		self.assertEqual(get_eps_ceilings(june, "2026-06-01", "2026-06-30", date_of_birth="1968-06-01"), [])
		self.assertEqual(
			get_eps_ceilings(june, "2026-06-01", "2026-06-30", date_of_birth="1968-06-16"),
			[(EPF_PREVIOUS_WAGE_CEILING, 0.5)],
		)

		september = get_epf_wage_ceilings("2026-09-01", "2026-09-30")
		turns_58_on_21st = get_eps_ceilings(september, "2026-09-01", "2026-09-30", date_of_birth="1968-09-21")
		self.assertEqual(get_eps_wage(30_000, turns_58_on_21st, eps_member=True), 11_333.33)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_eps_member_above_ceiling_on_slip_and_register(self):
		from india_payroll.india_payroll.report.employee_provident_fund_register.employee_provident_fund_register import (
			execute,
		)

		employee, slip = self._make_salary_slip(
			"test_epf_eps_member@indiapayroll.com",
			"Test EPF EPS Member Structure",
			30_000.0,
			posting_date="2026-10-01",
			start_date="2026-10-01",
			end_date="2026-10-31",
		)
		self._set_ssa(employee, {"eps_member": 1})
		slip.insert()
		slip.submit()

		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 3_000)
		self.assertEqual(self._amount(slip, "employer_contributions", EPS_COMPONENT), 2_083)
		self.assertEqual(self._amount(slip, "employer_contributions", EPF_EMPLOYER_COMPONENT), 917)

		rows = execute(frappe._dict({"company": "_Test Company", "from_year": 2026, "month": "October"}))[1]
		row = next(r for r in rows if r["employee"] == employee)
		self.assertEqual(row["eps_wages"], 25_000)
		self.assertEqual(row["eps_contribution"], 2_083)
		self.assertEqual(row["employer_epf_diff"], 917)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_no_eps_after_58(self):
		employee, slip = self._make_salary_slip(
			"test_epf_eps_age_58@indiapayroll.com",
			"Test EPF EPS Age 58 Structure",
			15_000.0,
		)
		frappe.db.set_value("Employee", employee, "date_of_birth", "1967-01-15")
		self._set_ssa(employee, {"eps_member": 1})
		slip.insert()

		self.assertEqual(self._amount(slip, "employer_contributions", EPS_COMPONENT), 0)
		self.assertEqual(self._amount(slip, "employer_contributions", EPF_EMPLOYER_COMPONENT), 1_800)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_split_month_wage_between_ceilings(self):
		"""September 2026, PF wage ₹20,000: 12% of 17,333.33 → ₹2,080, not 12% of 19,666.67."""
		from india_payroll.india_payroll.report.employee_provident_fund_register.employee_provident_fund_register import (
			execute,
		)

		employee, slip = self._make_salary_slip(
			"test_epf_between_ceilings@indiapayroll.com",
			"Test EPF Between Ceilings Structure",
			20_000.0,
			posting_date="2026-09-01",
			start_date="2026-09-01",
			end_date="2026-09-30",
		)
		slip.insert()
		slip.submit()

		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 2_080)

		rows = execute(frappe._dict({"company": "_Test Company", "from_year": 2026, "month": "September"}))[1]
		row = next(r for r in rows if r["employee"] == employee)
		self.assertEqual(row["epf_wages"], 17_333.33)
		self.assertEqual(row["edli_wages"], 17_333.33)
		self.assertEqual(row["eps_wages"], 9_333.33)
		self.assertEqual(row["eps_contribution"], 777)
		self.assertEqual(row["employer_epf_diff"], 2_080 - 777)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_joined_mid_period_keeps_whole_period_ceiling(self):
		"""Joined 7 Sept 2026 on ₹36,051: capped at the period's 19,666.67 → ₹2,360, not ₹2,500."""
		employee = make_employee("test_epf_joined_mid_period@indiapayroll.com", company="_Test Company")
		frappe.db.set_value("Employee", employee, "date_of_joining", "2026-09-07")

		_, slip = self._make_salary_slip(
			"test_epf_joined_mid_period@indiapayroll.com",
			"Test EPF Joined Mid Period Structure",
			36_051.0,
			posting_date="2026-09-01",
			start_date="2026-09-07",
			end_date="2026-09-30",
		)
		slip.start_date = "2026-09-01"
		slip.insert()

		self.assertLess(slip.payment_days, slip.total_working_days)
		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 2_360)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_joined_mid_month_is_in_register_and_ecr(self):
		"""An assignment dated on the joining day, 7 Sept 2026, covers the 1-30 Sept slip."""
		from india_payroll.india_payroll.report.employee_provident_fund_register.employee_provident_fund_register import (
			execute,
			get_ecr_file,
		)

		email = "test_epf_joined_mid_month_register@indiapayroll.com"
		employee = make_employee(email, company="_Test Company")
		frappe.db.set_value(
			"Employee",
			employee,
			{"date_of_joining": "2026-09-07", "uan_number": "100000000907", "pf_name": "Mid Month Joiner"},
		)

		_, slip = self._make_salary_slip(
			email,
			"Test EPF Joined Mid Month Register Structure",
			36_051.0,
			posting_date="2026-09-30",
			start_date="2026-09-07",
			end_date="2026-09-30",
		)
		slip.start_date = "2026-09-01"
		slip.insert()
		slip.submit()

		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 2_360)

		filters = frappe._dict({"company": "_Test Company", "year": 2026, "month": "September"})
		rows = [r for r in execute(filters)[1] if r["employee"] == employee]
		self.assertEqual([r["employee_epf"] for r in rows], [2_360])
		self.assertEqual(rows[0]["epf_wages"], 19_666.67)

		ecr_lines = [
			line.split("#~#")
			for line in get_ecr_file(filters)["content"].splitlines()
			if line.startswith("100000000907#~#")
		]
		self.assertEqual([line[6] for line in ecr_lines], ["2360"])

	def test_wage_ceiling_follows_days_in_service(self):
		"""Joining or leaving within the period weights the ceiling on the days in service."""
		september = ("2026-09-01", "2026-09-30")

		for relieving_date, expected in (
			("2026-09-10", 15_000),
			("2026-09-16", 15_000),
			("2026-09-17", 15_588.24),
			("2026-09-20", 17_000),
			("2026-09-30", 19_666.67),
			("2026-12-31", 19_666.67),
			("2026-08-15", 19_666.67),
		):
			with self.subTest(relieving_date=relieving_date):
				self.assertEqual(get_epf_wage_ceiling(*september, relieving_date=relieving_date), expected)

		# A joiner never gets a larger revised share than the whole period.
		for joining_date, expected in (
			("2013-01-01", 19_666.67),
			("2026-09-01", 19_666.67),
			("2026-09-07", 19_666.67),
			("2026-09-10", 19_666.67),
			("2026-09-17", 19_666.67),
			("2026-09-20", 19_666.67),
		):
			with self.subTest(joining_date=joining_date):
				self.assertEqual(get_epf_wage_ceiling(*september, joining_date=joining_date), expected)

		# In service 5-20 Sept: 12 days old, 4 days revised.
		self.assertEqual(
			get_epf_wage_ceiling(*september, joining_date="2026-09-05", relieving_date="2026-09-20"),
			17_500,
		)
		# In service 10-25 Sept: 9 of 16 days revised, more than the period's 14 of 30.
		self.assertEqual(
			get_epf_wage_ceiling(*september, joining_date="2026-09-10", relieving_date="2026-09-25"),
			19_666.67,
		)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_relieved_before_revision_keeps_previous_ceiling(self):
		"""Relieved on 10 Sept 2026: every day in service is under ₹15,000 → ₹1,800."""
		from india_payroll.india_payroll.report.employee_provident_fund_register.employee_provident_fund_register import (
			execute,
		)

		employee, slip = self._make_salary_slip(
			"test_epf_relieved_before_revision@indiapayroll.com",
			"Test EPF Relieved Before Revision Structure",
			25_000.0,
			posting_date="2026-09-01",
			start_date="2026-09-01",
			end_date="2026-09-30",
		)
		frappe.db.set_value("Employee", employee, "relieving_date", "2026-09-10")
		slip.insert()
		slip.submit()

		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 1_800)

		rows = execute(frappe._dict({"company": "_Test Company", "from_year": 2026, "month": "September"}))[1]
		row = next(r for r in rows if r["employee"] == employee)
		self.assertEqual(row["epf_wages"], 15_000)
		self.assertEqual(row["edli_wages"], 15_000)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_relieved_after_revision_weights_days_in_service(self):
		"""Relieved on 20 Sept 2026: 16 days at ₹15,000 and 4 at ₹25,000 → 12% of ₹17,000."""
		employee, slip = self._make_salary_slip(
			"test_epf_relieved_after_revision@indiapayroll.com",
			"Test EPF Relieved After Revision Structure",
			25_000.0,
			posting_date="2026-09-01",
			start_date="2026-09-01",
			end_date="2026-09-30",
		)
		frappe.db.set_value("Employee", employee, "relieving_date", "2026-09-20")
		slip.insert()

		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 2_040)

	def test_vpf_amount_mode_prorates_on_lop(self):
		"""
		Amount mode prorates the elected monthly lumpsum by
		payment_days / total_working_days so LOP months don't over-deduct.

		Tested as a unit against ``_compute_vpf`` so we can dictate
		payment_days / total_working_days without staging an attendance
		fixture; the slip-side proration of earnings is exercised separately
		by Percentage mode tests.
		"""
		from india_payroll.india_payroll.epf import _compute_vpf

		vpf_args = {"vpf_mode": "Amount", "vpf_amount": 3_000}

		# Full month: no proration.
		full = frappe._dict(payment_days=30, total_working_days=30)
		self.assertEqual(_compute_vpf(full, 15_000, **vpf_args), 3_000)

		# 5 LOP days in a 30-day month → 25/30 * 3000 = 2500.
		lop = frappe._dict(payment_days=25, total_working_days=30)
		self.assertEqual(_compute_vpf(lop, 15_000, **vpf_args), 2_500)

		# Fractional payment_days (half-day LOP) — 24.5/30 * 3000 = 2450.
		half_day = frappe._dict(payment_days=24.5, total_working_days=30)
		self.assertEqual(_compute_vpf(half_day, 15_000, **vpf_args), 2_450)

	def test_pf_wage_uses_prorated_amount_not_default_amount(self):
		"""
		PF wage tracks the amount actually paid. For a component that depends on
		payment days HRMS prorates ``amount`` for LOP while ``default_amount``
		keeps the full monthly value; EPF must follow ``amount``, which is what
		the EPF register and the ECR report as EPF wages.
		"""
		from india_payroll.india_payroll.epf import _compute_pf_wage

		doc = frappe._dict(
			company="_Test Company",
			earnings=[
				# Half a month of LOP: structure wage 20,000, paid 10,000.
				frappe._dict(salary_component="Basic Salary", default_amount=20_000, amount=10_000),
				frappe._dict(salary_component="Dearness Allowance", default_amount=4_000, amount=2_000),
			],
		)

		self.assertEqual(_compute_pf_wage(doc), 12_000)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{
			"enable_epf": 1,
			"enable_professional_tax": 0,
			"enable_esic": 0,
			"enable_lwf": 0,
			"payroll_based_on": "Attendance",
			"consider_unmarked_attendance_as": "Present",
		},
	)
	def test_epf_on_lop_matches_epf_register(self):
		"""
		A payment-days-dependent Basic above the ceiling, with LOP: the EPF
		deducted on the slip must equal 12% of the EPF wages the register
		reports, so the slip and the ECR cannot disagree.
		"""
		from india_payroll.india_payroll.epf import EPF_EMPLOYEE_RATE, _epfo_round
		from india_payroll.india_payroll.report.employee_provident_fund_register.employee_provident_fund_register import (
			execute,
		)

		# Structure wage sits above the ceiling but the LOP-prorated wage falls
		# below it: capping the full wage instead of the paid wage over-deducts.
		employee, slip = self._make_lop_salary_slip(
			"test_epf_lop_register_match@indiapayroll.com",
			"Test EPF LOP Register Structure",
			16_000.0,
		)
		slip.insert()
		slip.submit()

		earning = slip.earnings[0]
		paid_wage = flt(earning.amount)
		self.assertLess(paid_wage, flt(earning.default_amount), "LOP did not reduce the paid wage")
		self.assertLess(paid_wage, EPF_PREVIOUS_WAGE_CEILING, "paid wage must fall below the ceiling")

		rows = execute(frappe._dict({"company": "_Test Company", "from_year": 2026, "month": "June"}))[1]
		row = next(r for r in rows if r["employee"] == employee)

		slip_epf = self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT)
		self.assertEqual(row["epf_wages"], min(paid_wage, EPF_PREVIOUS_WAGE_CEILING))
		self.assertEqual(slip_epf, row["employee_epf"])
		self.assertEqual(slip_epf, _epfo_round(flt(row["epf_wages"]) * EPF_EMPLOYEE_RATE))

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{
			"enable_epf": 1,
			"enable_professional_tax": 0,
			"enable_esic": 0,
			"enable_lwf": 0,
			"payroll_based_on": "Attendance",
			"consider_unmarked_attendance_as": "Present",
			"include_holidays_in_total_working_days": 1,
		},
	)
	def test_ncp_days_keep_days_before_joining_with_an_absence(self):
		"""Joined 15 June with one absent day: 14 days before joining + 1 absent = 15 NCP days."""
		from india_payroll.india_payroll.report.employee_provident_fund_register.employee_provident_fund_register import (
			execute,
		)

		employee, slip = self._make_lop_salary_slip(
			"test_epf_ncp_joiner_absent@indiapayroll.com",
			"Test EPF NCP Joiner Structure",
			15_000.0,
			lop_days=(22,),
		)
		frappe.db.set_value("Employee", employee, "date_of_joining", "2026-06-15")
		slip.insert()
		slip.submit()

		self.assertEqual(slip.absent_days, 1)
		self.assertEqual(slip.payment_days, 15)

		filters = frappe._dict({"company": "_Test Company", "from_year": 2026, "month": "June"})
		row = next(r for r in execute(filters)[1] if r["employee"] == employee)
		self.assertEqual(row["ncp_days"], 15)

	def test_ecr_rounds_half_up(self):
		from india_payroll.india_payroll.report.employee_provident_fund_register.employee_provident_fund_register import (
			_fmt_int,
		)

		for value, expected in (
			(0.5, "1"),
			(1.5, "2"),
			(2.5, "3"),
			(11.5, "12"),
			(2.4, "2"),
			(1249.5, "1250"),
		):
			with self.subTest(value=value):
				self.assertEqual(_fmt_int(value), expected)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{
			"enable_epf": 1,
			"enable_professional_tax": 0,
			"enable_esic": 0,
			"enable_lwf": 0,
			"payroll_based_on": "Attendance",
			"consider_unmarked_attendance_as": "Present",
		},
	)
	def test_percentage_vpf_follows_prorated_pf_wage(self):
		"""Percentage VPF is a share of the EPF base, so it prorates with LOP too."""
		employee, slip = self._make_lop_salary_slip(
			"test_epf_lop_prorated@indiapayroll.com",
			"Test EPF LOP VPF Structure",
			10_000.0,
		)
		self._set_ssa(employee, {"vpf_mode": "Percentage", "vpf_percentage": 5})
		slip.insert()

		from india_payroll.india_payroll.epf import EPF_EMPLOYEE_RATE, _epfo_round

		paid_wage = flt(slip.earnings[0].amount)
		self.assertLess(paid_wage, 10_000, "LOP did not reduce the paid wage")
		self.assertEqual(
			self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT),
			_epfo_round(paid_wage * EPF_EMPLOYEE_RATE),
		)
		self.assertEqual(self._amount(slip, "deductions", VPF_COMPONENT), _epfo_round(paid_wage * 0.05))

	def test_pf_wage_counts_only_basic_da_ra_and_special_allowance(self):
		"""
		PF wage is an inclusion list: only Basic, Dearness Allowance, Retaining
		Allowance and Special Allowance attract EPF. Every other earning (HRA, conveyance, bonus) is
		ignored, as is anything sourced from an Additional Salary even when the
		component itself reads as Basic/DA.
		"""
		from india_payroll.india_payroll.epf import _compute_pf_wage

		doc = frappe._dict(
			company="_Test Company",
			earnings=[
				frappe._dict(salary_component="Basic Salary", default_amount=20_000, amount=20_000),
				frappe._dict(salary_component="Dearness Allowance", default_amount=4_000, amount=4_000),
				frappe._dict(salary_component="Retaining Allowance", default_amount=1_000, amount=1_000),
				frappe._dict(salary_component="HRA", default_amount=8_000, amount=8_000),
				frappe._dict(salary_component="Conveyance Allowance", default_amount=1_600, amount=1_600),
				frappe._dict(salary_component="Special Allowance", default_amount=9_000, amount=9_000),
				frappe._dict(
					salary_component="Basic Arrear",
					default_amount=5_000,
					amount=5_000,
					additional_salary="ADSAL-0001",
				),
			],
		)

		# Basic 20,000 + DA 4,000 + RA 1,000 + Special 9,000. Everything else drops out.
		self.assertEqual(_compute_pf_wage(doc), 34_000)

	def test_is_pf_wage_component_heuristic(self):
		"""The name heuristic recognises Basic/DA/RA/Special Allowance spellings and nothing else."""
		from india_payroll.india_payroll.epf import is_pf_wage_component

		for name in (
			"Basic",
			"Basic Salary",
			"Basic Pay",
			"BASIC WAGES",
			"Basic + DA",
			"Basic + D.A.",
			"Dearness Allowance",
			"Dearness Allowance (DA)",
			"DA",
			"Retaining Allowance",
			"Retaining Allowance (RA)",
			"RA",
			"R.A.",
			"Special Allowance",
			"Spl. Allowance",
			"Spl Allow",
			"EPF Test Basic",
		):
			self.assertTrue(is_pf_wage_component(name), f"{name!r} should be PF wage")

		for name in (
			"House Rent Allowance",
			"HRA",
			"Conveyance Allowance",
			"Medical Allowance",
			"Special Bonus",
			"Performance Bonus",
			"Leave Encashment",
			"Daily Allowance",
			"Retention Bonus",
			"Arrear",
			"",
			None,
		):
			self.assertFalse(is_pf_wage_component(name), f"{name!r} should not be PF wage")

	def test_pf_wage_zero_when_no_basic_component(self):
		"""A structure with no recognisable Basic/DA earning yields no PF wage."""
		from india_payroll.india_payroll.epf import _compute_pf_wage

		doc = frappe._dict(
			company="_Test Company",
			earnings=[
				frappe._dict(salary_component="Fixed Pay", default_amount=50_000, amount=50_000),
				frappe._dict(salary_component="HRA", default_amount=20_000, amount=20_000),
			],
		)

		self.assertEqual(_compute_pf_wage(doc), 0)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_not_applicable_no_epf_rows(self):
		"""
		Employee.epf_applicable = 0 must suppress the employee EPF deduction,
		even when EPF is enabled in Payroll Settings.
		"""
		_, slip = self._make_salary_slip(
			"test_epf_not_applicable@indiapayroll.com",
			"Test EPF Not Applicable Structure",
			15_000.0,
			epf_applicable=False,
		)
		slip.insert()

		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 0)
		self.assertEqual(self._amount(slip, "deductions", VPF_COMPONENT), 0)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 0, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_disabled_setting_no_epf_rows(self):
		"""
		Master switch off → no employee EPF rows even if Employee.epf_applicable
		is on.
		"""
		_, slip = self._make_salary_slip(
			"test_epf_disabled_setting@indiapayroll.com",
			"Test EPF Disabled Setting Structure",
			15_000.0,
		)
		slip.insert()

		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 0)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_epf_injected_in_preview(self):
		"""
		Regression: statutory deductions must be injected during the salary slip
		preview (``process_salary_structure``), not only on save.

		The injectors run via the ``apply_regional_deductions`` regional override
		called inside ``calculate_net_pay``, so driving the preview path alone (no
		insert/save) must still produce the EPF deduction row.
		"""
		gross = float(EPF_PREVIOUS_WAGE_CEILING)
		_, slip = self._make_salary_slip(
			"test_epf_preview@indiapayroll.com",
			"Test EPF Preview Structure",
			gross,
		)

		# Drive only the preview path — never insert the slip.
		slip.process_salary_structure(for_preview=1)

		self.assertEqual(self._amount(slip, "deductions", EPF_EMPLOYEE_COMPONENT), 1_800)
		self.assertEqual(slip.docstatus, 0, "Preview must not persist the salary slip")

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_net_pay_reduced_only_by_employee_share(self):
		"""
		Net pay must drop only by Employee PF + VPF.  Employer contributions
		sit in employer_contributions, so they cannot shift net pay or gross.
		"""
		gross = float(EPF_PREVIOUS_WAGE_CEILING)
		employee, slip = self._make_salary_slip(
			"test_epf_net_pay@indiapayroll.com",
			"Test EPF Net Pay Structure",
			gross,
		)
		self._set_ssa(employee, {"vpf_mode": "Percentage", "vpf_percentage": 5})
		slip.insert()

		expected_deduction = 1_800 + 750  # employee 12% + VPF 5%
		self.assertAlmostEqual(slip.total_deduction, expected_deduction, places=2)
		self.assertAlmostEqual(slip.gross_pay, gross, places=2)
		self.assertAlmostEqual(slip.net_pay, gross - expected_deduction, places=2)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_employer_epf_on_slip_without_structure_rows(self):
		gross = float(EPF_PREVIOUS_WAGE_CEILING)
		_, slip = self._make_salary_slip(
			"test_epf_employer_on_slip@indiapayroll.com",
			"Test EPF Employer On Slip Structure",
			gross,
		)
		slip.insert()

		self.assertEqual(self._amount(slip, "employer_contributions", EPS_COMPONENT), 1_250)
		self.assertEqual(self._amount(slip, "employer_contributions", EPF_EMPLOYER_COMPONENT), 550)
		self.assertEqual(self._amount(slip, "employer_contributions", EDLI_COMPONENT), 75)
		self.assertEqual(self._amount(slip, "employer_contributions", EPF_ADMIN_COMPONENT), 75)
		self.assertAlmostEqual(slip.gross_pay, gross, places=2)
		self.assertAlmostEqual(slip.net_pay, gross - 1_800, places=2)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{
			"enable_epf": 1,
			"enable_professional_tax": 0,
			"enable_esic": 0,
			"enable_lwf": 0,
			"payroll_based_on": "Attendance",
			"consider_unmarked_attendance_as": "Present",
		},
	)
	def test_employer_epf_on_lop_matches_epf_register(self):
		from india_payroll.india_payroll.report.employee_provident_fund_register.employee_provident_fund_register import (
			execute,
		)

		employee, slip = self._make_lop_salary_slip(
			"test_epf_employer_lop@indiapayroll.com",
			"Test EPF Employer LOP Structure",
			16_000.0,
		)
		slip.insert()
		slip.submit()

		rows = execute(frappe._dict({"company": "_Test Company", "from_year": 2026, "month": "June"}))[1]
		row = next(r for r in rows if r["employee"] == employee)

		self.assertEqual(self._amount(slip, "employer_contributions", EPS_COMPONENT), row["eps_contribution"])
		self.assertEqual(
			self._amount(slip, "employer_contributions", EPF_EMPLOYER_COMPONENT), row["employer_epf_diff"]
		)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_employer_epf_reaches_ctc(self):
		employee, _ = self._make_salary_slip(
			"test_epf_employer_ctc@indiapayroll.com",
			"Test EPF Employer CTC Structure",
			float(EPF_PREVIOUS_WAGE_CEILING),
		)
		ssa = frappe.get_doc("Salary Structure Assignment", self._set_ssa(employee, {"epf_applicable": 1}))
		ssa.calculate_ctc_and_gross()

		rows = {
			r.salary_component: r.default_amount
			for r in ssa.get_evaluated_components()["employer_contributions"]
		}
		self.assertEqual(rows.get(EPS_COMPONENT), 1_250)
		self.assertEqual(rows.get(EPF_EMPLOYER_COMPONENT), 550)
		self.assertAlmostEqual(ssa.ctc - ssa.annual_gross_earning, (1_800 + 75 + 75) * 12, places=2)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_no_employer_epf_when_not_applicable(self):
		_, slip = self._make_salary_slip(
			"test_epf_employer_not_applicable@indiapayroll.com",
			"Test EPF Employer Not Applicable Structure",
			15_000.0,
			epf_applicable=False,
		)
		slip.insert()

		for component in EPF_EMPLOYER_COMPONENTS:
			self.assertEqual(self._amount(slip, "employer_contributions", component), 0)

	@HRMSTestSuite.change_settings(
		"Payroll Settings",
		{"enable_epf": 1, "enable_professional_tax": 0, "enable_esic": 0, "enable_lwf": 0},
	)
	def test_structure_employer_rows_kept_when_not_applicable(self):
		employee = make_employee("test_epf_employer_structure_rows@indiapayroll.com", company="_Test Company")
		structure = make_salary_structure(
			"Test EPF Employer Structure Rows Structure",
			"Monthly",
			company="_Test Company",
			currency="INR",
			earnings=_EPF_TEST_EARNINGS,
			deductions=[],
			other_details={
				"employer_contributions": [
					{"salary_component": EPF_EMPLOYER_COMPONENT, "abbr": "EREPF", "amount": 1_000}
				]
			},
		)
		ssa = create_salary_structure_assignment(
			employee, structure.name, from_date="2026-04-01", company="_Test Company", base=15_000
		)
		frappe.db.set_value("Salary Structure Assignment", ssa.name, "epf_applicable", 0)

		slip = make_salary_slip(structure.name, employee=employee, posting_date="2026-04-01")
		slip.insert()

		self.assertEqual(self._amount(slip, "employer_contributions", EPF_EMPLOYER_COMPONENT), 1_000)
		self.assertEqual(self._amount(slip, "employer_contributions", EDLI_COMPONENT), 0)
