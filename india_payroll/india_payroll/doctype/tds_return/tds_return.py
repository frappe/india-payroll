# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, now_datetime

from india_payroll.india_payroll.tds.validators import (
	is_valid_deductee_pan,
	validate_pan,
	validate_tan,
)

ADDRESS_AND_CONTACT_MAP = {
	"deductor_address": {
		"address_line1": "deductor_flat_door_block_number",
		"address_line2": "deductor_road_street",
		"county": "deductor_area_locality",
		"city": "deductor_district",
		"state": "deductor_state",
		"pincode": "deductor_postal_code",
		"country": "deductor_country",
	},
	"deductor_contact": {
		"email_id": "deductor_email",
		"mobile_no": "deductor_contact_number",
	},
	"responsible_person_contact": {
		"full_name": "responsible_person_name",
		"designation": "responsible_person_designation",
		"email_id": "rp_email",
		"mobile_no": "rp_contact_number",
	},
	"rp_address": {
		"address_line1": "rp_flat_door_block_number",
		"address_line2": "rp_road_street",
		"county": "rp_area_locality",
		"city": "rp_district",
		"state": "rp_state",
		"pincode": "rp_postal_code",
		"country": "rp_country",
	},
}


class TDSReturn(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from india_payroll.india_payroll.doctype.tds_return_action.tds_return_action import TDSReturnAction
		from india_payroll.india_payroll.doctype.tds_return_deductee.tds_return_deductee import (
			TDSReturnDeductee,
		)

		acknowledgement_number: DF.Data | None
		amended_from: DF.Link | None
		company: DF.Link
		conso_file: DF.Attach | None
		csi_file: DF.Attach | None
		deductees: DF.Table[TDSReturnDeductee]
		deductor_name: DF.Data | None
		filing_actions: DF.Table[TDSReturnAction]
		filing_date: DF.Datetime | None
		filing_status: DF.Data | None
		financial_year: DF.Link
		form_27a: DF.Attach | None
		form_type: DF.Literal["24Q"]
		fvu_file: DF.Attach | None
		no_previous_statement: DF.Check
		pan: DF.Data | None
		previous_receipt_number: DF.Data | None
		quarter: DF.Literal["Q1", "Q2", "Q3", "Q4"]
		receipt_file: DF.Attach | None
		responsible_person_designation: DF.Data | None
		responsible_person_name: DF.Data | None
		responsible_person_pan: DF.Data | None
		return_type: DF.Literal["Original", "Revised"]
		sheet_json_file: DF.Attach | None
		tan: DF.Data | None
		token_number: DF.Data | None
		total_amount_paid: DF.Currency
		total_tax_deducted: DF.Currency
		total_tax_deposited: DF.Currency
		txt_file: DF.Attach | None
		validation_issues: DF.Code | None
	# end: auto-generated types

	def onload(self) -> None:
		from india_payroll.india_payroll.tds.api_client import get_last_failed_request
		from india_payroll.india_payroll.tds.efile import is_unconfirmed
		from india_payroll.india_payroll.tds.filing import unsupported_reason

		self.set_onload("api_error", get_last_failed_request(self.doctype, self.name))
		self.set_onload("unsupported_reason", unsupported_reason(self))
		self.set_onload("filing_unconfirmed", is_unconfirmed(self))

	def validate(self) -> None:
		self.set_missing_deductor_values()
		self.pull_address_and_contact()
		self.validate_identity()
		self.set_previous_receipt_number()
		self.set_receipt_number()
		self.validate_deductees()
		self.calculate_totals()
		if not self.filing_status:
			self.filing_status = "Draft"

	def set_missing_deductor_values(self) -> None:
		if not self.tan:
			self.tan = frappe.db.get_value("Company", self.company, "tan")
		if not self.pan:
			self.pan = frappe.db.get_value("Company", self.company, "tax_id")

	def pull_address_and_contact(self) -> None:
		for link_field, mapping in ADDRESS_AND_CONTACT_MAP.items():
			source = self.get(link_field)
			if not source:
				continue
			doctype = "Address" if "address" in link_field else "Contact"
			values = frappe.db.get_value(doctype, source, list(mapping), as_dict=True) or {}
			for source_field, target_field in mapping.items():
				if not self.get(target_field) and values.get(source_field):
					self.set(target_field, values[source_field])

	def validate_identity(self) -> None:
		if not self.tan:
			frappe.throw(
				_("Company {0} has no TAN. Set it in the company's TDS Deductor Details.").format(
					self.company
				)
			)
		self.tan = validate_tan(self.tan, "Deductor TAN")
		if self.pan:
			self.pan = validate_pan(self.pan, "Deductor PAN")

		if self.return_type == "Revised" and not self.previous_receipt_number:
			frappe.throw(_("Previous Receipt Number is required for a Revised return."))

		# One return per (TAN, FY, quarter, form, return_type) — guard duplicates.
		duplicate = frappe.db.exists(
			"TDS Return",
			{
				"tan": self.tan,
				"financial_year": self.financial_year,
				"quarter": self.quarter,
				"form_type": self.form_type,
				"return_type": self.return_type,
				"docstatus": ["<", 2],
				"name": ["!=", self.name],
			},
		)
		if duplicate:
			frappe.throw(
				_("A {0} return for {1} {2} ({3}) already exists: {4}").format(
					self.return_type, self.financial_year, self.quarter, self.tan, duplicate
				)
			)

	def before_update_after_submit(self) -> None:
		self.set_receipt_number()

	def set_previous_receipt_number(self) -> None:
		from india_payroll.india_payroll.tds.statement import previous_quarter_token

		if self.return_type != "Original" or self.no_previous_statement:
			return
		if not self.previous_receipt_number:
			self.previous_receipt_number = previous_quarter_token(self)

	def set_receipt_number(self) -> None:
		"""Read the receipt number off the receipt, which is downloaded from the portal by hand."""
		from india_payroll.india_payroll.tds.filing import _read_attachment, receipt_number_from_pdf

		if self.receipt_file and not self.acknowledgement_number:
			self.acknowledgement_number = receipt_number_from_pdf(
				_read_attachment(self.receipt_file), self.token_number
			)

	def validate_deductees(self) -> None:
		invalid = []
		for row in self.deductees:
			if row.pan:
				row.pan = row.pan.strip().upper()
			if row.pan and not is_valid_deductee_pan(row.pan):
				invalid.append(_("Row {0}: {1}").format(row.idx, row.pan))

		if invalid:
			frappe.throw(
				_("Invalid deductee PAN (expected format AAAAA9999A, or PANNOTAVBL if unavailable):")
				+ "<br>"
				+ "<br>".join(invalid)
			)

	def calculate_totals(self) -> None:
		from india_payroll.india_payroll.tds.csi import total_deposited

		self.total_amount_paid = sum(flt(d.amount_paid) for d in self.deductees)
		self.total_tax_deducted = sum(flt(d.tax_deducted) for d in self.deductees)
		self.total_tax_deposited = total_deposited(self.company, self.financial_year, self.quarter)

	def before_submit(self) -> None:
		if self.filing_status not in ("Filed", "Accepted"):
			frappe.throw(_("A TDS Return can only be submitted after it has been successfully filed."))

	# -------------------------------------------------------------- helpers
	def add_action(
		self,
		request_type: str,
		status: str,
		job_id: str | None = None,
		request_id: str | None = None,
		integration_request: str | None = None,
		message: str | None = None,
		save: bool = True,
	) -> None:
		"""Append a row to the filing log and (optionally) persist it."""
		self.append(
			"filing_actions",
			{
				"request_type": request_type,
				"status": status,
				"creation_time": now_datetime(),
				"job_id": job_id,
				"request_id": request_id,
				"integration_request": integration_request,
				"message": message,
			},
		)
		if save:
			self.save(ignore_permissions=True)

	def set_status(self, status: str, save: bool = True) -> None:
		self.db_set("filing_status", status)
		if save:
			frappe.db.commit()  # nosemgrep: commit is required to ensure that the status change is persisted before any subsequent actions are taken.

	def get_open_job(self) -> dict | None:
		"""Return the most recent action that has an open (incomplete) job, if any."""
		from india_payroll.india_payroll.tds.filing import TERMINAL_ACTION_STATUSES

		for action in reversed(self.filing_actions):
			if action.job_id and (action.status or "").lower() not in TERMINAL_ACTION_STATUSES:
				return {
					"request_type": action.request_type,
					"job_id": action.job_id,
					"row": action.name,
				}
		return None

	# --------------------------------------------------- whitelisted actions
	@frappe.whitelist()
	def fetch_from_payroll(self) -> dict:
		from india_payroll.india_payroll.tds.data_assembly import populate_deductees

		count = populate_deductees(self)
		self.calculate_totals()
		self.save()
		return {"deductee_rows": count}

	@frappe.whitelist()
	def validate_return(self) -> str:
		from india_payroll.india_payroll.tds.filing import enqueue_step

		return enqueue_step(self.name, "validate")

	@frappe.whitelist()
	def request_csi_otp(self, mobile_number: str | None = None, reason: str | None = None) -> str:
		"""Step 1 of the CSI download: the portal sends an OTP to the deductor."""
		from india_payroll.india_payroll.tds.api_client import TDSClient
		from india_payroll.india_payroll.tds.csi import get_csi_date_range, request_csi
		from india_payroll.india_payroll.tds.validators import normalize_tax_year

		self.check_permission("write")
		mobile = mobile_number or self.csi_mobile_number
		start, end = get_csi_date_range(self.company, self.financial_year, self.quarter)
		reason = reason or _("CSI file for Form {0} {1} {2} TDS return filing").format(
			self.form_type, self.quarter, self.financial_year
		)

		request_id = request_csi(
			TDSClient(), self.tan, mobile, normalize_tax_year(self.financial_year), start, end, reason
		)
		self.db_set({"csi_reference_id": request_id, "csi_mobile_number": mobile})
		return request_id

	@frappe.whitelist()
	def submit_csi_otp(self, otp: str) -> dict:
		"""Step 2: exchange the OTP for the CSI file and attach it, or say what was wrong with it."""
		from india_payroll.india_payroll.tds.api_client import TDSClient
		from india_payroll.india_payroll.tds.csi import validate_csi_content, verify_csi_otp
		from india_payroll.india_payroll.tds.filing import SUCCEEDED, _attach

		frappe.form_dict.pop("args", None)  # has the OTP, and an Error Log entry shows the request's values
		self.check_permission("write")
		if not self.csi_reference_id:
			frappe.throw(_("Request the CSI OTP first."))

		client = TDSClient()
		result = verify_csi_otp(client, self.csi_reference_id, otp)
		if result["status"] != SUCCEEDED:
			# The same OTP request takes a few more tries, unless it has failed altogether.
			return {
				"message": (result.get("error") or {}).get("message"),
				"attempts_left": result.get("attempts_left") if result["status"] == "otp_sent" else 0,
			}

		content = client.fetch_file(result["output_url"])
		validate_csi_content(content, self.tan)
		_attach(self, "csi_file", f"{self.tan}-{self.quarter}.csi", content)
		self.db_set("csi_reference_id", None)
		return {"csi_file": self.csi_file}

	@frappe.whitelist()
	def check_challans_on_traces(self) -> dict:
		"""Match the period's challans against TRACES, and list TRACES challans not yet recorded."""
		from india_payroll.india_payroll.doctype.tds_challan.tds_challan import get_challans_for_period
		from india_payroll.india_payroll.tds.challans import (
			TDS_TYPE_ORDER,
			TracesCredentialsRequired,
			challan_key,
			recorded_challan_keys,
			summarize,
			traces_key,
			traces_values,
		)

		frappe.has_permission("TDS Challan", "write", throw=True)
		try:
			found = {traces_key(c): c for c in self._search_traces_challans()}
		except TracesCredentialsRequired as e:
			return {"credentials_required": True, "message": str(e)}

		recorded = []
		for challan in get_challans_for_period(self.company, self.financial_year, self.quarter):
			key = challan_key(challan.bsr_code, challan.challan_serial_no, challan.challan_date)
			values = traces_values(found.get(key))
			frappe.db.set_value("TDS Challan", challan.name, values)
			recorded.append(
				{
					"name": challan.name,
					"bsr_code": challan.bsr_code,
					"challan_serial": challan.challan_serial_no,
					"deposit_date": challan.challan_date,
					"amount": flt(challan.deposit_amount),
					"traces_status": values["traces_status"],
					"traces_amount": values["traces_amount"],
				}
			)

		known = recorded_challan_keys(self.company)
		unrecorded = [summarize(c) for key, c in found.items() if key not in known]
		unrecorded.sort(key=lambda c: (TDS_TYPE_ORDER.index(c["tds_type"]), str(c["deposit_date"] or "")))
		return {"recorded": recorded, "unrecorded": unrecorded}

	@frappe.whitelist()
	def import_traces_challans(self, challans: list | str) -> list[str]:
		"""Create draft TDS Challans for TRACES challans, picked by BSR code, serial and date."""
		from india_payroll.india_payroll.tds.challans import (
			TracesCredentialsRequired,
			challan_key,
			new_challan_values,
			recorded_challan_keys,
			traces_key,
		)

		frappe.has_permission("TDS Challan", "create", throw=True)
		if isinstance(challans, str):
			challans = frappe.parse_json(challans)
		wanted = {challan_key(c["bsr_code"], c["challan_serial"], c["deposit_date"]) for c in challans}
		wanted -= recorded_challan_keys(self.company)

		try:
			found = self._search_traces_challans()
		except TracesCredentialsRequired:
			# It is only kept for a few minutes, and the list may have been open for longer.
			frappe.throw(_("The TRACES login has ended. Run 'Check Challans on TRACES' again."))

		created = []
		for challan in found:
			if traces_key(challan) not in wanted:
				continue
			doc = frappe.new_doc("TDS Challan")
			doc.update(
				{
					"company": self.company,
					"financial_year": self.financial_year,
					"quarter": self.quarter,
					**new_challan_values(challan),
				}
			)
			doc.insert()
			created.append(doc.name)
		return created

	def _search_traces_challans(self) -> list[dict]:
		from india_payroll.india_payroll.tds.api_client import TDSClient
		from india_payroll.india_payroll.tds.challans import get_search_range, search_challans

		start, end = get_search_range(self.company, self.financial_year, self.quarter)
		return search_challans(
			TDSClient(),
			self.tan,
			start,
			end,
			reference_doctype=self.doctype,
			reference_name=self.name,
		)

	@frappe.whitelist()
	def skip_validation(self, reason: str) -> None:
		from india_payroll.india_payroll.tds.filing import skip_validation

		return skip_validation(self.name, reason)

	@frappe.whitelist()
	def generate_txt(self) -> str:
		from india_payroll.india_payroll.tds.filing import enqueue_step

		return enqueue_step(self.name, "generate_txt")

	@frappe.whitelist()
	def generate_fvu(self) -> str:
		from india_payroll.india_payroll.tds.filing import enqueue_step

		return enqueue_step(self.name, "generate_fvu")
