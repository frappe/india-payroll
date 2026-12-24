# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

from india_payroll.india_payroll.employer_contributions import set_slip_employer_contributions
from india_payroll.india_payroll.epf import apply_epf
from india_payroll.india_payroll.esi import apply_esi
from india_payroll.india_payroll.lwf import apply_lwf
from india_payroll.india_payroll.professional_tax import apply_professional_tax


def apply_regional_deductions(doc) -> None:
	apply_professional_tax(doc)
	apply_esi(doc)
	apply_lwf(doc)
	apply_epf(doc)

	# Each step above replaces its row with a list filter and an append, which can leave two rows with one idx. Child rows load in idx order.
	for row_number, deduction in enumerate(doc.deductions, 1):
		deduction.idx = row_number


def apply_regional_employer_contributions(doc) -> None:
	set_slip_employer_contributions(doc)
