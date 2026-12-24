"""E-filing a return on the Income Tax Department's portal.

The API logs in to the portal as the TAN's user, uploads the FVU and saves a draft. The
portal then sends a code to the TAN's principal contact, and the code submits the
statement. A person has to be there for the password and the code, so the form's dialog
drives these calls:

    POST   /efile/jobs                    -> preparing, then ready
    POST   /efile/jobs/{id}/verification  -> awaiting_code, code sent
    POST   /efile/jobs/{id}/verify        -> succeeded, filed
    DELETE /efile/jobs/{id}               -> cancelled

The password and the code are only ever passed on: not stored, queued or logged.
"""

import re

import frappe
from frappe import _
from frappe.utils import cint, get_datetime, get_user_display_id

from india_payroll import telemetry
from india_payroll.india_payroll.tds.api_client import TDSAPIError, TDSClient
from india_payroll.india_payroll.tds.filing import (
	STEP_SPECS,
	SUCCEEDED,
	UNCONFIRMED,
	_check_precondition,
	_extract_from_zip,
	_read_attachment,
	_update_action,
	apply_job,
	check_supported,
	idempotency_key,
	poll_return,
	start_job,
	statement_fields,
)

EFILE_PATH = STEP_SPECS["e_file"]["path"]
JOB_ID = re.compile(r"[0-9a-f]{32}")

# The parts of a job the dialog shows.
VIEW_FIELDS = (
	"status",
	"available_methods",
	"method",
	"code_sent",
	"masked_mobile",
	"attempts_left",
	"acknowledgement_number",
	"error",
)


@frappe.whitelist(methods=["POST"])
def start(
	return_name: str,
	password: str,
	end_other_session: bool | int | str = False,
	confirmed_not_filed: bool | int | str = False,
) -> dict:
	"""Log in to the portal and prepare the filing."""
	doc = _get_return(return_name)
	check_supported(doc)
	_check_precondition(doc, "e_file")
	if is_unconfirmed(doc) and not cint(confirmed_not_filed):
		frappe.throw(
			_(
				"The last attempt may have filed this return. Check the filed forms on the e-filing "
				"portal, and file again only if it is not there."
			)
		)

	body = {
		**statement_fields(doc),
		"password": password,
		"end_other_session": bool(cint(end_other_session)),
		"idempotency_key": idempotency_key(doc, "e_file"),
	}
	if fvu_job_id := _fvu_job_id(doc):
		body["fvu_job_id"] = fvu_job_id

	client, log = TDSClient(), {"reference_doctype": doc.doctype, "reference_name": doc.name}
	job = client.request("POST", EFILE_PATH, body, **log)
	if upload_url := job.get("upload_url"):
		# The API keeps an FVU for a day. After that it needs the file again.
		client.upload(upload_url, _fvu_content(doc), **log)

	start_job(doc, "e_file", job)
	telemetry.on_filing_step_started(doc, "e_file")
	return _view(apply_job(doc.name, client, job))


@frappe.whitelist(methods=["POST"])
def get_status(return_name: str) -> dict:
	doc = _get_return(return_name)
	if job := poll_return(doc.name):
		return _view(job)
	# The API gave no answer this time, or the scheduled poll has just closed the job.
	return {"status": "unknown" if _find_open_job(doc) else "closed"}


@frappe.whitelist(methods=["POST"])
def send_code(return_name: str, method: str) -> dict:
	"""Have the portal send a code, or use one the person already has. Again, to resend it."""
	doc = _get_return(return_name)
	return _view(_call(doc, TDSClient(), "POST", "/verification", {"method": method}))


@frappe.whitelist(methods=["POST"])
def verify(return_name: str, code: str) -> dict:
	"""Submit the statement with the code. This is what files the return."""
	frappe.form_dict.pop("code", None)  # an Error Log entry shows the request's values
	doc = _get_return(return_name)
	client = TDSClient()
	try:
		job = _call(doc, client, "POST", "/verify", {"code": code.strip()})
	except TDSAPIError as e:
		if e.status == 429 or not (e.temporary or e.status == 409):
			raise
		# It may have been submitted all the same. Read the job, and never send the code again.
		frappe.clear_last_message()
		return {**get_status(return_name), "message": str(e)}
	return _view(apply_job(doc.name, client, job))


@frappe.whitelist(methods=["POST"])
def cancel(return_name: str) -> dict:
	doc = _get_return(return_name)
	client = TDSClient()
	try:
		job = _call(doc, client, "DELETE")
	except TDSAPIError as e:
		if e.status != 409:
			raise
		# Too late: it has ended, or is being submitted.
		frappe.clear_last_message()
		return get_status(return_name)
	return _view(apply_job(doc.name, client, job))


@frappe.whitelist(methods=["POST"])
def record_filing(return_name: str, token_number: str, filing_date: str) -> None:
	"""Mark a return as filed when only the portal shows that its last attempt went through."""
	doc = _get_return(return_name)
	if not is_unconfirmed(doc):
		frappe.throw(_("Only a filing the portal did not confirm can be recorded by hand."))

	token_number = token_number.strip()
	if not re.fullmatch(r"\d{15}", token_number):
		frappe.throw(_("The token number has 15 digits."))

	doc.token_number = token_number
	doc.filing_date = get_datetime(filing_date)
	doc.set_status(STEP_SPECS["e_file"]["done"], save=False)
	doc.add_action(
		STEP_SPECS["e_file"]["label"],
		SUCCEEDED,
		message=_("Found on the portal and recorded by {0}.").format(get_user_display_id()),
	)


def is_unconfirmed(doc) -> bool:
	"""True when the last attempt may have filed the return without anyone knowing."""
	rows = [
		row.status
		for row in doc.filing_actions
		if row.request_type == STEP_SPECS["e_file"]["label"] and row.job_id
	]
	return bool(rows) and rows[-1] == UNCONFIRMED and doc.filing_status == "Failed"


def close_cancelled_efile(doc, job: dict) -> None:
	"""Nothing was filed, so the return goes back to where it can be filed from."""
	_update_action(doc, job["row"], "cancelled")
	doc.set_status(STEP_SPECS["generate_fvu"]["done"], save=False)
	doc.save(ignore_permissions=True)


# ----------------------------------------------------------------- helpers
def _get_return(name: str):
	doc = frappe.get_doc("TDS Return", name)
	doc.check_permission("write")
	if doc.docstatus != 0:
		frappe.throw(_("This return has already been submitted."))
	return doc


def _find_open_job(doc) -> dict | None:
	job = doc.get_open_job()
	return job if job and job["request_type"] == STEP_SPECS["e_file"]["label"] else None


def _call(doc, client: TDSClient, method: str, action: str = "", body: dict | None = None) -> dict:
	job = _find_open_job(doc)
	if not job:
		frappe.throw(_("No e-filing is in progress for this return."))
	return client.request(
		method,
		f"{EFILE_PATH}/{job['job_id']}{action}",
		body,
		reference_doctype=doc.doctype,
		reference_name=doc.name,
	)


def _fvu_job_id(doc) -> str | None:
	"""The job that made the return's FVU, so that the API can use its own copy."""
	label = STEP_SPECS["generate_fvu"]["label"]
	job_id = next(
		(
			row.job_id
			for row in reversed(doc.filing_actions)
			if row.request_type == label and row.status == SUCCEEDED
		),
		None,
	)
	return job_id if job_id and JOB_ID.fullmatch(job_id) else None


def _fvu_content(doc) -> bytes:
	content = _extract_from_zip(_read_attachment(doc.fvu_file), ".fvu")
	if not content:
		frappe.throw(_("The attached FVU File has no .fvu in it. Generate the FVU again."))
	return content


def _view(job: dict) -> dict:
	return {key: job[key] for key in VIEW_FIELDS if job.get(key) is not None}
