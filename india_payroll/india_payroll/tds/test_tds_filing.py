# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

import io
import json
import re
import zipfile
from pathlib import Path
from unittest.mock import patch

import frappe
import requests
from erpnext.setup.doctype.employee.test_employee import make_employee
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, getdate, now_datetime

from india_payroll.india_payroll.tds import (
	api_client,
	challans,
	csi,
	data_assembly,
	efile,
	filing,
	mock_api,
	statement,
)
from india_payroll.india_payroll.tds import settings as tds_settings
from india_payroll.india_payroll.tds.api_client import TDSAPIError, TDSClient, mask_sensitive
from india_payroll.india_payroll.tds.data_assembly import quarter_range_from_start
from india_payroll.india_payroll.tds.validators import (
	form_code,
	is_valid_deductee_pan,
	is_valid_pan,
	is_valid_tan,
	normalize_tax_year,
	validate_pan,
	validate_tan,
)
from india_payroll.patches.v1_0 import remove_sandbox_tds_fields

TAN = "MUMW03366G"
API_KEY = "test-api-key"
SIGNED_URL = "https://files.example/{0}?Signature=secret-signature"


# --------------------------------------------------------------- the API, faked
def _response(status_code, content=b"", headers=None):
	response = requests.Response()
	response.status_code = status_code
	response._content = content
	response.headers.update(headers or {})
	return response


def _ok(data, status_code=200):
	return _response(status_code, json.dumps({"success": True, "data": data, "request_id": "r-1"}).encode())


def _refused(status_code, code, message, **headers):
	error = {"type": "request_error", "code": code, "message": message, "source": "taxrail"}
	body = {"success": False, "error": error, "request_id": "r-1"}
	return _response(status_code, json.dumps(body).encode(), headers)


def _job(status, **data):
	return _ok({"job_id": "a" * 32, "status": status, **data})


def _created(*uploads):
	return _ok(
		{
			"job_id": "a" * 32,
			"status": "created",
			"upload_urls": {name: SIGNED_URL.format(f"upload-{name}") for name in uploads},
		},
		201,
	)


class _FakeAPI:
	"""Stands in for the HTTP session: gives its answers in order, and keeps every call."""

	def __init__(self, *answers, files=None):
		self.answers = list(answers)
		self.files = files or {}
		self.calls = []
		self.uploads = {}

	def request(self, method, url, headers=None, json=None, timeout=None):
		self.calls.append(
			frappe._dict(
				method=method, path=url.removeprefix(f"{api_client.BASE_URL}/"), headers=headers, body=json
			)
		)
		answer = self.answers.pop(0)
		if isinstance(answer, Exception):
			raise answer
		return answer

	def put(self, url, data=None, timeout=None):
		self.uploads[url.split("?")[0].rsplit("/", 1)[-1]] = data
		return _response(200, headers={"ETag": '"abc123"'})

	def get(self, url, timeout=None):
		name = url.split("?")[0].rsplit("/", 1)[-1]
		if name not in self.files:
			response = _response(404)
			response.url = url
			return response
		return _response(200, self.files[name])


class _APITestCase(IntegrationTestCase):
	"""Runs the real client against `_FakeAPI`."""

	def setUp(self):
		self.enterContext(patch.dict(frappe.conf, {"ic_api_secret": API_KEY}))
		self.enterContext(self.change_settings("Payroll Settings", {"enable_tds_filing": 1}, commit=False))
		self.enterContext(patch.object(api_client.time, "sleep"))

	def use_api(self, *answers, files=None):
		api = _FakeAPI(*answers, files=files)
		self.enterContext(patch.object(api_client.requests, "Session", return_value=api))
		return api


class TestTDSValidators(IntegrationTestCase):
	def test_valid_pan(self):
		self.assertTrue(is_valid_pan("ABCPK1234E"))
		self.assertTrue(is_valid_pan("abcpk1234e"))  # case-insensitive

	def test_invalid_pan(self):
		for bad in ("", None, "ABCPK1234", "1234567890", "ABCP1234EE"):
			self.assertFalse(is_valid_pan(bad))
		self.assertRaises(frappe.ValidationError, validate_pan, "BAD")

	def test_valid_tan(self):
		self.assertTrue(is_valid_tan("ABCD12345E"))

	def test_invalid_tan(self):
		for bad in ("", None, "ABC12345E", "ABCD1234EE"):
			self.assertFalse(is_valid_tan(bad))
		self.assertRaises(frappe.ValidationError, validate_tan, "NOPE")

	def test_normalize_tax_year(self):
		self.assertEqual(normalize_tax_year("2026-27"), "TY 2026-27")
		self.assertEqual(normalize_tax_year("FY 2026-27"), "TY 2026-27")

	def test_deductee_pan_placeholders(self):
		self.assertTrue(is_valid_deductee_pan("ABCPK1234E"))
		self.assertTrue(is_valid_deductee_pan("pannotavbl"))
		self.assertFalse(is_valid_deductee_pan("NOTAPAN"))
		self.assertFalse(is_valid_deductee_pan(""))


class TestFormCodes(IntegrationTestCase):
	def test_old_act_keeps_legacy_codes(self):
		# Periods before 1 April 2026 stay on the Income-tax Act 1961 form names.
		self.assertEqual(form_code("24Q", "2025-26"), "24Q")
		self.assertEqual(form_code("26Q", "FY 2024-25"), "26Q")

	def test_new_act_renumbers_forms(self):
		# Income-tax Act 2025: 24Q -> 138, 26Q -> 140, 27Q -> 144, 27EQ -> 143.
		self.assertEqual(form_code("24Q", "2026-27"), "138")
		self.assertEqual(form_code("26Q", "TY 2026-27"), "140")
		self.assertEqual(form_code("27Q", "2027-28"), "144")
		self.assertEqual(form_code("27EQ", "2026-27"), "143")


class TestClient(_APITestCase):
	def _log(self):
		return frappe.get_last_doc(
			"Integration Request", {"integration_request_service": api_client.INTEGRATION_SERVICE}
		)

	def test_calls_carry_the_site_key_and_return_the_data(self):
		api = self.use_api(_ok({"challans": []}))
		self.assertEqual(TDSClient().request("POST", "challans/search", {"tan": TAN}), {"challans": []})
		self.assertEqual(api.calls[0].headers, {"x-api-key": API_KEY})
		self.assertEqual((api.calls[0].method, api.calls[0].path), ("POST", "challans/search"))

	def test_a_refusal_keeps_the_code_and_the_message(self):
		self.use_api(_refused(422, "portal_refused", "TRACES refused the query."))
		with self.assertRaisesRegex(TDSAPIError, "TRACES refused the query") as raised:
			TDSClient().request("POST", "challans/search", {"tan": TAN})
		self.assertEqual(raised.exception.code, "portal_refused")
		self.assertFalse(raised.exception.temporary)

	def test_a_wait_is_told_in_minutes(self):
		self.use_api(_refused(429, "rate_limited", "Too many requests.", **{"Retry-After": "90"}))
		with self.assertRaisesRegex(TDSAPIError, r"Try again in 2 minute\(s\)"):
			TDSClient().request("GET", "txt/jobs/1")

	def test_an_answer_that_is_not_json_is_an_error(self):
		self.use_api(*[_response(502, b"<html>Bad gateway</html>")] * 3)
		with self.assertRaisesRegex(TDSAPIError, "HTTP 502"):
			TDSClient().request("GET", "txt/jobs/1")

	def test_only_calls_that_are_safe_to_repeat_are_repeated(self):
		lost = requests.ConnectionError("connection reset")
		for method, body in (("GET", None), ("POST", {"idempotency_key": "k"})):
			api = self.use_api(lost, _response(503), _ok({"job_id": "1"}))
			self.assertEqual(TDSClient().request(method, "txt/jobs", body), {"job_id": "1"})
			self.assertEqual(len({json.dumps(call.body) for call in api.calls}), 1)

		api = self.use_api(lost, _ok({}))
		self.assertRaises(TDSAPIError, TDSClient().request, "POST", "efile/jobs/1/verify", {"code": "1"})
		self.assertEqual(len(api.calls), 1)

	def test_secrets_do_not_reach_the_log(self):
		body = {"tan": TAN, "password": "portal-password", "code": "918273", "otp": "564738"}
		answer = {"output_url": SIGNED_URL.format("out.zip"), "webhook_secret": "whsec-1", "echo": "918273"}
		self.use_api(_ok(answer))
		TDSClient().request("POST", "efile/jobs/1/verify", body)

		log = self._log()
		text = json.dumps([log.data, log.output, log.error, log.url, log.request_description])
		for secret in ("portal-password", "918273", "564738", "whsec-1", "secret-signature", API_KEY):
			self.assertNotIn(secret, text)
		self.assertIn(TAN, text)

	def test_an_error_code_stays_readable_in_the_log(self):
		self.use_api(_refused(409, "verify_in_progress", "Still running."))
		self.assertRaises(TDSAPIError, TDSClient().request, "POST", "efile/jobs/1/verify", {"code": "1234"})
		self.assertIn("verify_in_progress", self._log().error)

	def test_upload_sends_no_key_and_logs_what_storage_said(self):
		api = self.use_api()
		with patch.object(api, "put", return_value=_response(200, headers={"ETag": '"e"'})) as put:
			TDSClient().upload(SIGNED_URL.format("k" * 400), b"{}")
		self.assertEqual(put.call_args.kwargs.keys(), {"data", "timeout"})

		log = self._log()
		self.assertEqual(json.loads(log.output)["etag"], '"e"')
		self.assertNotIn("secret-signature", log.url + log.request_description + log.data)

	def test_a_refused_upload_is_an_error_with_the_reason(self):
		api = self.use_api()
		answer = _response(403, b"<Error><Code>SignatureDoesNotMatch</Code></Error>")
		with patch.object(api, "put", return_value=answer):
			with self.assertRaisesRegex(TDSAPIError, "SignatureDoesNotMatch"):
				TDSClient().upload(SIGNED_URL.format("upload"), b"{}")
		self.assertEqual(self._log().status, "Failed")

	def test_a_failed_download_does_not_show_the_signature(self):
		self.use_api()
		with self.assertRaises(TDSAPIError) as raised:
			TDSClient().fetch_file(SIGNED_URL.format("gone.txt"))
		self.assertIn("404", str(raised.exception))
		self.assertNotIn("secret-signature", str(raised.exception))


class TestSecretMasking(IntegrationTestCase):
	def test_nested_masking(self):
		# Secrets nested in sub-dicts and lists must also be masked.
		masked = mask_sensitive({"data": {"password": "p", "items": [{"otp": "1"}]}, "ok": True})
		self.assertEqual(masked["data"]["password"], api_client.MASK)
		self.assertEqual(masked["data"]["items"][0]["otp"], api_client.MASK)
		self.assertEqual(masked["ok"], True)

	def test_set_is_immutable(self):
		self.assertIsInstance(api_client.SENSITIVE_KEYS, frozenset)
		with self.assertRaises(AttributeError):
			api_client.SENSITIVE_KEYS.add("foo")


class TestSettings(IntegrationTestCase):
	def _enable(self):
		doc = frappe.get_doc("Payroll Settings")
		doc._doc_before_save = frappe._dict(enable_tds_filing=0)
		doc.enable_tds_filing = 1
		tds_settings.validate_tds_filing_settings(doc)

	def test_filing_can_only_be_enabled_with_a_key(self):
		with patch.dict(frappe.conf, {"ic_api_secret": None}):
			with self.assertRaisesRegex(frappe.ValidationError, "ic_api_secret"):
				self._enable()
		with patch.dict(frappe.conf, {"ic_api_secret": API_KEY}):
			self._enable()

	def test_other_settings_can_be_saved_when_the_key_is_gone(self):
		doc = frappe.get_doc("Payroll Settings")
		doc._doc_before_save = frappe._dict(enable_tds_filing=1)
		doc.enable_tds_filing = 1
		with patch.dict(frappe.conf, {"ic_api_secret": None}):
			tds_settings.validate_tds_filing_settings(doc)

	def test_client_needs_the_switch_and_the_key(self):
		self.enterContext(patch.dict(frappe.conf, {"ic_api_secret": API_KEY}))
		with self.change_settings("Payroll Settings", {"enable_tds_filing": 0}, commit=False):
			self.assertRaisesRegex(frappe.ValidationError, "not enabled", TDSClient)
		with self.change_settings("Payroll Settings", {"enable_tds_filing": 1}, commit=False):
			self.assertEqual(TDSClient().api_key, API_KEY)
			with patch.dict(frappe.conf, {"ic_api_secret": None}):
				self.assertRaisesRegex(frappe.ValidationError, "ic_api_secret", TDSClient)


class TestRemoveSandboxFields(IntegrationTestCase):
	def test_fields_and_stored_credentials_are_removed(self):
		from frappe.utils.password import get_decrypted_password, set_encrypted_password

		settings = remove_sandbox_tds_fields.DOCTYPE
		frappe.get_doc(
			{
				"doctype": "Custom Field",
				"dt": settings,
				"fieldname": "tds_api_secret",
				"label": "Old Secret",
				"fieldtype": "Password",
			}
		).insert()
		set_encrypted_password(settings, settings, "old-secret", "tds_api_secret")
		frappe.db.set_single_value(settings, "enable_tds_filing", 1)

		remove_sandbox_tds_fields.execute()

		self.assertFalse(frappe.db.exists("Custom Field", f"{settings}-tds_api_secret"))
		self.assertIsNone(get_decrypted_password(settings, settings, "tds_api_secret", raise_exception=False))
		self.assertEqual(frappe.db.get_single_value(settings, "enable_tds_filing"), 1)


class TestCsi(_APITestCase):
	def _request(self, mobile="+91 98765 43210", reason="x" * 25):
		return csi.request_csi(
			TDSClient(), TAN, mobile, "TY 2026-27", getdate("2026-07-01"), getdate("2026-10-07"), reason
		)

	def test_request_body(self):
		api = self.use_api(_ok({"request_id": "R1", "status": "otp_sent", "attempts_left": 5}, 201))
		self.assertEqual(self._request(), "R1")
		self.assertEqual(api.calls[0].path, "csi/requests")
		self.assertEqual(
			api.calls[0].body,
			{
				"tan": TAN,
				"mobile": "9876543210",
				"tax_year": "TY 2026-27",
				"from": "2026-07-01",
				"to": "2026-10-07",
				"consent": "Y",
				"reason": "x" * 25,
			},
		)

	def test_short_reason_and_bad_mobile_are_rejected_before_the_call(self):
		api = self.use_api()
		self.assertRaises(frappe.ValidationError, self._request, reason="too short")
		self.assertRaises(frappe.ValidationError, self._request, mobile="12345")
		self.assertRaises(frappe.ValidationError, self._request, mobile="1234567890")
		self.assertEqual(api.calls, [])

	def test_no_data_found_is_not_a_csi(self):
		with self.assertRaisesRegex(frappe.ValidationError, "No Data found"):
			csi.validate_csi_content(b"No Data found", "MUMW03366G")
		self.assertRaises(frappe.ValidationError, csi.validate_csi_content, b"", "MUMW03366G")
		self.assertRaises(
			frappe.ValidationError, csi.validate_csi_content, b"8^AAAA00000A^OTHER^9.5\nabc", "MUMW03366G"
		)

	def test_real_csi_header_is_accepted(self):
		csi.validate_csi_content(b"8^MUMW03366G^FRAPPE TECHNOLOGIES^9.5^2.191^1.2^1\nae77f2\n", "MUMW03366G")

	def test_csi_range_covers_deposits_after_quarter_end(self):
		challans = [frappe._dict(challan_date=d) for d in ("2026-08-07", "2026-09-07", "2026-10-07")]
		with (
			patch.object(csi, "get_challans_for_period", return_value=challans),
			patch.object(
				data_assembly,
				"get_quarter_date_range",
				return_value=(getdate("2026-07-01"), getdate("2026-09-30")),
			),
		):
			start, end = csi.get_csi_date_range("Co", "2026-2027", "Q2")
		self.assertEqual(start, getdate("2026-07-01"))
		self.assertEqual(end, getdate("2026-10-07"))

	def test_csi_range_falls_back_to_quarter_without_challans(self):
		with (
			patch.object(csi, "get_challans_for_period", return_value=[]),
			patch.object(
				data_assembly,
				"get_quarter_date_range",
				return_value=(getdate("2026-07-01"), getdate("2026-09-30")),
			),
		):
			self.assertEqual(
				csi.get_csi_date_range("Co", "2026-2027", "Q2"),
				(getdate("2026-07-01"), getdate("2026-09-30")),
			)


TRACES_CHALLAN = {
	"cin": "05100160710202605445",
	"bsr_code": "0510016",
	"challan_serial": "05445",
	"deposit_date": "2026-10-07",
	"amount": 1928442.0,
	"status": "unclaimed",
	"minor_head": "200",
	"section": "392",
	"breakup": [{"section": "392", "tax": 1854271.0, "surcharge": 0.0, "cess": 74171.0, "total": 1928442.0}],
	"consumption": None,
}


class TestTracesChallans(_APITestCase):
	def setUp(self):
		super().setUp()
		challans.keep_traces_password(TAN, "traces-password")
		self.addCleanup(challans.forget_traces_password, TAN)

	def _lookup(self):
		return challans.fetch_challan(TDSClient(), TAN, "510016", "5445", "2026-10-07")

	def test_lookup_sends_padded_particulars_and_the_password(self):
		api = self.use_api(_ok({"challan": TRACES_CHALLAN}, 201))
		self.assertEqual(self._lookup(), TRACES_CHALLAN)
		self.assertEqual(api.calls[0].path, "challans/lookup")
		self.assertEqual(
			api.calls[0].body,
			{
				"tan": TAN,
				"password": "traces-password",
				"bsr_code": "0510016",
				"challan_serial": "05445",
				"deposit_date": "2026-10-07",
			},
		)

	def test_challan_not_found_is_none(self):
		self.use_api(_ok({"challan": None}, 201))
		self.assertIsNone(self._lookup())

	def test_search(self):
		api = self.use_api(_ok({"challans": [TRACES_CHALLAN], "total": 1}, 201))
		found = challans.search_challans(TDSClient(), TAN, getdate("2026-07-01"), getdate("2026-10-31"))
		self.assertEqual(found, [TRACES_CHALLAN])
		self.assertEqual(api.calls[0].path, "challans/search")
		self.assertEqual((api.calls[0].body["from"], api.calls[0].body["to"]), ("2026-07-01", "2026-10-31"))

	def test_no_password_asks_for_it_without_a_call(self):
		challans.forget_traces_password(TAN)
		api = self.use_api()
		self.assertRaises(challans.TracesCredentialsRequired, self._lookup)
		self.assertEqual(api.calls, [])

	def test_rejected_password_is_forgotten_and_asked_again(self):
		self.use_api(_refused(422, "password_invalid", "TRACES refused the password."))
		self.assertRaises(challans.TracesCredentialsRequired, self._lookup)
		self.assertIsNone(challans._get_password(TAN))

	def test_other_errors_are_not_swallowed(self):
		self.use_api(
			_refused(422, "login_refused", "The account is locked."),
		)
		with self.assertRaisesRegex(TDSAPIError, "account is locked"):
			self._lookup()
		self.assertIsNone(challans._get_password(TAN), "another try would count as a wrong login")

	def test_password_is_encrypted_in_the_cache_and_kept_per_user(self):
		key = challans._password_key(TAN)
		cached = frappe.cache.get_value(key, user=True, expires=True)
		self.assertNotIn("traces-password", cached)
		self.assertTrue(0 < frappe.cache.ttl(frappe.cache.make_key(key, user=True)) <= challans.PASSWORD_TTL)
		with self.set_user("Guest"):
			self.assertIsNone(challans._get_password(TAN))

	def test_traces_values(self):
		found = challans.traces_values(TRACES_CHALLAN)
		self.assertEqual(found["traces_status"], "UNCLAIMED")
		self.assertEqual(found["traces_cin"], "05100160710202605445")
		self.assertEqual(found["traces_amount"], 1928442)
		self.assertEqual(found["traces_claimed_amount"], 0)
		self.assertEqual(found["traces_available_amount"], 1928442)
		self.assertEqual(challans.traces_values(None)["traces_status"], challans.NOT_FOUND)

		consumption = {"claimed_amount": 1928000.0, "available_amount": 442.0}
		claimed = challans.traces_values({**TRACES_CHALLAN, "status": "claimed", "consumption": consumption})
		self.assertEqual(claimed["traces_claimed_amount"], 1928000)
		self.assertEqual(claimed["traces_available_amount"], 442)

	def test_challan_is_matched_whatever_its_padding(self):
		self.assertEqual(
			challans.traces_key(TRACES_CHALLAN), challans.challan_key("510016", "5445", "2026-10-07")
		)

	def test_new_challan_values_sum_the_breakup(self):
		values = challans.new_challan_values(TRACES_CHALLAN)
		self.assertEqual(values["challan_date"], getdate("2026-10-07"))
		self.assertEqual(values["tds_amount"], 1854271)
		self.assertEqual(values["education_cess"], 74171)
		self.assertEqual(values["deposit_amount"], 1928442)
		self.assertEqual(values["minor_head"], "TDS Payable by Taxpayer (200)")

	def test_summary_marks_salary_and_non_salary_tds(self):
		def tds_type(section, *sections):
			breakup = [{"section": s, "tax": 100} for s in sections]
			return challans.summarize({**TRACES_CHALLAN, "section": section, "breakup": breakup})["tds_type"]

		self.assertEqual(challans.summarize(TRACES_CHALLAN)["tds_type"], "Salary")
		self.assertEqual(challans.summarize(TRACES_CHALLAN)["section"], "392")
		self.assertEqual(tds_type("92B"), "Salary")
		self.assertEqual(tds_type("192", "192"), "Salary")
		self.assertEqual(tds_type("94C", "393"), "Non-salary")
		self.assertEqual(tds_type("4JB", "194J"), "Non-salary")
		self.assertEqual(tds_type("92B", "392", "393"), "Hybrid")
		self.assertEqual(tds_type("94C", "392"), "Hybrid")
		self.assertIsNone(tds_type(None))

	def test_search_range_reaches_the_month_after_quarter_end(self):
		with (
			patch.object(
				challans, "get_csi_date_range", return_value=(getdate("2026-07-01"), getdate("2026-09-30"))
			),
			patch.object(
				data_assembly,
				"get_quarter_date_range",
				return_value=(getdate("2026-07-01"), getdate("2026-09-30")),
			),
		):
			self.assertEqual(
				challans.get_search_range("Co", "2026-2027", "Q2"),
				(getdate("2026-07-01"), getdate("2026-10-31")),
			)


class TestTracesPasswordAccess(IntegrationTestCase):
	def test_password_change_checks_access_to_the_named_company(self):
		with (
			patch.object(frappe, "has_permission", side_effect=frappe.PermissionError) as has_permission,
			patch.object(challans, "keep_traces_password") as save,
		):
			self.assertRaises(frappe.PermissionError, challans.set_traces_password, "Other Co", "secret")

		self.assertEqual(has_permission.call_args.kwargs["doc"].company, "Other Co")
		save.assert_not_called()


class TestTDSChallanValidation(IntegrationTestCase):
	def _challan(self, **kw):
		doc = frappe.new_doc("TDS Challan")
		doc.update(
			{
				"tan": "ABCD12345E",
				"bsr_code": "1234567",
				"challan_serial_no": "00001",
				"deposit_amount": 1000,
				"tds_amount": 1000,
			}
		)
		doc.update(kw)
		return doc

	def test_bad_bsr_code(self):
		doc = self._challan(bsr_code="123")
		self.assertRaises(frappe.ValidationError, doc.validate_bsr_code)

	def test_good_bsr_code(self):
		doc = self._challan()
		doc.validate_bsr_code()  # should not raise

	def test_breakup_mismatch(self):
		doc = self._challan(tds_amount=500, deposit_amount=1000)
		self.assertRaises(frappe.ValidationError, doc.validate_breakup)

	def test_breakup_matches(self):
		doc = self._challan(tds_amount=900, education_cess=100, deposit_amount=1000)
		doc.validate_breakup()  # should not raise


class TestQuarterDateRange(IntegrationTestCase):
	def test_quarter_ranges(self):
		# Indian financial year starting 1 April 2024.
		cases = {
			"Q1": ("2024-04-01", "2024-06-30"),
			"Q2": ("2024-07-01", "2024-09-30"),
			"Q3": ("2024-10-01", "2024-12-31"),
			"Q4": ("2025-01-01", "2025-03-31"),
		}
		for quarter, (start, end) in cases.items():
			s, e = quarter_range_from_start("2024-04-01", quarter)
			self.assertEqual(s, getdate(start), f"{quarter} start")
			self.assertEqual(e, getdate(end), f"{quarter} end")


def _supported_return(**values):
	return frappe._dict(
		check_permission=lambda perm: None,
		financial_year="2026-2027",
		quarter="Q2",
		return_type="Original",
		**values,
	)


class TestSkipValidation(IntegrationTestCase):
	def test_skipped_status_unblocks_txt_generation(self):
		self.assertIn(filing.SKIPPED_STATUS, filing.TXT_READY_STATUSES)
		self.assertIn("Validated", filing.TXT_READY_STATUSES)

	def test_skipped_status_is_not_an_in_progress_state(self):
		# Otherwise every later step would report "still in progress".
		self.assertNotIn(filing.SKIPPED_STATUS, filing.IN_PROGRESS_STATUSES)

	def test_local_closures_end_a_filing_log_row(self):
		# An abandoned validate job must stop the poller picking it up again.
		for status in ("skipped", "abandoned"):
			self.assertIn(status, filing.TERMINAL_ACTION_STATUSES)

	def test_reason_is_required(self):
		for blank in ("", "   ", None):
			with patch.object(filing.frappe, "get_doc") as get_doc:
				get_doc.return_value = _supported_return(docstatus=0)
				self.assertRaises(frappe.ValidationError, filing.skip_validation, "TDS-RET-X", blank)

	def test_submitted_return_cannot_be_skipped(self):
		with patch.object(filing.frappe, "get_doc") as get_doc:
			get_doc.return_value = _supported_return(docstatus=1)
			self.assertRaises(frappe.ValidationError, filing.skip_validation, "TDS-RET-X", "because")

	def test_cannot_skip_while_another_step_runs(self):
		doc = _supported_return(docstatus=0, filing_status="Generating TXT")
		with patch.object(filing.frappe, "get_doc", return_value=doc):
			with self.assertRaises(frappe.ValidationError) as ctx:
				filing.skip_validation("TDS-RET-X", "because")
		self.assertIn("Generating TXT", str(ctx.exception))


SCHEMA = json.loads((Path(__file__).parent / "test_data" / "statement_138.schema.json").read_text())
JSON_TYPES = {"object": dict, "array": list, "string": str, "number": (int, float), "boolean": bool}


def _schema_errors(value, schema, where="$"):
	"""Checks a value against the parts of JSON Schema that the API's published schema uses."""
	if ref := schema.get("$ref"):
		schema = SCHEMA["$defs"][ref.rsplit("/", 1)[-1]]
	types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
	if not any(
		isinstance(value, JSON_TYPES[t]) and (t == "boolean" or not isinstance(value, bool)) for t in types
	):
		return [f"{where}: {value!r} is not {types}"]

	errors = []
	if isinstance(value, dict):
		errors += [f"{where}: {key} is missing" for key in schema.get("required", []) if key not in value]
		for key, item in value.items():
			if key in schema["properties"]:
				errors += _schema_errors(item, schema["properties"][key], f"{where}.{key}")
			else:
				errors.append(f"{where}: {key} is not a field")
	elif isinstance(value, list):
		for i, item in enumerate(value):
			errors += _schema_errors(item, schema["items"], f"{where}[{i}]")
	elif isinstance(value, str):
		if "pattern" in schema and not re.search(schema["pattern"], value):
			errors.append(f"{where}: {value!r} does not match the pattern")
		if schema.get("format") == "date" and str(getdate(value)) != value:
			errors.append(f"{where}: {value!r} is not a date")
	return errors


def _challan_row(**values):
	return frappe._dict(
		{
			"name": "TDS-CH-0001",
			"challan_serial_no": "12345",
			"bsr_code": "1234567",
			"challan_date": getdate("2026-08-07"),
			"minor_head": "TDS Payable by Taxpayer (200)",
			"tds_amount": 5000,
			"surcharge_amount": 0,
			"education_cess": 0,
			"interest": 0,
			"fee": 0,
			"others": 0,
			"deposit_amount": 5000,
			**values,
		}
	)


def _return(deductee=None, **values):
	row = frappe._dict(
		{
			"idx": 1,
			"employee": "EMP-0001",
			"employee_name": "Priya Patel",
			"pan": "XXXPX5678A",
			"date_of_payment": "2026-07-31",
			"date_of_deduction": "2026-07-31",
			"amount_paid": 100000,
			"tax_deducted": 5000,
			"challan": "TDS-CH-0001",
			"is_pan_operative": 1,
			"surcharge": 0,
			"health_and_education_cess": 0,
			"tax_deposited": 5000,
			**(deductee or {}),
		}
	)
	return frappe._dict(
		{
			"company": "ACME",
			"financial_year": "2026-2027",
			"quarter": "Q2",
			"form_type": "24Q",
			"tan": TAN,
			"pan": "AAACA1234Z",
			"previous_receipt_number": "123456789012345",
			"deductor_name": "ACME PRIVATE LIMITED",
			"deductor_gstin": "24AAACA1234Z1ZP",
			"deductor_type_code": "K - Company",
			"deductor_email": "tds@acme.test",
			"deductor_contact_number": "+91 98765 43210",
			"deductor_flat_door_block_number": "A-901",
			"deductor_post_office": "NAVRANGPURA",
			"deductor_road_street": "RELIEF ROAD",
			"deductor_area_locality": "CBD",
			"deductor_district": "AHMEDABAD",
			"deductor_state": "Gujarat",
			"deductor_postal_code": "380001",
			"responsible_person_name": "Tony Stark",
			"responsible_person_pan": "DKLPT3483J",
			"responsible_person_designation": "MANAGER",
			"deductees": [row],
			**values,
		}
	)


class TestStatement(IntegrationTestCase):
	def _build(self, doc=None, challans=None, for_check=False, earlier=0.0):
		with (
			patch.object(statement, "get_challan_rows", return_value=challans or [_challan_row()]),
			patch.object(statement, "previously_utilised", return_value=earlier),
			patch.object(
				data_assembly,
				"get_quarter_date_range",
				return_value=(getdate("2026-07-01"), getdate("2026-09-30")),
			),
		):
			return statement.build_statement(doc or _return(), for_check)

	def _entry(self, **values):
		return self._build(_return(values))["challans"][0]["entries"][0]

	def test_both_bodies_match_the_published_schema(self):
		self.assertEqual(_schema_errors(self._build(), SCHEMA["$defs"]["statement_138"]), [])
		check = self._build(for_check=True, earlier=100)
		self.assertEqual(_schema_errors(check, SCHEMA["$defs"]["defaults_138"]), [])

		nil = _challan_row(deposit_amount=0, tds_amount=0, bsr_code=None, challan_serial_no=None)
		doc = _return({"tax_deducted": 0, "tax_deposited": 0})
		self.assertEqual(_schema_errors(self._build(doc, [nil]), SCHEMA["$defs"]["statement_138"]), [])

	def test_the_schema_check_finds_mistakes(self):
		for change in (
			{"unknown": "x"},
			{"challans": None},
			{"previous_statement_filed": "Y"},
			{"previous_receipt_number": "1^2"},
		):
			self.assertTrue(_schema_errors({**self._build(), **change}, SCHEMA["$defs"]["statement_138"]))

	def test_deductor(self):
		body = self._build()
		self.assertEqual(
			body["deductor"],
			{
				"name": "ACME PRIVATE LIMITED",
				"pan": "AAACA1234Z",
				"address": {
					"flat": "A-901",
					"post_office": "NAVRANGPURA",
					"road": "RELIEF ROAD",
					"area": "CBD",
					"district": "AHMEDABAD",
					"state": "11",
					"pincode": "380001",
					"country": "INDIA",
				},
				"email": "tds@acme.test",
				"phone_country_code": "91",
				"phone_number": "9876543210",
				"deductor_type": "K",
				"gstin": "24AAACA1234Z1ZP",
			},
		)

	def test_responsible_person_falls_back_to_the_deductors_address(self):
		person = self._build(_return(rp_district="SURAT"))["responsible_person"]
		self.assertEqual(person["address"]["district"], "SURAT")
		self.assertEqual(person["address"]["state"], "11")
		self.assertEqual(person["email"], "tds@acme.test")

	def test_challan_keeps_tax_apart_from_interest_and_fee(self):
		challan = _challan_row(
			tds_amount=4800, education_cess=200, interest=300, fee=200, deposit_amount=5500
		)
		body = self._build(challans=[challan])["challans"][0]
		self.assertEqual((body["tax"], body["interest"], body["fee"]), (5000, 300, 200))
		self.assertEqual(body["bsr_code"], "1234567")
		self.assertEqual(body["challan_serial_number"], "12345")
		self.assertEqual(body["challan_date"], "2026-08-07")
		self.assertEqual((body["payment_mode"], body["minor_head"]), ("C", "200"))

	def test_deductions_go_under_their_challan(self):
		doc = _return()
		doc.deductees.append(frappe._dict(doc.deductees[0], employee_name="Asha", challan="TDS-CH-0002"))
		challans = [_challan_row(), _challan_row(name="TDS-CH-0002")]
		names = [[e["name"] for e in c["entries"]] for c in self._build(doc, challans)["challans"]]
		self.assertEqual(names, [["Priya Patel"], ["Asha"]])

	def test_entry_amounts_include_surcharge_and_cess(self):
		entry = self._entry(tax_deducted=4000, surcharge=600, health_and_education_cess=400, tax_deposited=0)
		self.assertEqual((entry["tax_deducted"], entry["tax_deposited"]), (5000, 5000))
		self.assertTrue(entry["deduction_deposited"])
		self.assertFalse(self._entry(tax_deposited=3000)["deduction_deposited"])

	def test_deposit_date_is_the_challans_not_the_deductions(self):
		entry = self._entry()
		self.assertEqual(entry["date_of_deduction"], "2026-07-31")
		self.assertEqual(entry["date_of_deposit"], "2026-08-07")

	def test_nil_challan(self):
		nil = _challan_row(deposit_amount=0, tds_amount=0)
		challan = self._build(_return({"tax_deducted": 0, "tax_deposited": 0}), [nil])["challans"][0]
		self.assertTrue(challan["nil_challan"])
		self.assertEqual(challan["challan_date"], "2026-09-30")
		self.assertFalse(challan.keys() & {"bsr_code", "challan_serial_number", "payment_mode"})
		self.assertFalse(challan["entries"][0].keys() & {"date_of_deduction", "date_of_deposit"})

	def test_facts_only_the_check_takes(self):
		challan = self._build(for_check=True, earlier=1200)["challans"][0]
		self.assertEqual(challan["credit_used_elsewhere"], 1200)
		self.assertIs(challan["entries"][0]["pan_operative"], True)

		unticked = self._build(_return({"is_pan_operative": 0}), for_check=True)["challans"][0]
		self.assertNotIn("pan_operative", unticked["entries"][0], "unticked may just mean not filled in")
		self.assertNotIn("credit_used_elsewhere", unticked)

	def test_state_codes(self):
		for name, code in (
			("Jammu & Kashmir", "14"),
			("jammu and kashmir", "14"),
			("Puducherry", "25"),
			("Dadra and Nagar Haveli and Daman and Diu", "07"),
			("27", "27"),
		):
			self.assertEqual(statement._state_code(name, "State"), code, name)
		for name in ("Bombay", "GJ", "99"):
			self.assertRaisesRegex(frappe.ValidationError, name, statement._state_code, name, "State")

	def test_section_code_follows_the_deductor_type(self):
		for deductor_type, code in (
			("K - Company", "1002"),
			("A - Central Government", "1003"),
			("S - State Government", "1001"),
		):
			doc = _return(deductor_type_code=deductor_type)
			self.assertEqual(self._build(doc)["challans"][0]["entries"][0]["section_code"], code)

	def test_section_code_is_not_guessed_for_other_government_bodies(self):
		doc = _return(deductor_type_code="H - Autonomous Body (State Govt.)")
		self.assertRaisesRegex(frappe.ValidationError, "Deductor Type H", self._build, doc)

	def test_every_deductor_type_is_decided(self):
		options = frappe.get_meta("TDS Return").get_field("deductor_type_code").options.split("\n")
		types = {statement._code(option) for option in options if option}
		self.assertEqual(types - statement.SECTION_CODES.keys(), set("DEGHLN"))

	def test_reason_must_be_a_code(self):
		self.assertEqual(self._entry(reason_for_lower_deduction="a")["reason_code"], "A")
		self.assertNotIn("reason_code", self._entry(reason_for_lower_deduction=""))
		with self.assertRaisesRegex(frappe.ValidationError, "Row 1.*low income"):
			self._entry(reason_for_lower_deduction="low income")

	def test_previous_statement(self):
		body = self._build()
		self.assertIs(body["previous_statement_filed"], True)
		self.assertEqual(body["previous_receipt_number"], "123456789012345")

		first = self._build(_return(quarter="Q1", previous_receipt_number=None))
		self.assertIs(first["previous_statement_filed"], False)
		none_filed = self._build(_return(no_previous_statement=1))
		self.assertIs(none_filed["previous_statement_filed"], False)
		self.assertNotIn("previous_receipt_number", none_filed)

		for number in (None, "12345"):
			doc = _return(previous_receipt_number=number)
			self.assertRaisesRegex(frappe.ValidationError, "Previous Receipt Number", self._build, doc)

	def test_complete_details_report_nothing_missing(self):
		self.assertEqual(statement.missing_details(_return()), [])

	def test_missing_details_are_named_as_on_the_form(self):
		missing = statement.missing_details(_return(pan=None, responsible_person_designation=" "))
		self.assertEqual(missing, ["Deductor: PAN", "Responsible Person: Designation"])

	def test_government_deductors_need_more_details(self):
		self.assertEqual(
			statement.missing_details(_return(deductor_type_code="S - State Government")),
			["Deductor: Government State Code"],
		)
		self.assertEqual(
			statement.missing_details(_return(deductor_type_code="A - Central Government")),
			["Deductor: Ministry Code"],
		)


class TestChallanMismatches(IntegrationTestCase):
	def _mismatches(self, deductee=None, challans=None, earlier=0.0):
		with (
			patch.object(statement, "get_challan_rows", return_value=challans or [_challan_row()]),
			patch.object(statement, "previously_utilised", return_value=earlier),
		):
			return statement.challan_payment_mismatches(_return(deductee))

	def test_fully_drawn_challan_reports_no_mismatch(self):
		self.assertEqual(self._mismatches(), [])

	def test_partly_used_challan_is_allowed(self):
		# A challan may hold more than the return draws — the balance carries over.
		self.assertEqual(self._mismatches({"tax_deducted": 4000}), [])

	def test_unlinked_deduction_row_is_reported(self):
		problems = self._mismatches({"challan": None})
		self.assertEqual(len(problems), 1, "the untouched challan is not a problem")
		self.assertIn("not linked to any challan", problems[0])

	def test_challan_of_another_quarter_is_reported(self):
		problems = self._mismatches({"challan": "TDS-CH-0009"})
		self.assertIn("TDS-CH-0009, which is not in this quarter", problems[0])

	def test_over_drawing_a_challan_is_reported(self):
		problems = self._mismatches({"tax_deducted": 6000})
		self.assertEqual(len(problems), 1)
		self.assertIn("12345", problems[0])
		self.assertIn("5000", problems[0])
		self.assertIn("6000", problems[0])

	def test_earlier_returns_count_towards_the_challan(self):
		# 3000 already utilised leaves 2000; drawing 4000 more over-draws by 2000.
		problems = self._mismatches({"tax_deducted": 4000}, earlier=3000.0)
		self.assertEqual(len(problems), 1)
		self.assertIn("3000", problems[0])
		self.assertIn("2000", problems[0])
		self.assertEqual(self._mismatches({"tax_deducted": 2000}, earlier=3000.0), [])

	def test_interest_and_fee_do_not_count_as_tax(self):
		# deposit_amount carries interest/fee; deduction rows never do, so folding the
		# gross deposit into the tax column would make the challan look over-drawn.
		challan = _challan_row(interest=300, fee=200, deposit_amount=5500)
		self.assertEqual(self._mismatches(challans=[challan]), [])
		self.assertEqual(len(self._mismatches({"tax_deducted": 5500}, challans=[challan])), 1)


TOKEN_NUMBER = "770000000000001"
RECEIPT_NUMBER = "QWERTYUI"


def _receipt_pdf() -> bytes:
	"""A one-page receipt with the token and receipt numbers on one row, as Protean prints them."""
	text = f"{TOKEN_NUMBER} MOCK DEDUCTOR {RECEIPT_NUMBER}"
	stream = f"BT /F1 10 Tf 40 800 Td ({text}) Tj ET".encode()
	objects = [
		b"<< /Type /Catalog /Pages 2 0 R >>",
		b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
		b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
		+ b"/Resources << /Font << /F1 5 0 R >> >> >>",
		b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
		b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
	]
	pdf = b"%PDF-1.4\n"
	offsets = []
	for number, body in enumerate(objects, 1):
		offsets.append(len(pdf))
		pdf += b"%d 0 obj\n%s\nendobj\n" % (number, body)
	xref = len(pdf)
	pdf += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
	pdf += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
	pdf += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
	return pdf


def _zip(**files):
	buffer = io.BytesIO()
	with zipfile.ZipFile(buffer, "w") as zf:
		for name, content in files.items():
			zf.writestr(name.replace("__", "."), content)
	return buffer.getvalue()


class _ReturnTestCase(_APITestCase):
	"""A real TDS Return for Q2 of TY 2026-27, with one challan and one deduction."""

	def setUp(self):
		super().setUp()
		frappe.db.savepoint("tds_test")
		self.addCleanup(lambda: frappe.db.rollback(save_point="tds_test"))
		self.enterContext(patch.object(frappe.db, "commit"))

		self.company = "_Test Company"
		frappe.db.set_value("Company", self.company, {"tan": TAN, "tax_id": "AAACA1234Z"})
		self.year = "2026-2027"
		if not frappe.db.exists("Fiscal Year", self.year):
			frappe.get_doc(
				doctype="Fiscal Year",
				name=self.year,
				year=self.year,
				year_start_date="2026-04-01",
				year_end_date="2027-03-31",
			).db_insert()
		self.challan = frappe.get_doc(
			doctype="TDS Challan",
			company=self.company,
			financial_year=self.year,
			quarter="Q2",
			challan_date="2026-08-07",
			bsr_code="0510016",
			challan_serial_no="05445",
			deposit_amount=5000,
			tds_amount=5000,
		).insert()
		self.challan.submit()
		self.employee = make_employee("tds-return@example.com", company=self.company)
		self.doc = self._new_return()
		self.log = {"reference_doctype": "TDS Return", "reference_name": self.doc.name}

	def _new_return(self, **values):
		fields = _return({"challan": self.challan.name, "employee": self.employee})
		return frappe.get_doc(
			{
				"doctype": "TDS Return",
				**fields,
				"company": self.company,
				"financial_year": self.year,
				**values,
			}
		).insert()

	def _run(self, step):
		filing._check_precondition(self.doc.reload(), step)
		filing.run_step(self.doc.name, step)
		self.doc.reload()

	def _poll(self):
		filing.poll_return(self.doc.name)
		self.doc.reload()

	def _open(self, step, status="created", minutes_ago=0):
		"""The return with a job already running."""
		filing.start_job(self.doc, step, {"job_id": "a" * 32, "status": status})
		self.doc.filing_actions[-1].db_set(
			"creation_time", add_to_date(now_datetime(), minutes=-minutes_ago), update_modified=False
		)
		self.doc.reload()

	def _attachment(self, fieldname):
		return filing._read_attachment(self.doc.get(fieldname))


class TestFilingSteps(_ReturnTestCase):
	def test_validate(self):
		api = self.use_api(_created("json"), files={})
		with patch.object(filing, "today", return_value="2026-10-15"):
			self._run("validate")
		self.assertEqual(self.doc.filing_status, "Validating")
		call = api.calls[0]
		self.assertEqual((call.method, call.path), ("POST", "defaults-check/jobs"))
		self.assertEqual(
			{k: v for k, v in call.body.items() if k != "idempotency_key"},
			{"tan": TAN, "form": "138", "quarter": "Q2", "tax_year": "TY 2026-27"},
		)
		body = json.loads(api.uploads["upload-json"])
		self.assertEqual(_schema_errors(body, SCHEMA["$defs"]["defaults_138"]), [])
		self.assertEqual(self._attachment("sheet_json_file"), api.uploads["upload-json"])

		report = {
			"summary": {"total": 80.0},
			"lines": [
				{"kind": "late_payment", "amount": 75.0, "path": "$.challans[0].entries[0]"},
				{"kind": "insufficient_balance", "amount": 5.0, "path": "$.challans[0]"},
				{"kind": "late_filing_fee", "amount": 0.5, "path": None},
			],
			"not_assessed": [],
		}
		api = self.use_api(
			_job("succeeded", output_url=SIGNED_URL.format("defaults_check.json")),
			files={"defaults_check.json": json.dumps(report).encode()},
		)
		self._poll()
		self.assertEqual((api.calls[0].method, api.calls[0].path), ("GET", f"defaults-check/jobs/{'a' * 32}"))
		self.assertEqual(self.doc.filing_status, "Validated")
		self.assertEqual(
			[issue["message"] for issue in json.loads(self.doc.validation_issues)],
			[
				"Potential notices add up to 80.0 after rounding.",
				f"{self.doc.deductees[0].employee_name}, 2026-07-31: Interest: tax was deposited late: 75.0 (challan 05445)",
				"The challan has too little balance: 5.0 (challan 05445)",
				"Late filing fee: 0.5",
			],
		)

	def test_validate_during_the_quarter_computes_to_its_end(self):
		api = self.use_api(_created("json"))
		with patch.object(filing, "today", return_value="2026-08-15"):
			self._run("validate")
		self.assertEqual(api.calls[0].body["as_of"], "2026-09-30")

	def test_a_clean_check_says_so(self):
		self.assertEqual(filing.notice_messages({"lines": [], "summary": {"total": 0}}, {}), [])

	def test_generate_txt_clears_only_what_was_made_from_the_old_one(self):
		self.doc.db_set(
			{
				"filing_status": "Validated",
				"csi_file": "/private/files/x.csi",
				"fvu_file": "/private/files/x.zip",
				"form_27a": "/private/files/x.pdf",
			}
		)
		api = self.use_api(_created("json"))
		self._run("generate_txt")
		self.assertEqual(api.calls[0].path, "txt/jobs")
		body = json.loads(api.uploads["upload-json"])
		self.assertEqual(_schema_errors(body, SCHEMA["$defs"]["statement_138"]), [])

		self.use_api(_job("succeeded", output_url=SIGNED_URL.format("s.txt")), files={"s.txt": b"1^FH^\r\n"})
		self._poll()
		self.assertEqual(self.doc.filing_status, "TXT Generated")
		self.assertEqual(self._attachment("txt_file"), b"1^FH^\r\n")
		self.assertIsNone(self.doc.fvu_file)
		self.assertIsNone(self.doc.form_27a)
		# The CSI does not depend on the TXT, and getting it again takes an OTP.
		self.assertEqual(self.doc.csi_file, "/private/files/x.csi")

	def test_generate_fvu(self):
		filing._attach(self.doc, "txt_file", "s.txt", b"TXT")
		self.assertRaisesRegex(
			frappe.ValidationError, "CSI", filing._check_precondition, self.doc, "generate_fvu"
		)
		filing._attach(self.doc, "csi_file", "s.csi", b"CSI")

		api = self.use_api(_created("txt", "csi"))
		self._run("generate_fvu")
		self.assertEqual(api.calls[0].path, "fvu/jobs")
		self.assertEqual(api.calls[0].body["filing_type"], "regular")
		self.assertEqual(api.uploads, {"upload-txt": b"TXT", "upload-csi": b"CSI"})

		output = _zip(**{"138RQ2__fvu": "FVU", "Form27A__pdf": _receipt_pdf(), "errors__json": "[]"})
		self.use_api(_job("succeeded", output_url=SIGNED_URL.format("o.zip")), files={"o.zip": output})
		self._poll()
		self.assertEqual(self.doc.filing_status, "FVU Generated")
		self.assertEqual(self._attachment("fvu_file"), output)
		self.assertTrue(self._attachment("form_27a").startswith(b"%PDF"))

	def test_fvu_errors_are_shown_with_the_report_attached(self):
		self._open("generate_fvu", "running")
		errors = [{"code": "T-FV-3057", "field": "PAN of deductee", "message": "Invalid PAN"}]
		self.use_api(
			_job(
				"failed",
				error={"code": "validation_failed", "message": "FVU found 1 error(s)."},
				output_url=SIGNED_URL.format("output.zip"),
			),
			files={"output.zip": _zip(errors__json=json.dumps(errors))},
		)
		self._poll()
		self.assertEqual(self.doc.filing_status, "Failed")
		message = self.doc.filing_actions[-1].message
		self.assertIn("FVU found 1 error(s). T-FV-3057 PAN of deductee Invalid PAN", message)
		self.assertIn(f"{self.doc.name}-generate_fvu-report.zip", message)
		self.assertTrue(
			frappe.db.exists("File", {"attached_to_name": self.doc.name, "file_name": ("like", "%report%")})
		)

	def test_a_refused_step_is_recorded_as_failed(self):
		self.use_api(_refused(400, "validation", "tan is not a TAN."))
		with self.assertRaises(TDSAPIError), patch.object(frappe, "log_error"):
			filing.run_step(self.doc.name, "validate")
		self.doc.reload()
		self.assertEqual(self.doc.filing_status, "Failed")
		self.assertEqual(self.doc.filing_actions[-1].message, "tan is not a TAN.")

	def test_a_job_that_takes_no_files_is_not_used(self):
		self.use_api(_job("succeeded"))
		with self.assertRaises(frappe.ValidationError), patch.object(frappe, "log_error"):
			filing.run_step(self.doc.name, "validate")
		self.assertIn("Run Validate again", self.doc.reload().filing_actions[-1].message)

	def test_idempotency_key_is_new_for_each_attempt_and_site(self):
		key = filing.idempotency_key(self.doc, "validate")
		self.assertRegex(key, r"^[0-9a-f]{32}$")
		self.assertEqual(filing.idempotency_key(self.doc, "validate"), key)
		self.assertNotEqual(filing.idempotency_key(self.doc, "generate_txt"), key)
		with patch.object(filing, "get_encryption_key", return_value="another-site"):
			self.assertNotEqual(filing.idempotency_key(self.doc, "validate"), key)
		self.doc.add_action("Validate", "failed", save=False)
		self.assertNotEqual(filing.idempotency_key(self.doc, "validate"), key)


class TestPolling(_ReturnTestCase):
	def test_submitted_return_or_one_without_a_job_is_not_polled(self):
		api = self.use_api()
		self._poll()
		self._open("generate_txt")
		self.doc.db_set("docstatus", 1)
		self._poll()
		self.assertEqual(api.calls, [])

	def test_a_running_job_shows_its_status_and_note(self):
		self._open("generate_fvu")
		self.use_api(_job("waiting", error={"code": "csi_newer", "message": "Waiting for a newer FVU."}))
		self._poll()
		row = self.doc.filing_actions[-1]
		self.assertEqual((row.status, row.message), ("waiting", "Waiting for a newer FVU."))
		self.assertEqual(self.doc.filing_status, "Generating FVU")

	def test_deadlines(self):
		for status, minutes, given_up in (
			("created", 15, False),
			("created", 25, True),
			("running", 170, False),
			("running", 190, True),
			("waiting", 23 * 60, False),
			("waiting", 26 * 60, True),
		):
			self.doc.set("filing_actions", [])
			self._open("generate_fvu", status, minutes_ago=minutes)
			self.use_api(_job(status))
			self._poll()
			expected = "Failed" if given_up else "Generating FVU"
			self.assertEqual(self.doc.filing_status, expected, (status, minutes))
			self.assertEqual(self.doc.get_open_job() is None, given_up, (status, minutes))

	def test_an_outage_leaves_the_job_open(self):
		self._open("generate_txt", "running")
		self.use_api(*[_response(503)] * 3)
		self._poll()
		self.assertEqual(self.doc.filing_status, "Generating TXT")
		self.assertTrue(self.doc.get_open_job())

	def test_a_job_the_api_does_not_know_is_closed(self):
		self._open("generate_txt", "running")
		self.use_api(_refused(404, "not_found", "No such job."))
		self._poll()
		self.assertEqual(self.doc.filing_status, "Failed")
		self.assertIn("Run Generate TXT again", self.doc.filing_actions[-1].message)
		self.assertIsNone(self.doc.get_open_job())

	def test_an_expired_result_url_is_tried_again(self):
		self._open("generate_txt", "running")
		with patch.object(_FakeAPI, "get", return_value=_response(503)):
			self.use_api(_job("succeeded", output_url=SIGNED_URL.format("s.txt")))
			self._poll()
		self.assertTrue(self.doc.get_open_job())

	def test_a_result_that_cannot_be_saved_closes_the_job(self):
		self._open("generate_txt", "running")
		self.use_api(_job("succeeded", output_url=SIGNED_URL.format("gone.txt")))
		with patch.object(frappe, "log_error"):
			self._poll()
		self.assertEqual(self.doc.filing_status, "Failed")
		self.assertEqual(self.doc.filing_actions[-2].status, "failed")
		self.assertIn("404", self.doc.filing_actions[-1].message)
		self.assertNotIn("secret-signature", self.doc.filing_actions[-1].message)

	def test_a_job_closed_meanwhile_is_left_alone(self):
		self._open("generate_txt", "running")
		filing.apply_job(self.doc.name, None, {"job_id": "b" * 32, "status": "failed"})
		self.doc.reload()
		self.assertEqual(self.doc.filing_status, "Generating TXT")


class TestUnsupportedReturns(IntegrationTestCase):
	def _refusal(self, **values):
		doc = _supported_return()
		doc.update(values)
		return filing.unsupported_reason(doc)

	def test_what_is_not_supported_yet(self):
		self.assertIsNone(self._refusal())
		self.assertIn("Q4", self._refusal(quarter="Q4"))
		self.assertIn("Revised", self._refusal(return_type="Revised"))
		self.assertIn("1 April 2026", self._refusal(financial_year="2025-2026"))

	def test_every_step_refuses_before_a_call(self):
		doc = _supported_return(docstatus=0, name="TDS-RET-X")
		doc.quarter = "Q4"
		with patch.object(frappe, "get_doc", return_value=doc), patch.object(filing, "TDSClient") as client:
			for step in ("validate", "generate_txt", "generate_fvu"):
				self.assertRaisesRegex(frappe.ValidationError, "Q4", filing.enqueue_step, doc.name, step)
			self.assertRaisesRegex(frappe.ValidationError, "Q4", filing.skip_validation, doc.name, "why")
			self.assertRaisesRegex(frappe.ValidationError, "Q4", efile.start, doc.name, "password")
		client.assert_not_called()


class TestEFile(_ReturnTestCase):
	METHODS = ("aadhaar_otp", "bank_evc")

	def setUp(self):
		super().setUp()
		self.doc.add_action("Generate FVU", "succeeded", job_id="f" * 32, save=False)
		self.doc.filing_status = "FVU Generated"
		self.doc.save()
		filing._attach(self.doc, "fvu_file", "o.zip", _zip(**{"138RQ2__fvu": "FVU"}))

	def _start(self, **args):
		result = efile.start(self.doc.name, "portal-password", **args)
		self.doc.reload()
		return result

	def _ready(self):
		self._open("e_file", "ready")

	def _awaiting_code(self, **data):
		self._ready()
		self.use_api(_job("awaiting_code", method="aadhaar_otp", code_sent=True, attempts_left=5, **data))
		return efile.send_code(self.doc.name, "aadhaar_otp")

	def test_whole_flow(self):
		api = self.use_api(_job("preparing"))
		self.assertEqual(self._start(), {"status": "preparing"})
		self.assertEqual(self.doc.filing_status, "Filing")
		body = {k: v for k, v in api.calls[0].body.items() if k != "idempotency_key"}
		self.assertEqual(api.calls[0].path, "efile/jobs")
		self.assertEqual(
			body,
			{
				"tan": TAN,
				"form": "138",
				"quarter": "Q2",
				"tax_year": "TY 2026-27",
				"password": "portal-password",
				"end_other_session": False,
				"fvu_job_id": "f" * 32,
			},
		)
		self.assertEqual(api.uploads, {})

		self.use_api(_job("ready", available_methods=self.METHODS, session_expires_at="2026-10-31T10:30:00Z"))
		job = efile.get_status(self.doc.name)
		self.assertEqual((job["status"], job["available_methods"]), ("ready", list(self.METHODS)))

		api = self.use_api(
			_job("awaiting_code", method="bank_evc", masked_mobile="******3210", attempts_left=5)
		)
		job = efile.send_code(self.doc.name, "bank_evc")
		self.assertEqual((job["status"], job["masked_mobile"]), ("awaiting_code", "******3210"))
		self.assertEqual(api.calls[0].path, f"efile/jobs/{'a' * 32}/verification")
		self.assertEqual(api.calls[0].body, {"method": "bank_evc"})

		api = self.use_api(
			_ok(
				{
					"job_id": "a" * 32,
					"status": "succeeded",
					"acknowledgement_number": TOKEN_NUMBER,
					"filed_at": "2026-10-31T10:00:00Z",
				},
				201,
			)
		)
		with patch.object(filing.telemetry, "on_filing_step_finished") as finished:
			job = efile.verify(self.doc.name, " 918273 ")
		self.assertEqual(job["acknowledgement_number"], TOKEN_NUMBER)
		self.assertEqual(api.calls[0].path, f"efile/jobs/{'a' * 32}/verify")
		self.assertEqual(api.calls[0].body, {"code": "918273"})
		finished.assert_called_once()

		self.doc.reload()
		self.assertEqual(self.doc.filing_status, "Filed")
		self.assertEqual(self.doc.token_number, TOKEN_NUMBER)
		self.assertEqual(self.doc.filing_date, filing.system_datetime("2026-10-31T10:00:00Z"))
		self.assertIsNone(self.doc.acknowledgement_number, "it is only on the receipt")
		self.assertIsNone(self.doc.get_open_job())
		self.doc.submit()

	def test_password_and_code_are_not_stored_or_logged(self):
		self.use_api(_job("preparing"))
		self._start()
		self._awaiting_code()
		self.use_api(
			_job("awaiting_code", attempts_left=4, error={"code": "code_invalid", "message": "Wrong."})
		)
		efile.verify(self.doc.name, "918273")

		requests_log = frappe.get_all("Integration Request", filters=self._reference(), fields=["*"])
		self.assertTrue(requests_log)
		stored = json.dumps([requests_log, self.doc.reload().as_dict()], default=str)
		self.assertNotIn("portal-password", stored)
		self.assertNotIn("918273", stored)

	def _reference(self):
		return {"reference_doctype": "TDS Return", "reference_docname": self.doc.name}

	def test_codes_are_dropped_from_the_request_values(self):
		self._awaiting_code()
		self.use_api(_job("awaiting_code", attempts_left=4))
		with patch.dict(frappe.form_dict, {"return_name": self.doc.name, "code": "918273"}):
			efile.verify(self.doc.name, "918273")
			self.assertNotIn("code", frappe.form_dict)

		with patch.dict(frappe.form_dict, {"method": "submit_csi_otp", "args": '{"otp": "918273"}'}):
			self.assertRaises(frappe.ValidationError, self.doc.submit_csi_otp, "918273")
			self.assertNotIn("args", frappe.form_dict)

	def test_a_repeated_start_that_gets_an_ended_job_can_be_started_afresh(self):
		error = {"code": "password_invalid", "message": "The password is wrong."}
		self.use_api(_job("failed", error=error))
		first = filing.idempotency_key(self.doc, "e_file")
		self.assertEqual(self._start()["error"], error)
		self.assertEqual(self.doc.filing_status, "Failed")
		self.assertEqual(self.doc.filing_actions[-1].status, "Failed")
		self.assertNotEqual(filing.idempotency_key(self.doc, "e_file"), first)

	def test_an_expired_fvu_is_uploaded_from_the_return(self):
		created = _ok({"job_id": "a" * 32, "status": "created", "upload_url": SIGNED_URL.format("fvu")}, 201)
		api = self.use_api(created)
		self._start()
		self.assertEqual(api.uploads, {"fvu": b"FVU"})
		self.assertEqual(self.doc.filing_actions[-1].job_id, "a" * 32)

	def test_an_fvu_job_of_the_old_api_is_not_sent(self):
		self.doc.filing_actions[-1].db_set("job_id", "in.co.example.jobs.1234")
		self.doc.reload()
		self.assertIsNone(efile._fvu_job_id(self.doc))

	def test_wrong_code_leaves_the_job_open_for_another_try(self):
		self._awaiting_code()
		error = {"code": "code_invalid", "message": "The code is wrong."}
		self.use_api(_job("awaiting_code", attempts_left=4, error=error))
		job = efile.verify(self.doc.name, "000000")
		self.assertEqual((job["attempts_left"], job["error"]), (4, error))
		self.doc.reload()
		self.assertEqual(self.doc.filing_status, "Filing")

	def test_expired_code_goes_back_to_the_choice_of_method(self):
		self._awaiting_code()
		error = {"code": "code_expired", "message": "The code expired."}
		self.use_api(_job("ready", available_methods=self.METHODS, error=error))
		self.assertEqual(efile.verify(self.doc.name, "000000")["status"], "ready")

	def test_a_lost_answer_reads_the_job_and_never_submits_twice(self):
		self._awaiting_code()
		succeeded = _job("succeeded", acknowledgement_number=TOKEN_NUMBER, filed_at="2026-10-31T10:00:00Z")
		for lost in (
			requests.ReadTimeout("timed out"),
			_refused(409, "verify_in_progress", "Still running."),
		):
			api = self.use_api(lost, _job("awaiting_code"))
			efile.verify(self.doc.name, "918273")
			self.assertEqual([call.method for call in api.calls], ["POST", "GET"])

		self.use_api(requests.ReadTimeout("timed out"), succeeded)
		self.assertEqual(efile.verify(self.doc.name, "918273")["status"], "succeeded")
		self.doc.reload()
		self.assertEqual(self.doc.filing_status, "Filed")

	def test_the_scheduled_poll_finishes_a_filing_too(self):
		self._awaiting_code()
		self.use_api(_job("succeeded", acknowledgement_number=TOKEN_NUMBER, filed_at="2026-10-31T10:00:00Z"))
		self._poll()
		self.assertEqual((self.doc.filing_status, self.doc.token_number), ("Filed", TOKEN_NUMBER))

	def test_unconfirmed_submit_is_not_filed_again_by_itself(self):
		self._awaiting_code()
		error = {"code": "submit_unconfirmed", "message": "The portal did not answer the submit."}
		self.use_api(_job("failed", error=error))
		self.assertEqual(efile.verify(self.doc.name, "918273")["error"]["code"], "submit_unconfirmed")
		self.doc.reload()
		self.assertEqual(self.doc.filing_status, "Failed")
		self.assertTrue(efile.is_unconfirmed(self.doc))
		self.assertIn("check the filed forms", self.doc.filing_actions[-1].message)

		api = self.use_api()
		self.assertRaisesRegex(frappe.ValidationError, "may have filed", self._start)
		self.assertEqual(api.calls, [])

		self.use_api(_job("preparing"))
		self._start(confirmed_not_filed=True)
		self.assertEqual(self.doc.filing_status, "Filing")

	def test_a_filing_found_on_the_portal_is_recorded_by_hand(self):
		args = (self.doc.name, TOKEN_NUMBER, "2026-10-31 15:30:00")
		self.assertRaises(frappe.ValidationError, efile.record_filing, *args)

		self._open("e_file", "awaiting_code", minutes_ago=filing.MAX_JOB_AGE_MINUTES + 1)
		self.use_api(_refused(404, "not_found", "No such job."))
		self._poll()
		self.assertTrue(efile.is_unconfirmed(self.doc))
		self.assertRaises(frappe.ValidationError, efile.record_filing, self.doc.name, "123", args[2])
		efile.record_filing(*args)
		self.doc.reload()
		self.assertEqual((self.doc.filing_status, self.doc.token_number), ("Filed", TOKEN_NUMBER))
		self.assertFalse(efile.is_unconfirmed(self.doc))

	def test_other_failures_can_be_tried_again(self):
		for code in ("password_invalid", "session_active", "session_lost", "dsc_required"):
			self._open("e_file", "preparing")
			self.use_api(_job("failed", error={"code": code, "message": f"Failed: {code}."}))
			self.assertEqual(efile.get_status(self.doc.name)["error"]["code"], code)
			self.doc.reload()
			self.assertEqual(self.doc.filing_status, "Failed")
			self.assertEqual(self.doc.filing_actions[-1].message, f"Failed: {code}.")
			self.assertFalse(efile.is_unconfirmed(self.doc))
			filing._check_precondition(self.doc, "e_file")

	def test_ending_the_other_session_is_asked_for(self):
		api = self.use_api(_job("preparing"))
		self._start(end_other_session=1)
		self.assertIs(api.calls[0].body["end_other_session"], True)

	def test_cancel(self):
		self._ready()
		api = self.use_api(_job("failed", error={"code": "cancelled", "message": "Cancelled by the client."}))
		efile.cancel(self.doc.name)
		self.assertEqual((api.calls[0].method, api.calls[0].path), ("DELETE", f"efile/jobs/{'a' * 32}"))
		self.doc.reload()
		self.assertEqual(self.doc.filing_status, "FVU Generated")
		self.assertIsNone(self.doc.get_open_job())

	def test_a_refused_method_is_shown(self):
		self._ready()
		self.use_api(_refused(409, "method_unavailable", "Choose another method."))
		self.assertRaisesRegex(TDSAPIError, "another method", efile.send_code, self.doc.name, "demat_evc")

	def test_write_access_is_needed(self):
		with self.set_user("Guest"):
			for call, args in (
				(efile.start, ("password",)),
				(efile.get_status, ()),
				(efile.send_code, ("aadhaar_otp",)),
				(efile.verify, ("1",)),
				(efile.cancel, ()),
				(efile.record_filing, (TOKEN_NUMBER, "2026-10-31")),
			):
				self.assertRaises(frappe.PermissionError, call, self.doc.name, *args)


class TestReceipt(_ReturnTestCase):
	def test_receipt_number_is_read_from_the_token_row(self):
		pdf = _receipt_pdf()
		self.assertEqual(filing.receipt_number_from_pdf(pdf, TOKEN_NUMBER), RECEIPT_NUMBER)
		self.assertIsNone(filing.receipt_number_from_pdf(pdf, "999999999999999"))
		self.assertIsNone(filing.receipt_number_from_pdf(pdf, None))
		self.assertIsNone(filing.receipt_number_from_pdf(b"not a pdf", TOKEN_NUMBER))

	def test_receipt_attached_after_submit_fills_the_number(self):
		self.doc.db_set({"filing_status": "Filed", "token_number": TOKEN_NUMBER})
		self.doc.submit()
		saved = filing.save_file("receipt.pdf", _receipt_pdf(), "TDS Return", self.doc.name, is_private=1)
		self.doc.receipt_file = saved.file_url
		self.doc.save()
		self.assertEqual(self.doc.acknowledgement_number, RECEIPT_NUMBER)

	def test_next_quarter_quotes_the_token_number(self):
		self.assertIsNone(
			self._new_return(quarter="Q3", previous_receipt_number=None).previous_receipt_number
		)
		frappe.db.delete("TDS Return", {"quarter": "Q3"})
		self.doc.db_set({"filing_status": "Filed", "token_number": TOKEN_NUMBER})
		following = self._new_return(quarter="Q3", previous_receipt_number=None)
		self.assertEqual(following.previous_receipt_number, TOKEN_NUMBER)


class TestReturnActions(_ReturnTestCase):
	"""The return's own buttons for the CSI and for challans."""

	def test_csi_download(self):
		self.use_api(_ok({"request_id": "R1", "status": "otp_sent"}, 201))
		self.doc.request_csi_otp("9876543210", "CSI for the Q2 TDS return")
		self.doc.reload()

		wrong = {"code": "otp_invalid", "message": "Wrong OTP."}
		self.use_api(_ok({"request_id": "R1", "status": "otp_sent", "attempts_left": 4, "error": wrong}))
		self.assertEqual(self.doc.submit_csi_otp("000000"), {"message": "Wrong OTP.", "attempts_left": 4})
		self.assertEqual(self.doc.csi_reference_id, "R1")

		content = f"8^{TAN}^ACME^9.5^2.191^1.2^1\nae77f2\n".encode()
		api = self.use_api(
			_ok({"request_id": "R1", "status": "succeeded", "output_url": SIGNED_URL.format("x.csi")}, 201),
			files={"x.csi": content},
		)
		self.assertTrue(self.doc.submit_csi_otp("123456")["csi_file"])
		self.assertEqual(api.calls[0].path, "csi/requests/R1/verify")
		self.assertEqual(self._attachment("csi_file"), content)
		self.assertIsNone(self.doc.csi_reference_id)

	def test_a_failed_csi_request_leaves_no_attempts(self):
		self.doc.db_set("csi_reference_id", "R1")
		expired = {"code": "otp_expired", "message": "The OTP expired."}
		self.use_api(_ok({"request_id": "R1", "status": "failed", "error": expired, "attempts_left": 0}))
		self.assertEqual(self.doc.submit_csi_otp("1"), {"message": "The OTP expired.", "attempts_left": 0})

	def test_check_and_import_challans(self):
		self.addCleanup(challans.forget_traces_password, TAN)
		self.assertTrue(self.doc.check_challans_on_traces()["credentials_required"])
		challans.set_traces_password(self.company, "traces-password")

		recorded = {**TRACES_CHALLAN, "deposit_date": "2026-08-07", "amount": 5000.0}
		new = {**TRACES_CHALLAN, "challan_serial": "09470"}
		self.use_api(_ok({"challans": [recorded, new], "total": 2}))
		result = self.doc.check_challans_on_traces()
		self.assertEqual([c["name"] for c in result["recorded"]], [self.challan.name])
		self.assertEqual([c["challan_serial"] for c in result["unrecorded"]], ["09470"])
		self.challan.reload()
		self.assertEqual((self.challan.traces_status, self.challan.traces_amount), ("UNCLAIMED", 5000))

		self.use_api(_ok({"challans": [recorded, new], "total": 2}))
		created = self.doc.import_traces_challans(result["unrecorded"])
		self.assertEqual(frappe.db.get_value("TDS Challan", created, "challan_serial_no"), "09470")

		challans.forget_traces_password(TAN)
		self.assertRaisesRegex(
			frappe.ValidationError, "login has ended", self.doc.import_traces_challans, result["unrecorded"]
		)

	def test_check_one_challan(self):
		challans.keep_traces_password(TAN, "traces-password")
		self.addCleanup(challans.forget_traces_password, TAN)
		self.use_api(_ok({"challan": {**TRACES_CHALLAN, "amount": 5000.0}}))
		self.assertEqual(self.challan.check_on_traces(), {"status": "UNCLAIMED", "amount_matches": True})
		self.use_api(_ok({"challan": None}))
		self.assertEqual(self.challan.check_on_traces()["status"], challans.NOT_FOUND)


class TestMockMode(_ReturnTestCase):
	def test_whole_flow_runs_without_the_api(self):
		self.enterContext(patch.dict(frappe.conf, {"tds_api_mock": 1, "ic_api_secret": None}))
		api = self.use_api()
		self.doc.request_csi_otp("9876543210", "CSI for the Q2 TDS return")
		self.assertTrue(self.doc.submit_csi_otp("123456")["csi_file"])
		for step in ("validate", "generate_txt", "generate_fvu"):
			self._run(step)
			self._poll()
			self.assertEqual(self.doc.filing_status, filing.STEP_SPECS[step]["done"])

		self.assertEqual(efile.start(self.doc.name, "password")["status"], "ready")
		self.assertEqual(efile.send_code(self.doc.name, "aadhaar_otp")["status"], "awaiting_code")
		efile.verify(self.doc.name, "123456")
		self.doc.reload()
		self.assertEqual(self.doc.filing_status, "Filed")
		self.assertEqual(self.doc.token_number, mock_api.MOCK_TOKEN_NUMBER)
		self.assertEqual(api.calls, [])

	def test_mock_traces_mirrors_recorded_challans(self):
		self.enterContext(patch.dict(frappe.conf, {"tds_api_mock": 1}))
		challans.keep_traces_password(TAN, "any")
		self.addCleanup(challans.forget_traces_password, TAN)
		result = self.doc.check_challans_on_traces()
		self.assertEqual(result["recorded"][0]["traces_amount"], 5000)
		self.assertEqual([c["challan_serial"] for c in result["unrecorded"]], ["99999"])
		self.assertEqual(self.challan.check_on_traces()["status"], "UNCLAIMED")


class TestZipHandling(IntegrationTestCase):
	def test_member_is_found_by_its_suffix(self):
		content = _zip(**{"138RQ2__fvu": "FVU"})
		self.assertEqual(filing._extract_from_zip(content, ".fvu"), b"FVU")
		self.assertIsNone(filing._extract_from_zip(content, ".pdf"))
		self.assertIsNone(filing._extract_from_zip(b"not-a-zip", ".fvu"))


class TestAddressAndContactMapping(IntegrationTestCase):
	"""Selecting an Address/Contact must cover every payer field it can."""

	@staticmethod
	def _map():
		from india_payroll.india_payroll.doctype.tds_return.tds_return import (
			ADDRESS_AND_CONTACT_MAP,
		)

		return ADDRESS_AND_CONTACT_MAP

	def test_sources_exist_on_the_linked_doctypes(self):
		for link_field, mapping in self._map().items():
			doctype = "Address" if "address" in link_field else "Contact"
			meta = frappe.get_meta(doctype)
			for source in mapping:
				self.assertTrue(meta.get_field(source), f"{doctype}.{source} missing")

	def test_targets_exist_on_the_return(self):
		meta = frappe.get_meta("TDS Return")
		for link_field, mapping in self._map().items():
			self.assertTrue(meta.get_field(link_field), f"{link_field} missing")
			for target in mapping.values():
				self.assertTrue(meta.get_field(target), f"TDS Return.{target} missing")

	def test_no_target_is_written_by_two_sources(self):
		for link_field, mapping in self._map().items():
			targets = list(mapping.values())
			self.assertEqual(len(targets), len(set(targets)), f"{link_field} maps twice")


class TestChallanMonthMapping(IntegrationTestCase):
	def test_month_derived_from_challan_date(self):
		from india_payroll.india_payroll.doctype.tds_challan.tds_challan import (
			deduction_month_from_date,
		)

		# TDS is deposited by the 7th of the following month.
		self.assertEqual(deduction_month_from_date("2026-05-07"), "April")
		self.assertEqual(deduction_month_from_date("2026-04-07"), "March")
		self.assertEqual(deduction_month_from_date("2026-01-07"), "December")

	def _map(self, challans):
		import india_payroll.india_payroll.doctype.tds_challan.tds_challan as challan_module

		with patch.object(challan_module, "get_challans_for_period", return_value=challans):
			return data_assembly.build_challan_month_map("ACME", "2026-2027", "Q1")

	def test_explicit_month_wins_over_the_date(self):
		challans = [
			frappe._dict(name="CH-1", challan_date=getdate("2026-05-07"), deduction_month="June"),
		]
		by_month, sole = self._map(challans)
		self.assertEqual(by_month, {"June": "CH-1"})
		self.assertEqual(sole, "CH-1")

	def test_month_falls_back_to_the_challan_date(self):
		challans = [frappe._dict(name="CH-1", challan_date=getdate("2026-05-07"), deduction_month=None)]
		by_month, _sole = self._map(challans)
		self.assertEqual(by_month, {"April": "CH-1"})

	def test_one_challan_per_month_maps_each(self):
		challans = [
			frappe._dict(name="CH-1", challan_date=getdate("2026-05-07"), deduction_month="April"),
			frappe._dict(name="CH-2", challan_date=getdate("2026-06-07"), deduction_month="May"),
			frappe._dict(name="CH-3", challan_date=getdate("2026-07-07"), deduction_month="June"),
		]
		by_month, sole = self._map(challans)
		self.assertEqual(by_month, {"April": "CH-1", "May": "CH-2", "June": "CH-3"})
		self.assertIsNone(sole, "several challans means no single fallback")

	def test_duplicate_month_keeps_the_earliest(self):
		challans = [
			frappe._dict(name="CH-LATE", challan_date=getdate("2026-05-20"), deduction_month="April"),
			frappe._dict(name="CH-EARLY", challan_date=getdate("2026-05-07"), deduction_month="April"),
		]
		by_month, _sole = self._map(challans)
		self.assertEqual(by_month["April"], "CH-EARLY")

	def test_no_challans_maps_nothing(self):
		by_month, sole = self._map([])
		self.assertEqual(by_month, {})
		self.assertIsNone(sole)


class TestLastFailedRequest(IntegrationTestCase):
	def _log(self, status, error=None, reference_name="RET-LAST-1"):
		log = frappe.get_doc(
			{
				"doctype": "Integration Request",
				"integration_request_service": api_client.INTEGRATION_SERVICE,
				"request_description": "POST https://api.example/tds/challans/search",
				"status": status,
				"error": error,
				"reference_doctype": "TDS Return",
				"reference_docname": reference_name,
			}
		)
		log.flags.ignore_links = True
		return log.insert(ignore_permissions=True)

	def test_latest_failure_is_shown(self):
		self._log("Completed")
		log = self._log(
			"Failed",
			json.dumps({"success": False, "error": {"code": "x", "message": "Insufficient privilege"}}),
		)
		error = api_client.get_last_failed_request("TDS Return", "RET-LAST-1")
		self.assertEqual(error["message"], "Insufficient privilege")
		self.assertEqual(error["name"], log.name)

	def test_later_success_clears_it(self):
		self._log("Failed", json.dumps({"message": "Insufficient privilege"}))
		self._log("Completed")
		self.assertIsNone(api_client.get_last_failed_request("TDS Return", "RET-LAST-1"))
		self.assertIsNone(api_client.get_last_failed_request("TDS Return", "RET-LAST-OTHER"))

	def test_plain_text_and_exception_errors(self):
		self.assertEqual(api_client._request_error_message("timed out"), "timed out")
		self.assertEqual(api_client._request_error_message(json.dumps({"exception": "refused"})), "refused")

	def test_link_hidden_without_access(self):
		self._log("Failed", json.dumps({"message": "Insufficient privilege"}))
		with patch.object(frappe, "has_permission", return_value=False):
			error = api_client.get_last_failed_request("TDS Return", "RET-LAST-1")
		self.assertIsNone(error["name"])
		self.assertEqual(error["message"], "Insufficient privilege")
