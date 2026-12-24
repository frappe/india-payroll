"""Challan helpers for TDS filing.

The CSI (Challan Status Inquiry) file is required alongside the TXT to generate
the FVU. It comes from the e-filing portal in two steps, verified with an OTP that
the portal sends to a mobile number:

    POST /csi/requests              -> request_id, OTP sent
    POST /csi/requests/{id}/verify  -> output_url

Because a human has to read the OTP, this cannot run inside the background filing
job; it is driven from the return instead, and the CSI can always be attached by
hand as well.
"""

import re

import frappe
from frappe import _
from frappe.utils import flt, getdate

from india_payroll.india_payroll.doctype.tds_challan.tds_challan import get_challans_for_period

CSI_REASON_MIN_LENGTH = 20


def get_csi_date_range(company: str, financial_year: str, quarter: str) -> tuple:
	"""The CSI filters on deposit date, and a quarter's challans are deposited after it ends."""
	from india_payroll.india_payroll.tds.data_assembly import get_quarter_date_range

	start, end = get_quarter_date_range(financial_year, quarter)
	deposit_dates = [
		getdate(c.challan_date)
		for c in get_challans_for_period(company, financial_year, quarter)
		if c.challan_date
	]
	if deposit_dates:
		start = min(start, *deposit_dates)
		end = max(end, *deposit_dates)
	return start, end


def validate_csi_content(content: bytes, tan: str) -> None:
	"""The portal answers an empty range with a plain-text message instead of a CSI file."""
	text = (content or b"").decode("utf-8", errors="replace").strip()
	header = text.splitlines()[0].split("^") if text else []
	if len(header) < 2 or header[1].strip().upper() != tan.upper():
		frappe.throw(
			_(
				"The portal has no usable CSI file for TAN {0} (it replied: {1}). Check that the "
				"challans for this period appear in the TIN Challan Status Inquiry."
			).format(tan, text[:100] or _("empty response"))
		)


def get_challan_rows(company: str, financial_year: str, quarter: str) -> list:
	"""Submitted challans for the period. Shaping into sheet columns is the caller's job."""
	challans = get_challans_for_period(company, financial_year, quarter)
	if not challans:
		frappe.throw(
			_("No submitted TDS Challan found for {0} / {1} / {2}. Record the challan(s) first.").format(
				company, financial_year, quarter
			)
		)
	return challans


def total_deposited(company: str, financial_year: str, quarter: str) -> float:
	"""Sum of TDS deposited via challans for the period (for reconciliation)."""
	challans = get_challans_for_period(company, financial_year, quarter)
	return sum(flt(c.deposit_amount) for c in challans)


def request_csi(client, tan: str, mobile_number: str, tax_year: str, from_date, to_date, reason: str) -> str:
	"""Start the CSI download: the portal sends an OTP to the deductor. Returns the request's id."""
	mobile = re.sub(r"\D", "", mobile_number or "")[-10:]
	if not re.fullmatch(r"[6-9][0-9]{9}", mobile):
		frappe.throw(_("A valid 10-digit mobile number is required for the CSI OTP."))

	reason = (reason or "").strip()
	if len(reason) < CSI_REASON_MIN_LENGTH:
		frappe.throw(
			_("Give a reason of at least {0} characters for the CSI download.").format(CSI_REASON_MIN_LENGTH)
		)

	return client.request(
		"POST",
		"csi/requests",
		{
			"tan": tan,
			"mobile": mobile,
			"tax_year": tax_year,
			"from": str(getdate(from_date)),
			"to": str(getdate(to_date)),
			"consent": "Y",
			"reason": reason,
		},
	)["request_id"]


def verify_csi_otp(client, request_id: str, otp: str) -> dict:
	"""Send the OTP. The answer's `status` is `succeeded`, or `otp_sent` when the OTP was wrong."""
	return client.request("POST", f"csi/requests/{request_id}/verify", {"otp": (otp or "").strip()})
