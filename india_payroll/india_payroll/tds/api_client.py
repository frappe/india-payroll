"""HTTP client for the TDS API.

Every call carries the site's API key in `x-api-key`; there is no login call. A
response is {"success": true, "data": {...}} or {"success": false, "error": {"code",
"message", ...}}. Files go to and come from signed URLs, which must not get the key.
"""

import hashlib
import json
import re
import time

import frappe
import requests
from frappe import _
from frappe.utils import cint

from india_payroll.india_payroll.tds.settings import get_api_key, throw_missing_api_key

BASE_URL = "https://api.taxrail.dev/tds"
REQUEST_TIMEOUT = 60
RETRY_DELAYS = (1, 3)  # seconds

INTEGRATION_SERVICE = "TDS API"
MASK = "***masked***"

# Header/body keys whose values must never be written to logs. A frozenset so it
# cannot be mutated in place at runtime (defense-in-depth against accidental edits).
SENSITIVE_KEYS = frozenset({"x-api-key", "otp", "password", "webhook_secret"})
# `code` is the e-filing code in a request, but the error code in a response.
SENSITIVE_REQUEST_KEYS = SENSITIVE_KEYS | {"code"}
URL_SIGNATURE = re.compile(r"(https?://[^\s\"'?]+)\?[^\s\"']*")


class TDSAPIError(frappe.ValidationError):
	"""The TDS API refused a call, or could not be reached.

	`code` is the API's error code. `temporary` is true when the same call may work
	later, so an open job must not be given up because of it.
	"""

	def __init__(self, message: str, code: str | None = None, status: int | None = None):
		super().__init__(message)
		self.code = code
		self.status = status
		self.temporary = status is None or status == 429 or status >= 500


class TDSClient:
	def __init__(self) -> None:
		if not frappe.get_cached_value("Payroll Settings", "Payroll Settings", "enable_tds_filing"):
			frappe.throw(_("TDS Return Filing is not enabled in Payroll Settings."))

		# Offline mode for demos: canned answers, so the whole flow runs without the API.
		self.mock = cint(frappe.conf.get("tds_api_mock"))
		self.api_key = get_api_key()
		if not self.mock and not self.api_key:
			throw_missing_api_key()

		self.base_url = (frappe.conf.get("tds_api_base_url") or BASE_URL).rstrip("/")
		self._session = requests.Session()

	# ------------------------------------------------------------- requests
	def request(
		self,
		method: str,
		path: str,
		json_body: dict | None = None,
		reference_doctype: str | None = None,
		reference_name: str | None = None,
	) -> dict:
		"""Call the API and return the response's `data`.

		Only calls that are safe to repeat are repeated: reads, and creates that carry
		an idempotency key. Anything else may have sent a code or filed a return. A web
		request does not wait for repeats: the person can press the button again.
		"""
		if self.mock:
			from india_payroll.india_payroll.tds.mock_api import mock_response

			output = {"success": True, "data": mock_response(method, path, json_body or {})}
			self._log(method, f"mock://{path}", json_body, output, None, reference_doctype, reference_name)
			return output["data"]

		repeatable = (method == "GET" or "idempotency_key" in (json_body or {})) and not frappe.request
		for delay in (*RETRY_DELAYS, None) if repeatable else (None,):
			try:
				return self._send(method, path, json_body, reference_doctype, reference_name)
			except TDSAPIError as e:
				if delay is None or not e.temporary or e.status == 429:
					frappe.throw(str(e), e)
				time.sleep(delay)

	def _send(self, method, path, json_body, reference_doctype, reference_name) -> dict:
		url = f"{self.base_url}/{path}"
		output = error = None
		try:
			response = self._session.request(
				method, url, headers={"x-api-key": self.api_key}, json=json_body, timeout=REQUEST_TIMEOUT
			)
			try:
				output = response.json()
			except ValueError:
				output = {"raw": response.text[:2000]}

			if response.status_code >= 400 or not isinstance(output, dict) or not output.get("success"):
				error = output
				raise _api_error(output, response)
			return output.get("data") or {}
		except requests.RequestException as e:
			error = {"exception": str(e)}
			raise TDSAPIError(_("Could not reach the TDS API: {0}").format(_without_signature(str(e)))) from e
		finally:
			self._log(method, url, json_body, output, error, reference_doctype, reference_name)

	# ---------------------------------------------------------- signed URLs
	def upload(self, url: str, content: bytes, reference_doctype=None, reference_name=None) -> None:
		"""PUT a file to the signed URL a job returned. The upload is what starts the job."""
		# The MD5 is what storage returns as the ETag, so the log can prove what was sent.
		sent = {"bytes": len(content), "md5": hashlib.md5(content).hexdigest()}
		output = error = None
		try:
			if self.mock:
				output = {"status_code": 200}
				return
			response = self._session.put(url, data=content, timeout=REQUEST_TIMEOUT)
			output = {
				"status_code": response.status_code,
				"etag": response.headers.get("ETag"),
				# Storage reports failures as an XML body (e.g. SignatureDoesNotMatch).
				"body": (response.text or "")[:2000],
			}
			if response.status_code >= 400:
				error = output
				message = _("The file upload failed (HTTP {0}): {1}").format(
					response.status_code, (response.text or "").strip()[:300] or _("no response body")
				)
				frappe.throw(message, TDSAPIError(message, status=response.status_code))
		except requests.RequestException as e:
			error = {"exception": str(e)}
			message = _("Could not upload the file: {0}").format(_without_signature(str(e)))
			frappe.throw(message, TDSAPIError(message))
		finally:
			self._log("PUT", url, sent, output, error, reference_doctype, reference_name)

	def fetch_file(self, url: str) -> bytes:
		"""Download a result from the signed URL a job returned."""
		output = error = None
		try:
			if self.mock:
				from india_payroll.india_payroll.tds.mock_api import mock_file

				content = mock_file(url)
			else:
				response = self._session.get(url, timeout=REQUEST_TIMEOUT)
				response.raise_for_status()
				content = response.content
			output = {"status": "downloaded", "bytes": len(content)}
			return content
		except requests.RequestException as e:
			error = {"exception": str(e)}
			message = _("Could not download the file: {0}").format(_without_signature(str(e)))
			status = e.response.status_code if e.response is not None else None
			frappe.throw(message, TDSAPIError(message, status=status))
		finally:
			self._log("GET", url, None, output, error)

	# --------------------------------------------------------------- logging
	def _log(
		self, method, url, request_body, output, error, reference_doctype=None, reference_name=None
	) -> None:
		url = _without_signature(url)
		# Scrubbed by value too, in case the API or an exception echoes one of them.
		secrets = {self.api_key, *_sensitive_values(request_body)}
		try:
			log = {
				"doctype": "Integration Request",
				"integration_request_service": INTEGRATION_SERVICE,
				# varchar(140): a longer URL would make the insert fail and lose the log.
				"request_description": f"{method} {url}"[:140],
				"status": "Failed" if error else "Completed",
				"url": url,
				"data": _pretty(mask_sensitive(request_body, SENSITIVE_REQUEST_KEYS), secrets),
				"output": _pretty(mask_sensitive(output), secrets),
				"error": _pretty(mask_sensitive(error), secrets),
				"reference_doctype": reference_doctype,
				"reference_docname": reference_name,
			}
			frappe.get_doc(dict(log)).insert(ignore_permissions=True)
			if error and not frappe.flags.in_test:
				frappe.db.after_rollback.add(lambda: _keep_failed_request_log(log))
		except Exception:
			# Logging must never break the actual API workflow.
			frappe.log_error(title="TDS API request log failed")


def _api_error(output: object, response) -> TDSAPIError:
	status = response.status_code
	error = output.get("error") if isinstance(output, dict) else None
	if not isinstance(error, dict):
		return TDSAPIError(_("The TDS API returned an error (HTTP {0}).").format(status), status=status)

	message = str(error.get("message") or error.get("code") or "")
	if wait := cint(response.headers.get("Retry-After")):
		message = _("{0} Try again in {1} minute(s).").format(message, -(-wait // 60))
	return TDSAPIError(message, code=error.get("code"), status=status)


def _keep_failed_request_log(log: dict) -> None:
	"""A failed call usually fails the request too, and the rollback would take its log with it."""
	frappe.get_doc(dict(log)).insert(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep


def mask_sensitive(data: object, keys: frozenset = SENSITIVE_KEYS) -> object:
	"""Recursively mask values under sensitive keys in dicts/lists.

	Walks nested structures so a secret buried in a sub-object is masked too,
	not just top-level keys.
	"""
	if isinstance(data, dict):
		return {
			key: MASK
			if (isinstance(key, str) and key.lower() in keys and value)
			else mask_sensitive(value, keys)
			for key, value in data.items()
		}
	if isinstance(data, list | tuple):
		return [mask_sensitive(item, keys) for item in data]
	return data


def _sensitive_values(body: dict | None) -> set:
	return {value for key, value in (body or {}).items() if key in SENSITIVE_REQUEST_KEYS}


def _without_signature(text: str) -> str:
	"""A signed URL works for whoever holds it, so only the part before its signature is kept."""
	return URL_SIGNATURE.sub(r"\1", text)


def _pretty(value: object, secrets: set) -> str | None:
	if value is None:
		return None
	text = json.dumps(value, indent=2, default=str)
	for secret in secrets:
		if secret:
			text = text.replace(str(secret), MASK)
	return _without_signature(text)


# ------------------------------------------------------- last failed request
def get_last_failed_request(reference_doctype: str, reference_name: str) -> dict | None:
	"""The document's latest API call, when it failed, for users who cannot open Integration Request."""
	last = frappe.get_all(
		"Integration Request",
		filters={
			"integration_request_service": INTEGRATION_SERVICE,
			"reference_doctype": reference_doctype,
			"reference_docname": reference_name,
		},
		fields=["name", "status", "error", "request_description", "creation"],
		order_by="creation desc",
		limit=1,
	)
	if not last or last[0].status != "Failed":
		return None

	request = last[0]
	return {
		"name": request.name if frappe.has_permission("Integration Request", "read") else None,
		"request": request.request_description,
		"creation": request.creation,
		"message": _request_error_message(request.error),
	}


def _request_error_message(error: str | None) -> str:
	try:
		parsed = json.loads(error or "")
	except ValueError:
		parsed = error
	if isinstance(parsed, dict):
		parsed = parsed.get("error") or parsed
	if isinstance(parsed, dict):
		parsed = next(
			(parsed[key] for key in ("message", "exception", "body", "raw") if parsed.get(key)), None
		)
	return str(parsed or _("The TDS API returned an error."))[:500]
