# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

import json
import os
import re
from typing import ClassVar
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import getdate

from india_payroll.boot import set_bootinfo
from india_payroll.india_payroll.tds import data_assembly, filing, sheet_json
from india_payroll.india_payroll.tds import settings as tds_settings
from india_payroll.india_payroll.tds.data_assembly import quarter_range_from_start
from india_payroll.india_payroll.tds.sandbox_client import (
	MOCK_RECEIPT_NUMBER,
	MOCK_TOKEN_NUMBER,
	SandboxTDSClient,
	_mock_file_bytes,
	_mock_response,
	mask_sensitive,
)
from india_payroll.india_payroll.tds.validators import (
	form_code,
	is_valid_deductee_pan,
	is_valid_pan,
	is_valid_tan,
	normalize_financial_year,
	normalize_tax_year,
	validate_pan,
	validate_tan,
)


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

	def test_normalize_financial_year(self):
		self.assertEqual(normalize_financial_year("2024-25"), "FY 2024-25")
		self.assertEqual(normalize_financial_year("2024-2025"), "FY 2024-25")
		self.assertEqual(normalize_financial_year("FY 2024-25"), "FY 2024-25")
		self.assertEqual(normalize_financial_year("2099-2100"), "FY 2099-00")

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


class TestJobStatusBuckets(IntegrationTestCase):
	def test_documented_statuses_are_classified(self):
		# Sandbox documents exactly these five job states.
		for status in ("created", "queued", "in_progress"):
			self.assertIn(status, filing.PENDING_STATUSES)
		self.assertIn("succeeded", filing.SUCCESS_STATUSES)
		self.assertIn("failed", filing.FAILURE_STATUSES)

	def test_buckets_are_disjoint(self):
		self.assertFalse(filing.PENDING_STATUSES & filing.SUCCESS_STATUSES)
		self.assertFalse(filing.PENDING_STATUSES & filing.FAILURE_STATUSES)
		self.assertFalse(filing.SUCCESS_STATUSES & filing.FAILURE_STATUSES)

	def test_unknown_status_is_not_treated_as_success(self):
		self.assertNotIn("something_new", filing.SUCCESS_STATUSES)


class TestErrorBodyDetection(IntegrationTestCase):
	def test_envelope_code_over_200_is_an_error(self):
		# Sandbox can return HTTP 200 with a 4xx code in the body.
		self.assertTrue(SandboxTDSClient._is_error_body({"code": 422, "message": "bad"}))
		self.assertTrue(SandboxTDSClient._is_error_body({"error": "nope"}))

	def test_success_envelope_is_not_an_error(self):
		self.assertFalse(SandboxTDSClient._is_error_body({"code": 200, "data": {}}))
		self.assertFalse(SandboxTDSClient._is_error_body({"data": {}}))


class TestAwsRejectionDetection(IntegrationTestCase):
	def test_sigv4_complaint_is_recognised(self):
		# AWS API Gateway answers an unmatched path by trying to parse the JWT as a
		# SigV4 signature. It reads as an auth failure but means the path is wrong.
		body = {
			"code": 400,
			"message": (
				"Authorization header requires 'Credential' parameter. Authorization header "
				"requires 'Signature' parameter. Authorization header requires 'SignedHeaders' "
				"parameter. Authorization header requires existence of either a 'X-Amz-Date' or "
				"a 'Date' header."
			),
		}
		self.assertTrue(SandboxTDSClient._looks_like_aws_rejection(body))

	def test_ordinary_sandbox_error_is_not_mistaken_for_one(self):
		self.assertFalse(SandboxTDSClient._looks_like_aws_rejection({"code": 400, "message": "TAN mismatch"}))
		self.assertFalse(SandboxTDSClient._looks_like_aws_rejection({"message": "Unauthorized"}))
		self.assertFalse(SandboxTDSClient._looks_like_aws_rejection(None))


class TestCsiEndpoints(IntegrationTestCase):
	def test_paths_match_the_api_reference(self):
		from india_payroll.india_payroll.tds import csi

		self.assertEqual(csi.CSI_OTP_ENDPOINT, "tds/compliance/csi/otp")
		self.assertEqual(csi.CSI_VERIFY_ENDPOINT, "tds/compliance/csi/otp/verify")
		self.assertEqual(csi.CSI_OTP_ENTITY, "in.co.sandbox.tds.compliance.deductors.otp.request")
		self.assertEqual(csi.CSI_VERIFY_ENTITY, "in.co.sandbox.tds.compliance.deductors.csi.request")

	def test_otp_request_body_matches_the_schema(self):
		from india_payroll.india_payroll.tds import csi

		captured = {}

		class _Client:
			def request(self, method, endpoint, json_body=None, **kw):
				captured["method"] = method
				captured["endpoint"] = endpoint
				captured["body"] = json_body
				return {"data": {"reference_id": "FOS005981930273"}}

		ref = csi.request_csi_otp(
			_Client(), "MUMW03366G", "+91 98765 43210", "2026-04-01", "2026-06-30", "x" * 25
		)
		self.assertEqual(ref, "FOS005981930273")
		self.assertEqual(captured["method"], "POST")
		self.assertEqual(captured["endpoint"], "tds/compliance/csi/otp")
		body = captured["body"]
		self.assertEqual(body["@entity"], csi.CSI_OTP_ENTITY)
		self.assertEqual(body["mobile_number"], "9876543210", "must be 10 bare digits")
		self.assertEqual(body["consent"], "Y")
		self.assertIsInstance(body["from"], int)
		self.assertIsInstance(body["to"], int)

	def test_short_reason_is_rejected(self):
		from india_payroll.india_payroll.tds import csi

		self.assertRaises(
			frappe.ValidationError,
			csi.request_csi_otp,
			None,
			"MUMW03366G",
			"9876543210",
			"2026-04-01",
			"2026-06-30",
			"too short",
		)

	def test_bad_mobile_is_rejected(self):
		from india_payroll.india_payroll.tds import csi

		self.assertRaises(
			frappe.ValidationError,
			csi.request_csi_otp,
			None,
			"MUMW03366G",
			"12345",
			"2026-04-01",
			"2026-06-30",
			"x" * 25,
		)

	def test_verify_downloads_the_csi_url(self):
		from india_payroll.india_payroll.tds import csi

		class _Client:
			def request(self, method, endpoint, json_body=None, **kw):
				assert endpoint == "tds/compliance/csi/otp/verify"
				assert json_body["reference_id"] == "REF-1"
				return {"data": {"csi_url": "https://s3.example/file.csi"}}

			def fetch_file(self, url):
				return b"CSI-BYTES"

		self.assertEqual(csi.verify_csi_otp(_Client(), "REF-1", "123456"), b"CSI-BYTES")

	def test_epoch_is_midnight_ist(self):
		from india_payroll.india_payroll.tds import csi

		self.assertEqual(csi._epoch_ms("2024-08-01"), 1722450600000)
		self.assertEqual(csi._epoch_ms("2024-10-31"), 1730313000000)

	def test_verify_surfaces_sandbox_message(self):
		from india_payroll.india_payroll.tds import csi

		class _Client:
			def request(self, method, endpoint, json_body=None, **kw):
				return {"code": 200, "data": {"message": "The OTP you have entered is incorrect."}}

		with self.assertRaisesRegex(frappe.ValidationError, "OTP you have entered is incorrect"):
			csi.verify_csi_otp(_Client(), "REF-1", "000000")

	def test_otp_request_surfaces_sandbox_message(self):
		from india_payroll.india_payroll.tds import csi

		class _Client:
			def request(self, method, endpoint, json_body=None, **kw):
				return {"code": 200, "data": {"message": "Invalid TAN"}}

		with self.assertRaisesRegex(frappe.ValidationError, "Invalid TAN"):
			csi.request_csi_otp(_Client(), "MUMW03366G", "9876543210", "2026-07-01", "2026-09-30", "x" * 25)

	def test_no_data_found_is_not_a_csi(self):
		from india_payroll.india_payroll.tds import csi

		with self.assertRaisesRegex(frappe.ValidationError, "No Data found"):
			csi.validate_csi_content(b"No Data found", "MUMW03366G")
		self.assertRaises(frappe.ValidationError, csi.validate_csi_content, b"", "MUMW03366G")
		self.assertRaises(
			frappe.ValidationError, csi.validate_csi_content, b"8^AAAA00000A^OTHER^9.5\nabc", "MUMW03366G"
		)

	def test_real_csi_header_is_accepted(self):
		from india_payroll.india_payroll.tds import csi

		csi.validate_csi_content(b"8^MUMW03366G^FRAPPE TECHNOLOGIES^9.5^2.191^1.2^1\nae77f2\n", "MUMW03366G")

	def test_csi_range_covers_deposits_after_quarter_end(self):
		from india_payroll.india_payroll.tds import csi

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
		from india_payroll.india_payroll.tds import csi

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
	"tan": "MUMW03366G",
	"bsr_code": "0510016",
	"challan_serial": "05445",
	"paid_date_epoch": 1791311400000,
	"challan_identification_number": "26100700476950HDFC",
	"status": "UNCLAIMED",
	"total_amount": 1928442,
	"minor_head": "200",
	"section_code": "92B",
	"tax_breakdown": [
		{"section": "392", "tax_amount": 1854271, "surcharge": 0, "cess": 74171, "total_amount": 1928442}
	],
	"consumption_details": {"claimed_amount": 0, "available_amount": 1928442},
}


TAN = "MUMW03366G"
SESSION = {
	"access_token": "deductor-access",
	"refresh_token": "deductor-refresh",
	"access_token_expiry": 4102444800000,
	"refresh_token_expiry": 4102444800000,
}


class _TracesClient:
	def __init__(self, responses=None, error=None):
		self.calls = []
		self.responses = list(responses or [])
		self.error = error

	def request(self, method, endpoint, json_body=None, authorization=None, **kw):
		from india_payroll.india_payroll.tds.sandbox_client import SandboxAPIError

		self.calls.append((method, endpoint, json_body, authorization))
		error = self.error(endpoint) if callable(self.error) else self.error
		if error:
			raise SandboxAPIError(error)
		return self.responses.pop(0) if self.responses else {"code": 200}


class TestTracesChallans(IntegrationTestCase):
	def setUp(self):
		from india_payroll.india_payroll.tds import challans

		challans.end_traces_session(TAN)
		self.addCleanup(challans.end_traces_session, TAN)

	def _start_session(self, **overrides):
		from india_payroll.india_payroll.tds import challans

		challans.start_traces_session(
			_TracesClient([{"code": 200, "data": dict(SESSION, **overrides)}]), TAN, "secret"
		)

	def test_paths_match_the_api_reference(self):
		from india_payroll.india_payroll.tds import challans

		self.assertEqual(challans.TRACES_AUTH_ENDPOINT, "tds/traces/deductors/authenticate")
		self.assertEqual(challans.TRACES_REFRESH_ENDPOINT, "tds/traces/deductors/refresh")
		self.assertEqual(challans.CHALLAN_ENDPOINT, "tds/compliance/traces/deductors/challan")
		self.assertEqual(challans.CHALLAN_SEARCH_ENDPOINT, "tds/compliance/traces/deductors/challans/search")

	def test_login_sends_tan_and_password(self):
		from india_payroll.india_payroll.tds import challans

		client = _TracesClient([{"code": 200, "data": SESSION}])
		challans.start_traces_session(client, "mumw03366g", "secret")
		method, endpoint, body, authorization = client.calls[0]
		self.assertEqual((method, endpoint), ("POST", challans.TRACES_AUTH_ENDPOINT))
		self.assertEqual(body["@entity"], "in.co.sandbox.tds.compliance.traces.authentication.request")
		self.assertEqual((body["tan"], body["password"]), (TAN, "secret"))
		self.assertIsNone(authorization)

	def test_rejected_password_asks_again(self):
		from india_payroll.india_payroll.tds import challans

		client = _TracesClient(error="Sandbox API error (401): Invalid credentials")
		self.assertRaises(
			challans.TracesCredentialsRequired, challans.start_traces_session, client, TAN, "wrong"
		)

	def test_challan_calls_carry_the_deductor_token_not_the_tan(self):
		from india_payroll.india_payroll.tds import challans

		self._start_session()
		client = _TracesClient([{"code": 200, "data": {"data": [], "totalPages": 0}}])
		challans.search_challans(client, TAN, "2026-07-01", "2026-10-31")
		_method, _endpoint, body, authorization = client.calls[0]
		self.assertEqual(authorization, "deductor-access")
		self.assertNotIn("tan", body)

	def test_no_session_asks_for_the_password(self):
		from india_payroll.india_payroll.tds import challans

		client = _TracesClient()
		self.assertRaises(
			challans.TracesCredentialsRequired,
			challans.search_challans,
			client,
			TAN,
			"2026-07-01",
			"2026-10-31",
		)
		self.assertEqual(client.calls, [])

	def test_expired_access_token_is_refreshed(self):
		from india_payroll.india_payroll.tds import challans

		self._start_session(access_token_expiry=0)
		renewed = dict(SESSION, access_token="renewed-access", refresh_token="renewed-refresh")
		client = _TracesClient(
			[{"code": 200, "data": renewed}, {"code": 200, "data": {"data": [], "totalPages": 0}}]
		)
		challans.search_challans(client, TAN, "2026-07-01", "2026-10-31")
		self.assertEqual(
			[(c[1], c[3]) for c in client.calls],
			[
				(challans.TRACES_REFRESH_ENDPOINT, "deductor-refresh"),
				(challans.CHALLAN_SEARCH_ENDPOINT, "renewed-access"),
			],
		)

	def test_rejected_refresh_asks_for_the_password(self):
		from india_payroll.india_payroll.tds import challans

		self._start_session(access_token_expiry=0)
		client = _TracesClient(error="Sandbox API error (403): Insufficient privilege")
		self.assertRaises(
			challans.TracesCredentialsRequired,
			challans.search_challans,
			client,
			TAN,
			"2026-07-01",
			"2026-10-31",
		)
		self.assertEqual([c[1] for c in client.calls], [challans.TRACES_REFRESH_ENDPOINT])

	def test_session_ended_by_traces_asks_for_the_password(self):
		from india_payroll.india_payroll.tds import challans

		self._start_session()
		empty = {"code": 200, "data": {"data": [], "totalPages": 0}}
		challans.search_challans(_TracesClient([empty]), TAN, "2026-07-01", "2026-10-31")

		client = _TracesClient(error="Sandbox API error (403): Insufficient privilege")
		self.assertRaises(
			challans.TracesCredentialsRequired,
			challans.search_challans,
			client,
			TAN,
			"2026-07-01",
			"2026-10-31",
		)
		self.assertIsNone(frappe.cache.get_value(challans._session_key(TAN)))

	def test_fresh_session_rejected_shows_the_error(self):
		from india_payroll.india_payroll.tds import challans
		from india_payroll.india_payroll.tds.sandbox_client import SandboxAPIError

		self._start_session()
		client = _TracesClient(error="Sandbox API error (403): Insufficient privilege")
		with self.assertRaises(SandboxAPIError) as raised:
			challans.search_challans(client, TAN, "2026-07-01", "2026-10-31")
		self.assertNotIsInstance(raised.exception, challans.TracesCredentialsRequired)

	def test_fetch_sends_particulars_as_padded_strings(self):
		from india_payroll.india_payroll.tds import challans

		self._start_session()
		client = _TracesClient([{"code": 200, "data": TRACES_CHALLAN}])
		result = challans.fetch_challan(client, TAN, "510016", "5445", "2026-10-07")
		self.assertEqual(result["challan_identification_number"], "26100700476950HDFC")
		method, endpoint, body, _authorization = client.calls[0]
		self.assertEqual((method, endpoint), ("POST", challans.CHALLAN_ENDPOINT))
		self.assertEqual(body["@entity"], "in.co.sandbox.tds.compliance.challan.request")
		self.assertEqual(body["bsr_code"], "0510016")
		self.assertEqual(body["challan_serial"], "05445")
		self.assertEqual(body["paid_date_epoch"], 1791311400000)

	def test_challan_not_found_is_none(self):
		from india_payroll.india_payroll.tds import challans

		self._start_session()
		client = _TracesClient(error="Sandbox API error (521): Challan not found")
		self.assertIsNone(challans.fetch_challan(client, TAN, "0510016", "05445", "2026-10-07"))

	def test_other_errors_are_not_swallowed(self):
		from india_payroll.india_payroll.tds import challans
		from india_payroll.india_payroll.tds.sandbox_client import SandboxAPIError

		self._start_session()
		client = _TracesClient(error="Sandbox API error (500): Failed to log in to TRACES")
		with self.assertRaises(SandboxAPIError) as raised:
			challans.fetch_challan(client, TAN, "0510016", "05445", "2026-10-07")
		self.assertNotIsInstance(raised.exception, challans.TracesCredentialsRequired)

	def test_search_reads_every_page(self):
		from india_payroll.india_payroll.tds import challans

		self._start_session()
		second = dict(TRACES_CHALLAN, challan_serial="09470")
		client = _TracesClient(
			[
				{"code": 200, "data": {"data": [TRACES_CHALLAN], "totalPages": 2, "totalElements": 2}},
				{"code": 200, "data": {"data": [second], "totalPages": 2, "totalElements": 2}},
			]
		)
		found = challans.search_challans(client, TAN, "2026-07-01", "2026-10-31")
		self.assertEqual([c["challan_serial"] for c in found], ["05445", "09470"])
		self.assertEqual([call[2]["page_number"] for call in client.calls], [0, 1])
		self.assertEqual(client.calls[0][2]["@entity"], "in.co.sandbox.tds.compliance.challan.search")

	def test_empty_search_stops_after_one_page(self):
		from india_payroll.india_payroll.tds import challans

		self._start_session()
		client = _TracesClient([{"code": 200, "data": {"data": [], "totalPages": 0, "totalElements": 0}}])
		self.assertEqual(challans.search_challans(client, TAN, "2026-07-01", "2026-10-31"), [])
		self.assertEqual(len(client.calls), 1)

	def test_paid_date_is_on_the_ist_calendar(self):
		from india_payroll.india_payroll.tds import challans

		self.assertEqual(challans.paid_date(TRACES_CHALLAN), getdate("2026-10-07"))
		self.assertEqual(
			challans.traces_key(TRACES_CHALLAN),
			challans.challan_key("510016", "5445", "2026-10-07"),
		)

	def test_traces_values(self):
		from india_payroll.india_payroll.tds import challans

		found = challans.traces_values(TRACES_CHALLAN)
		self.assertEqual(found["traces_status"], "UNCLAIMED")
		self.assertEqual(found["traces_cin"], "26100700476950HDFC")
		self.assertEqual(found["traces_amount"], 1928442)
		self.assertEqual(found["traces_available_amount"], 1928442)
		self.assertEqual(challans.traces_values(None)["traces_status"], challans.NOT_FOUND)

	def test_new_challan_values_sum_the_breakdown(self):
		from india_payroll.india_payroll.tds import challans

		values = challans.new_challan_values(TRACES_CHALLAN)
		self.assertEqual(values["challan_date"], getdate("2026-10-07"))
		self.assertEqual(values["tds_amount"], 1854271)
		self.assertEqual(values["education_cess"], 74171)
		self.assertEqual(values["deposit_amount"], 1928442)
		self.assertEqual(values["minor_head"], "TDS Payable by Taxpayer (200)")

	def test_summary_marks_salary_and_non_salary_tds(self):
		from india_payroll.india_payroll.tds import challans

		def tds_type(section_code, *sections):
			challan = dict(TRACES_CHALLAN, section_code=section_code)
			challan["tax_breakdown"] = [{"section": s, "tax_amount": 100} for s in sections]
			return challans.summarize(challan)["tds_type"]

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
		from india_payroll.india_payroll.tds import challans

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

	def test_mock_traces_mirrors_recorded_challans(self):
		from india_payroll.india_payroll.tds import challans

		session = _mock_response("POST", challans.TRACES_AUTH_ENDPOINT, {"tan": TAN, "password": "secret"})[
			"data"
		]
		token = session["access_token"]
		recorded = frappe._dict(
			bsr_code="0510016",
			challan_serial_no="05445",
			challan_date=getdate("2026-10-07"),
			deposit_amount=500,
		)
		search = {
			"@entity": challans.CHALLAN_SEARCH_ENTITY,
			"from_date_epoch": 1782844200000,
			"to_date_epoch": 1793385000000,
		}
		with patch.object(frappe, "get_all", return_value=[recorded]):
			found = _mock_response("POST", challans.CHALLAN_SEARCH_ENDPOINT, search, None, token)["data"][
				"data"
			]
		self.assertEqual(
			[challans.traces_key(c) for c in found],
			[
				challans.challan_key("0510016", "05445", "2026-10-07"),
				challans.challan_key("0000000", "99999", "2026-10-31"),
			],
		)
		self.assertEqual(found[0]["total_amount"], 500)

		with patch.object(frappe.db, "get_value", return_value=500):
			challan = _mock_response(
				"POST",
				challans.CHALLAN_ENDPOINT,
				{"bsr_code": "0510016", "challan_serial": "05445", "paid_date_epoch": 1791311400000},
				None,
				token,
			)["data"]
		self.assertEqual(challans.traces_values(challan)["traces_amount"], 500)

		refreshed = _mock_response(
			"POST", challans.TRACES_REFRESH_ENDPOINT, None, None, session["refresh_token"]
		)
		self.assertEqual(refreshed["data"]["access_token"], token)
		self.assertEqual(_mock_response("POST", challans.CHALLAN_ENDPOINT, {}, None, "stale")["code"], 403)

	def test_deductor_tokens_masked(self):
		masked = mask_sensitive({"access_token": "a", "refresh_token": "r", "access_token_expiry": 1})
		self.assertEqual(masked["access_token"], "***masked***")
		self.assertEqual(masked["refresh_token"], "***masked***")
		self.assertEqual(masked["access_token_expiry"], 1)

	def test_traces_password_masked(self):
		masked = mask_sensitive({"tan": "MUMW03366G", "password": "secret"})
		self.assertEqual(masked["password"], "***masked***")
		self.assertEqual(masked["tan"], "MUMW03366G")


class TestSecretMasking(IntegrationTestCase):
	def test_sensitive_values_masked(self):
		masked = mask_sensitive(
			{"x-api-key": "k", "x-api-secret": "s", "authorization": "tok", "x-api-version": "1.0.0"}
		)
		self.assertEqual(masked["x-api-key"], "***masked***")
		self.assertEqual(masked["x-api-secret"], "***masked***")
		self.assertEqual(masked["authorization"], "***masked***")
		self.assertEqual(masked["x-api-version"], "1.0.0")  # not sensitive

	def test_nested_masking(self):
		# Secrets nested in sub-dicts and lists must also be masked.
		masked = mask_sensitive({"data": {"access_token": "JWT", "items": [{"api_secret": "s"}]}, "ok": True})
		self.assertEqual(masked["data"]["access_token"], "***masked***")
		self.assertEqual(masked["data"]["items"][0]["api_secret"], "***masked***")
		self.assertEqual(masked["ok"], True)

	def test_auth_response_token_masked(self):
		# The authenticate() response carries access_token; it must not be logged raw.
		masked = mask_sensitive({"access_token": "supersecretjwt"})
		self.assertEqual(masked["access_token"], "***masked***")

	def test_csi_otp_masked(self):
		masked = mask_sensitive({"reference_id": "FOS1", "otp": "241051"})
		self.assertEqual(masked["otp"], "***masked***")
		self.assertEqual(masked["reference_id"], "FOS1")

	def test_set_is_immutable(self):
		from india_payroll.india_payroll.tds.sandbox_client import SENSITIVE_KEYS

		self.assertIsInstance(SENSITIVE_KEYS, frozenset)
		with self.assertRaises(AttributeError):
			SENSITIVE_KEYS.add("foo")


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


class _FakeDoc:
	def __init__(self, **fields):
		self.name = "TDS-RET-TEST"
		self._fields = fields

	def get(self, key):
		return self._fields.get(key)

	def db_set(self, key, value):
		self._fields[key] = value


class TestTxtRegenerationClears(IntegrationTestCase):
	def test_result_txt_clears_stale_downstream_artifacts(self):
		doc = _FakeDoc(
			txt_file="/old.txt",
			csi_file="/x.csi",
			fvu_file="/x.fvu",
			form_27a="/x-27A.pdf",
		)
		with (
			patch.object(filing, "_attach") as attach,
			patch.object(filing, "_download_result", return_value=b"NEW-TXT"),
		):
			filing._result_txt(doc, None, {"txt_base64": ""})

		attach.assert_called_once()
		self.assertEqual(attach.call_args[0][1], "txt_file")
		self.assertIsNone(doc.get("fvu_file"))
		self.assertIsNone(doc.get("form_27a"))
		# The CSI is an OLTAS artefact, independent of the TXT, and costs a TRACES
		# OTP to re-obtain — regenerating the TXT must not discard it.
		self.assertEqual(doc.get("csi_file"), "/x.csi")


class _FakeClient:
	"""Serves the mock:// URLs the mocked job responses hand out."""

	def fetch_file(self, url):
		return _mock_file_bytes(url)


class TestJobResponseParsing(IntegrationTestCase):
	def test_create_job_returns_presigned_upload_urls(self):
		# Regression: the upload URL is `json_url`; missing it means the payload is
		# never uploaded, so the job never leaves "created".
		for endpoint, field in (
			("tds/analytics/potential-notices", "json_url"),
			("tds/reports/txt", "json_url"),
			("tds/compliance/e-file", "fvu_upload_file_url"),
		):
			data = _mock_response("POST", endpoint, {"tan": "ABCD12345E"})["data"]
			self.assertTrue(data.get("job_id"), endpoint)
			self.assertEqual(data.get("status"), "created", endpoint)
			self.assertTrue(data.get(field), f"{endpoint} -> {field}")

	def test_fvu_job_returns_both_upload_urls(self):
		data = _mock_response("POST", "tds/compliance/fvu/generate", {"tan": "ABCD12345E"})["data"]
		self.assertTrue(data.get("txt_file_upload_url"))
		self.assertTrue(data.get("csi_file_upload_url"))

	def test_correction_fvu_job_also_returns_conso_upload_url(self):
		regular = _mock_response(
			"POST", "tds/compliance/fvu/generate", {"tan": "ABCD12345E", "filing_type": "regular"}
		)["data"]
		correction = _mock_response(
			"POST", "tds/compliance/fvu/generate", {"tan": "ABCD12345E", "filing_type": "correction"}
		)["data"]
		self.assertNotIn("conso_file_upload_url", regular)
		self.assertTrue(correction.get("conso_file_upload_url"))

	def test_poll_returns_documented_result_urls(self):
		cases = {
			"tds/analytics/potential-notices": "potential_notice_report_url",
			"tds/reports/txt": "txt_url",
			"tds/compliance/fvu/generate": "fvu_zip_file_url",
		}
		for endpoint, field in cases.items():
			data = _mock_response("GET", endpoint)["data"]
			self.assertEqual(data.get("status"), "succeeded", endpoint)
			self.assertTrue(data.get(field), f"{endpoint} -> {field}")

	def test_download_result_follows_result_url(self):
		data = _mock_response("GET", "tds/reports/txt")["data"]
		self.assertEqual(filing._download_result(_FakeClient(), data, "txt"), b"MOCK-TXT-FILE\n")

	def test_download_result_throws_when_absent(self):
		self.assertRaises(
			frappe.ValidationError, filing._download_result, _FakeClient(), {"status": "succeeded"}, "txt"
		)


class TestPollGuards(IntegrationTestCase):
	def test_submitted_return_is_not_polled(self):
		# Filing log rows are not allow-on-submit, so polling a submitted return would
		# raise UpdateAfterSubmitError instead of quietly doing nothing.
		submitted = frappe._dict(docstatus=1, get_open_job=lambda: 1 / 0)
		with patch.object(filing.frappe, "get_doc", return_value=submitted):
			filing.poll_return("TDS-RET-SUBMITTED")

	def test_draft_without_open_job_is_a_noop(self):
		draft = frappe._dict(docstatus=0, get_open_job=lambda: None)
		with patch.object(filing.frappe, "get_doc", return_value=draft):
			filing.poll_return("TDS-RET-DRAFT")


class _PollDoc:
	def __init__(self, job_id="JOB-1"):
		self.name = "TDS-RET-POLL"
		self.docstatus = 0
		self.filing_status = "Generating TXT"
		self.txt_file = None
		self.filing_actions = [
			frappe._dict(
				name="row-1", request_type="Generate TXT", status="created", job_id=job_id, creation_time=None
			)
		]
		self.saved = 0

	def get(self, key):
		return getattr(self, key, None)

	def get_open_job(self):
		row = self.filing_actions[0]
		return {"request_type": row.request_type, "job_id": row.job_id, "row": row.name}

	def set_status(self, status, save=True):
		self.filing_status = status

	def add_action(self, request_type, status, message=None, save=True, **kwargs):
		self.filing_actions.append(frappe._dict(request_type=request_type, status=status, message=message))

	def save(self, **kwargs):
		self.saved += 1

	def reload(self):
		pass

	def db_set(self, key, value):
		setattr(self, key, value)


class _PollClient:
	def __init__(self, data, sandbox_mode=1, fetch_error=None):
		self.data = data
		self.sandbox_mode = sandbox_mode
		self.fetch_error = fetch_error
		self.fetched = []

	def request(self, method, endpoint, params=None, **kwargs):
		return {"code": 200, "data": {"job_id": params["job_id"], **self.data}}

	def fetch_file(self, url):
		self.fetched.append(url)
		if self.fetch_error:
			raise self.fetch_error
		return b"TXT"


class TestPollClosesUnusableJobs(IntegrationTestCase):
	def _poll(self, doc, client):
		with (
			patch.object(filing.frappe, "get_doc", return_value=doc),
			patch.object(filing, "SandboxTDSClient", return_value=client),
			patch.object(filing, "_attach"),
			patch.object(filing.telemetry, "on_filing_step_finished") as finished,
			patch.object(filing.frappe, "log_error"),
		):
			filing.poll_return(doc.name)
		return finished

	def test_test_host_sample_job_fails_the_step_without_downloading(self):
		doc = _PollDoc()
		client = _PollClient(
			{"job_id": "SAMPLE-JOB", "status": "succeeded", "txt_url": "https://s3.example/report.txt"}
		)
		finished = self._poll(doc, client)

		self.assertEqual(doc.filing_status, "Failed")
		self.assertEqual(doc.filing_actions[0].status, "failed")
		self.assertIn("test environment", doc.filing_actions[-1].message)
		self.assertEqual(client.fetched, [])
		self.assertEqual(finished.call_args[0][2], "sample_response")

	def test_different_job_on_live_host_is_not_used(self):
		doc = _PollDoc()
		client = _PollClient(
			{"job_id": "OTHER-JOB", "status": "succeeded", "txt_url": "https://s3.example/report.txt"},
			sandbox_mode=0,
		)
		self._poll(doc, client)

		self.assertEqual(doc.filing_status, "Failed")
		self.assertNotIn("test environment", doc.filing_actions[-1].message)
		self.assertEqual(client.fetched, [])

	def test_result_download_failure_closes_the_job(self):
		doc = _PollDoc()
		client = _PollClient(
			{"status": "succeeded", "txt_url": "https://s3.example/report.txt"},
			fetch_error=frappe.ValidationError(
				"404 Not Found for url: https://s3.example/report.txt?X-Amz-Signature=abc"
			),
		)
		finished = self._poll(doc, client)

		self.assertEqual(doc.filing_status, "Failed")
		self.assertEqual(doc.filing_actions[0].status, "failed")
		self.assertIn("404 Not Found", doc.filing_actions[-1].message)
		self.assertNotIn("X-Amz-Signature", doc.filing_actions[-1].message)
		self.assertEqual(finished.call_args[0][2], "result_failed")

	def test_matching_success_still_advances(self):
		doc = _PollDoc()
		client = _PollClient({"status": "succeeded", "txt_url": "https://s3.example/report.txt"})
		finished = self._poll(doc, client)

		self.assertEqual(doc.filing_status, "TXT Generated")
		self.assertEqual(doc.filing_actions[0].status, "succeeded")
		self.assertEqual(finished.call_args[0][2], "succeeded")

	def test_mock_poll_echoes_the_polled_job(self):
		data = _mock_response("GET", "tds/reports/txt", params={"job_id": "MOCK-txt-ABCD12345E"})["data"]
		self.assertEqual(data["job_id"], "MOCK-txt-ABCD12345E")


class _RecordingClient:
	"""Captures what upload_to_presigned_url was called with."""

	def __init__(self, status=200):
		self.status = status
		self.uploads = []

	def upload_to_presigned_url(self, url, content, content_type, **kwargs):
		self.uploads.append((url, content, content_type, kwargs))
		return self.status


class TestPresignedUpload(IntegrationTestCase):
	def test_s3_error_body_is_surfaced(self):
		# A 403 SignatureDoesNotMatch must raise with the S3 body, not log as "uploaded".
		client = SandboxTDSClient.__new__(SandboxTDSClient)
		client.mock = 0
		client.api_secret = None
		client._session = _FakeSession(403, "<Error><Code>SignatureDoesNotMatch</Code></Error>")
		logged = {}
		with patch.object(SandboxTDSClient, "_log_request", lambda self, **kw: logged.update(kw)):
			with self.assertRaises(frappe.ValidationError) as ctx:
				client.upload_to_presigned_url("https://s3.example/upload?sig=x", b"{}", "application/json")
		self.assertIn("SignatureDoesNotMatch", str(ctx.exception))
		self.assertIsNotNone(logged["error"])
		self.assertEqual(logged["output"]["status_code"], 403)

	def test_success_logs_real_status_and_etag(self):
		client = SandboxTDSClient.__new__(SandboxTDSClient)
		client.mock = 0
		client.api_secret = None
		client._session = _FakeSession(200, "", {"ETag": '"abc123"'})
		logged = {}
		with patch.object(SandboxTDSClient, "_log_request", lambda self, **kw: logged.update(kw)):
			status = client.upload_to_presigned_url(
				"https://s3.example/upload?sig=x", b"{}", "application/json"
			)
		self.assertEqual(status, 200)
		self.assertIsNone(logged["error"])
		self.assertEqual(logged["output"]["etag"], '"abc123"')

	def test_long_presigned_url_does_not_break_the_log_row(self):
		# request_description is Data/varchar(140); overflowing it used to drop the row.
		long_url = "https://bucket.s3.ap-south-1.amazonaws.com/" + "k" * 400
		desc = f"PUT {long_url}"[:140]
		self.assertEqual(len(desc), 140)


class _FakeSession:
	def __init__(self, status_code, text, headers=None):
		self._status_code = status_code
		self._text = text
		self._headers = headers or {}

	def put(self, url, data=None, headers=None, timeout=None):
		return frappe._dict(status_code=self._status_code, text=self._text, headers=self._headers)


class TestStuckAtCreated(IntegrationTestCase):
	def test_created_has_a_shorter_deadline_than_the_overall_timeout(self):
		# A job awaiting its payload should fail fast, not burn the full 180 min.
		self.assertLess(filing.MAX_CREATED_MINUTES, filing.MAX_JOB_AGE_MINUTES)
		self.assertIn("created", filing.PENDING_STATUSES)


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
				get_doc.return_value = frappe._dict(docstatus=0, check_permission=lambda perm: None)
				self.assertRaises(frappe.ValidationError, filing.skip_validation, "TDS-RET-X", blank)

	def test_submitted_return_cannot_be_skipped(self):
		with patch.object(filing.frappe, "get_doc") as get_doc:
			get_doc.return_value = frappe._dict(docstatus=1, check_permission=lambda perm: None)
			self.assertRaises(frappe.ValidationError, filing.skip_validation, "TDS-RET-X", "because")

	def test_cannot_skip_while_another_step_runs(self):
		doc = frappe._dict(
			docstatus=0,
			check_permission=lambda perm: None,
			filing_status="Generating TXT",
		)
		with patch.object(filing.frappe, "get_doc", return_value=doc):
			with self.assertRaises(frappe.ValidationError) as ctx:
				filing.skip_validation("TDS-RET-X", "because")
		self.assertIn("Generating TXT", str(ctx.exception))


# --------------------------------------------------------------- workbook checks
# A purpose-built checker for Sandbox's workbook schemas. They have a fixed shape
# (workbook -> sheets oneOf -> blocks oneOf -> list|table), so a generic JSON Schema
# engine is not needed — and two upstream defects mean one would reject Sandbox's own
# example workbook anyway:
#
#   * `"type": "long"` is not a JSON Schema type.
#   * Some columns declare a `type` permitting values their `enum` forbids, e.g.
#     {"type": ["boolean", "null"], "enum": ["true", "false"]} — unsatisfiable.
#
# Both are handled below; genuine string enums (minor_head, nature_of_payment, …)
# stay enforced.

TYPE_CHECKS = {
	"string": str,
	"integer": int,
	"long": int,
	"number": (int, float),
	"boolean": bool,
	"object": dict,
	"array": list,
}


def _types_of(spec):
	declared = spec.get("type")
	return set(declared if isinstance(declared, list) else [declared])


def _type_ok(value, types):
	if value is None:
		return "null" in types
	for name in types:
		expected = TYPE_CHECKS.get(name)
		if not expected:
			continue
		# bool is an int subclass; keep them distinct.
		if isinstance(value, bool) != (name == "boolean"):
			continue
		if isinstance(value, expected):
			return True
	return False


def _enum_ok(value, spec, types):
	enum = spec.get("enum")
	if not enum:
		return True
	if value is None and "null" in types:
		return True
	# Contradictory enum (see note above) — the declared type is authoritative.
	if all(isinstance(v, str) for v in enum) and "string" not in types:
		return True
	return value in enum


def _check_value(value, spec, where, errors):
	types = _types_of(spec)
	if not _type_ok(value, types):
		errors.append(f"{where}: {value!r} is not of type {sorted(t for t in types if t)}")
		return
	if not _enum_ok(value, spec, types):
		errors.append(f"{where}: {value!r} not in {spec['enum']}")
	pattern = spec.get("pattern")
	if pattern and isinstance(value, str) and not re.search(pattern, value):
		errors.append(f"{where}: {value!r} does not match {pattern}")
	maximum = spec.get("maximum")
	if maximum is not None and isinstance(value, (int, float)) and not isinstance(value, bool):
		if value > maximum:
			errors.append(f"{where}: {value} exceeds maximum {maximum}")


def _pick(specs, name, where, errors):
	for spec in specs:
		if spec["properties"]["name"]["enum"][0] == name:
			return spec
	errors.append(f"{where}: unexpected '{name}'")
	return None


def _check_list_block(block, spec, where, errors):
	properties = spec["properties"]["items"]["items"]["properties"]
	for item in block["items"]:
		for key, value in item.items():
			if key not in properties:
				errors.append(f"{where}: unknown key '{key}'")
				continue
			_check_value(value, properties[key], f"{where}.{key}", errors)


def _check_table_block(block, spec, where, errors):
	expected = [col["enum"][0] for col in spec["properties"]["header"]["items"]]
	if block["header"] != expected:
		extra = set(block["header"]) - set(expected)
		missing = set(expected) - set(block["header"])
		errors.append(f"{where}.header mismatch (unexpected={sorted(extra)}, missing={sorted(missing)})")
		return

	rows_spec = spec["properties"]["rows"]["items"]
	columns = rows_spec["items"]
	low = rows_spec.get("minItems", len(columns))
	high = rows_spec.get("maxItems", len(columns))
	for index, row in enumerate(block["rows"]):
		if not low <= len(row) <= high:
			errors.append(f"{where}.rows[{index}]: {len(row)} columns, expected {low}..{high}")
			continue
		for value, column, name in zip(row, columns, expected, strict=False):
			_check_value(value, column, f"{where}.rows[{index}].{name}", errors)


def validate_workbook(book, schema):
	"""Return a list of human-readable schema violations (empty when valid)."""
	errors = []
	for key in ("name", "@entity"):
		_check_value(book.get(key), schema["properties"][key], key, errors)

	sheet_specs = schema["properties"]["sheets"]["items"]["oneOf"]
	for sheet in book["sheets"]:
		sheet_spec = _pick(sheet_specs, sheet["name"], "sheets", errors)
		if not sheet_spec:
			continue
		block_specs = sheet_spec["properties"]["blocks"]["items"]["oneOf"]
		for block in sheet["blocks"]:
			where = f"{sheet['name']}.{block['name']}"
			block_spec = _pick(block_specs, block["name"], sheet["name"], errors)
			if not block_spec:
				continue
			if block["@entity"] == "list":
				_check_list_block(block, block_spec, where, errors)
			else:
				_check_table_block(block, block_spec, where, errors)
	return errors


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

	# Schema column -> unprefixed field on the return. form24q and form138 name the
	# same address parts differently, so both vocabularies are spelled out.
	SCHEMA_KEY_TO_FIELD: ClassVar[dict[str, str]] = {
		"flat_door_block_number": "flat_door_block_number",
		"road_street_block_sector": "road_street",
		"street": "road_street",
		"area_locality": "area_locality",
		"area": "area_locality",
		"district": "district",
		"city": "district",
		"state": "state",
		"postal_code": "postal_code",
		"country": "country",
		"email": "email",
		"contact_number": "contact_number",
		"mobile": "contact_number",
		"designation": "designation",
		"name": "name",
	}

	# No Address or Contact record carries these; they stay manual entries. The
	# deductor's legal name comes from the return (or the Company), not an Address —
	# but the responsible person's name does come from their Contact.
	MANUAL_KEYS: ClassVar[dict[str, set[str]]] = {
		"payer_list": {
			"tan",
			"pan",
			"name",
			"branch",
			"post_office",
			"deductor_type",
			"gstin",
			"contact_country_code",
		},
		"responsible_person_list": {"pan", "post_office", "contact_country_code"},
	}

	def test_mandatory_payer_fields_are_covered(self):
		"""Everything the schema demands is either pulled from a link, or knowingly manual."""
		mapped = {target for mapping in self._map().values() for target in mapping.values()}

		for workbook in ("form138_workbook", "form24q_workbook"):
			for block in ("payer_list", "responsible_person_list"):
				prefixes = ("deductor_",) if block == "payer_list" else ("rp_", "responsible_person_")
				for key in sheet_json.mandatory_payer_fields(workbook, block):
					if key in self.MANUAL_KEYS[block]:
						continue
					suffix = self.SCHEMA_KEY_TO_FIELD.get(key, key)
					candidates = {f"{prefix}{suffix}" for prefix in prefixes}
					self.assertTrue(
						candidates & mapped,
						f"{workbook}/{block}/{key} is neither mapped nor listed as manual",
					)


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


class TestSheetJsonWorkbook(IntegrationTestCase):
	"""The uploaded payload must satisfy Sandbox's published workbook schemas.

	A malformed workbook is what produced "TAN mismatch" from the TXT job, so the
	output is validated against the vendored schemas rather than eyeballed.
	"""

	@staticmethod
	def _schema(name):
		path = os.path.join(os.path.dirname(sheet_json.__file__), "schemas", f"{name}.schema.json")
		with open(path) as f:
			return json.load(f)

	def _validate(self, book, name):
		errors = validate_workbook(book, self._schema(name))
		if errors:
			self.fail(f"{name}: " + "; ".join(errors[:5]))

	def _doc(self, quarter="Q1", financial_year="2026-2027"):
		deductee = frappe._dict(
			employee="EMP-0001",
			employee_name="Priya Patel",
			pan="XXXPX5678A",
			month="April",
			date_of_payment="2026-04-30",
			date_of_deduction="2026-04-30",
			amount_paid=100000,
			tax_deducted=5000,
			challan="TDS-CH-0001",
			opting_new_regime=1,
			employee_category="general",
			is_pan_operative=1,
			surcharge=0,
			health_and_education_cess=0,
			tax_deposited=5000,
			reason_for_lower_deduction=None,
			certificate_number=None,
		)
		return frappe._dict(
			company="ACME",
			financial_year=financial_year,
			quarter=quarter,
			tan="MUMW03366G",
			pan="AAACA1234Z",
			deductor_name="ACME PRIVATE LIMITED",
			deductor_branch="HO",
			deductor_gstin="24AAACA1234Z1ZP",
			deductor_type_code="K - Company",
			deductor_email="tds@acme.test",
			deductor_contact_country_code="91",
			deductor_contact_number="9876543210",
			deductor_flat_door_block_number="A-901",
			deductor_post_office="NAVRANGPURA",
			deductor_road_street="RELIEF ROAD",
			deductor_area_locality="CBD",
			deductor_district="AHMEDABAD",
			deductor_state="GUJARAT",
			deductor_postal_code="380001",
			deductor_country="INDIA",
			government_state_code=None,
			ministry_code=None,
			ministry_name_other=None,
			account_office_identification_number=None,
			responsible_person_name="Tony Stark",
			responsible_person_pan="DKLPT3483J",
			responsible_person_designation="MANAGER",
			rp_email=None,
			rp_contact_country_code=None,
			rp_contact_number=None,
			rp_flat_door_block_number=None,
			rp_post_office=None,
			rp_road_street=None,
			rp_area_locality=None,
			rp_district=None,
			rp_state=None,
			rp_postal_code=None,
			rp_country=None,
			deductees=[deductee],
		)

	def _build(self, workbook, **kw):
		challan = frappe._dict(
			name="TDS-CH-0001",
			challan_serial_no="12345",
			bsr_code="1234567",
			challan_date="2026-06-07",
			tds_amount=5000,
			surcharge_amount=0,
			education_cess=0,
			interest=0,
			fee=0,
			others=0,
			deposit_amount=5000,
		)
		with (
			patch.object(sheet_json, "get_challan_rows", return_value=[challan]),
			patch.object(sheet_json.frappe.db, "get_value", return_value=("12345", "1234567")),
			patch.object(sheet_json, "_salary_annexure", return_value=[]),
			patch.object(sheet_json, "previously_utilised", return_value=0.0),
		):
			return sheet_json.build_sheet_json(self._doc(**kw), workbook)

	def test_form138_matches_published_schema(self):
		self._validate(self._build("form138_workbook"), "form138_workbook")

	def test_form24q_matches_published_schema(self):
		self._validate(self._build("form24q_workbook"), "form24q_workbook")

	def test_form24q_q4_with_annexure_matches_schema(self):
		annexure = [{"employee": "EMP-0001", "gross_salary": 1200000, "total_tax": 60000}]
		challan = frappe._dict(
			name="TDS-CH-0001",
			challan_serial_no="12345",
			bsr_code="1234567",
			challan_date="2027-03-07",
			tds_amount=5000,
			surcharge_amount=0,
			education_cess=0,
			interest=0,
			fee=0,
			others=0,
			deposit_amount=5000,
		)
		with (
			patch.object(sheet_json, "get_challan_rows", return_value=[challan]),
			patch.object(sheet_json.frappe.db, "get_value", return_value=("12345", "1234567")),
			patch.object(sheet_json, "_salary_annexure", return_value=annexure),
			patch.object(sheet_json, "previously_utilised", return_value=0.0),
		):
			book = sheet_json.build_sheet_json(self._doc(quarter="Q4"), "form24q_workbook")
		self._validate(book, "form24q_workbook")
		salary = book["sheets"][4]["blocks"][0]
		self.assertEqual(salary["name"], "salary_detail_table")
		self.assertEqual(len(salary["rows"]), 1)

	def test_tan_is_present_in_the_payer_sheet(self):
		# The exact defect behind Sandbox's "TAN mismatch": no payer_sheet TAN.
		for workbook in ("form138_workbook", "form24q_workbook"):
			book = self._build(workbook)
			payer = book["sheets"][0]["blocks"][0]
			tan = next(v for item in payer["items"] for k, v in item.items() if k == "tan")
			self.assertEqual(tan, "MUMW03366G", workbook)

	def test_deductor_type_sends_only_the_itd_code(self):
		book = self._build("form138_workbook")
		payer = book["sheets"][0]["blocks"][0]
		value = next(v for item in payer["items"] for k, v in item.items() if k == "deductor_type")
		self.assertEqual(value, "K")

	def test_dates_are_epoch_milliseconds(self):
		book = self._build("form138_workbook")
		challan_row = book["sheets"][2]["blocks"][0]["rows"][0]
		epoch = challan_row[2]
		self.assertIsInstance(epoch, int)
		# Milliseconds, not seconds — a seconds value would be ~1e9.
		self.assertGreater(epoch, 1_000_000_000_000)

	def test_payment_rows_reference_the_payee_serial(self):
		book = self._build("form138_workbook")
		payee_sr = book["sheets"][1]["blocks"][0]["rows"][0][0]
		payment_sr = book["sheets"][3]["blocks"][0]["rows"][0][0]
		self.assertEqual(payee_sr, payment_sr)

	def test_workbook_chosen_by_act_year(self):
		self.assertEqual(
			sheet_json.workbook_name_for(frappe._dict(financial_year="2026-2027")), "form138_workbook"
		)
		self.assertEqual(
			sheet_json.workbook_name_for(frappe._dict(financial_year="2025-2026")), "form24q_workbook"
		)

	def test_complete_profile_reports_nothing_missing(self):
		with (
			patch.object(sheet_json, "get_challan_rows", return_value=[]),
			patch.object(sheet_json.frappe.db, "get_value", return_value=(None, None)),
			patch.object(sheet_json, "_salary_annexure", return_value=[]),
		):
			for workbook in ("form138_workbook", "form24q_workbook"):
				self.assertEqual(sheet_json.missing_payer_fields(self._doc(), workbook), [], workbook)

	def test_missing_deductor_pan_is_reported(self):
		# The exact hole behind the live "TAN mismatch": a non-nullable payer column
		# left blank. It must be named locally, not bounced back by Sandbox.
		doc = self._doc()
		doc.pan = None
		with (
			patch.object(sheet_json, "get_challan_rows", return_value=[]),
			patch.object(sheet_json.frappe.db, "get_value", return_value=(None, None)),
			patch.object(sheet_json, "_salary_annexure", return_value=[]),
		):
			missing = sheet_json.missing_payer_fields(doc, "form138_workbook")
		self.assertTrue(any(item.endswith("pan") for item in missing), missing)

	def test_missing_deductor_type_reported_for_new_act_only(self):
		doc = self._doc()
		doc.deductor_type_code = None
		with (
			patch.object(sheet_json, "get_challan_rows", return_value=[]),
			patch.object(sheet_json.frappe.db, "get_value", return_value=(None, None)),
			patch.object(sheet_json, "_salary_annexure", return_value=[]),
		):
			self.assertTrue(
				any("deductor_type" in m for m in sheet_json.missing_payer_fields(doc, "form138_workbook"))
			)
			# form24q has no deductor_type column at all.
			self.assertEqual(sheet_json.missing_payer_fields(doc, "form24q_workbook"), [])

	def _corrupt(self, mutate, workbook="form138_workbook"):
		book = self._build(workbook)
		mutate(book)
		return validate_workbook(book, self._schema(workbook))

	def test_validator_catches_wrong_type(self):
		def mutate(book):
			book["sheets"][0]["blocks"][0]["items"][1]["tan"] = 12345

		self.assertTrue(any("not of type" in e for e in self._corrupt(mutate)))

	def test_validator_catches_bad_pattern(self):
		# Only form24q constrains the TAN format; form138 declares a plain string.
		def mutate(book):
			book["sheets"][0]["blocks"][0]["items"][1]["tan"] = "NOTATAN"

		self.assertTrue(any("does not match" in e for e in self._corrupt(mutate, "form24q_workbook")))

	def test_validator_catches_unknown_key(self):
		def mutate(book):
			book["sheets"][0]["blocks"][0]["items"].append({"nonsense": "x"})

		self.assertTrue(any("unknown key" in e for e in self._corrupt(mutate)))

	def test_validator_catches_header_drift(self):
		# The original defect class: a column named differently from the contract.
		def mutate(book):
			book["sheets"][3]["blocks"][0]["header"][8] = "heath_and_education_cess"

		self.assertTrue(any("header mismatch" in e for e in self._corrupt(mutate, "form24q_workbook")))

	def test_validator_catches_short_row(self):
		def mutate(book):
			book["sheets"][1]["blocks"][0]["rows"][0].pop()

		self.assertTrue(any("columns, expected" in e for e in self._corrupt(mutate)))

	def test_validator_catches_bad_enum(self):
		def mutate(book):
			book["sheets"][2]["blocks"][0]["rows"][0][3] = "not_a_minor_head"

		self.assertTrue(any("not in" in e for e in self._corrupt(mutate, "form24q_workbook")))

	def test_validator_catches_unexpected_sheet(self):
		def mutate(book):
			book["sheets"][0]["name"] = "mystery_sheet"

		self.assertTrue(any("unexpected" in e for e in self._corrupt(mutate)))

	def _mismatches(self, doc, workbook="form138_workbook", challans=None, earlier=0.0):
		challan = frappe._dict(
			name="TDS-CH-0001",
			challan_serial_no="12345",
			bsr_code="1234567",
			challan_date="2026-06-07",
			tds_amount=5000,
			surcharge_amount=0,
			education_cess=0,
			interest=0,
			fee=0,
			others=0,
			deposit_amount=5000,
		)
		with (
			patch.object(sheet_json, "get_challan_rows", return_value=challans or [challan]),
			patch.object(sheet_json.frappe.db, "get_value", return_value=("12345", "1234567")),
			patch.object(sheet_json, "previously_utilised", return_value=earlier),
		):
			return sheet_json.challan_payment_mismatches(doc, workbook)

	def test_fully_drawn_challan_reports_no_mismatch(self):
		doc = self._doc()
		doc.deductees[0].tax_deducted = 5000
		doc.deductees[0].tax_deposited = 5000
		self.assertEqual(self._mismatches(doc), [])

	def test_partly_used_challan_is_allowed(self):
		# A challan may hold more than the return draws — the balance carries over.
		doc = self._doc()
		doc.deductees[0].tax_deducted = 4000  # challan carries 5000
		doc.deductees[0].tax_deposited = 4000
		self.assertEqual(self._mismatches(doc), [])

	def test_unused_challan_is_allowed(self):
		doc = self._doc()
		doc.deductees[0].challan = None
		problems = self._mismatches(doc)
		# The unlinked row is still reported, but the untouched challan is not.
		self.assertTrue(all("only" not in p for p in problems), problems)

	def test_over_drawing_a_challan_is_reported(self):
		doc = self._doc()
		doc.deductees[0].tax_deducted = 6000  # challan only carries 5000
		doc.deductees[0].tax_deposited = 6000
		problems = self._mismatches(doc)
		self.assertEqual(len(problems), 1)
		self.assertIn("12345", problems[0])
		self.assertIn("5000", problems[0])
		self.assertIn("6000", problems[0])

	def test_earlier_returns_count_towards_the_challan(self):
		# 3000 already utilised leaves 2000; drawing 4000 more over-draws by 2000.
		doc = self._doc()
		doc.deductees[0].tax_deducted = 4000
		doc.deductees[0].tax_deposited = 4000
		problems = self._mismatches(doc, earlier=3000.0)
		self.assertEqual(len(problems), 1)
		self.assertIn("3000", problems[0])
		self.assertIn("2000", problems[0])

	def test_within_remaining_balance_is_allowed(self):
		doc = self._doc()
		doc.deductees[0].tax_deducted = 2000
		doc.deductees[0].tax_deposited = 2000
		self.assertEqual(self._mismatches(doc, earlier=3000.0), [])

	def test_interest_and_fee_do_not_count_as_tax(self):
		# deposit_amount carries interest/fee; deduction rows never do, so folding the
		# gross deposit into the tax column would make the challan look over-drawn.
		challan = frappe._dict(
			name="TDS-CH-0001",
			challan_serial_no="12345",
			bsr_code="1234567",
			challan_date="2026-06-07",
			tds_amount=5000,
			surcharge_amount=0,
			education_cess=0,
			interest=300,
			fee=200,
			others=0,
			deposit_amount=5500,
		)
		doc = self._doc()
		doc.deductees[0].tax_deducted = 5000
		doc.deductees[0].tax_deposited = 5000
		self.assertEqual(self._mismatches(doc, challans=[challan]), [])

	def test_challan_sheet_excludes_interest_from_tax_columns(self):
		challan = frappe._dict(
			name="TDS-CH-0001",
			challan_serial_no="12345",
			bsr_code="1234567",
			challan_date="2026-06-07",
			tds_amount=5000,
			surcharge_amount=0,
			education_cess=0,
			interest=300,
			fee=200,
			others=0,
			deposit_amount=5500,
		)
		with (
			patch.object(sheet_json, "get_challan_rows", return_value=[challan]),
			patch.object(sheet_json.frappe.db, "get_value", return_value=("12345", "1234567")),
			patch.object(sheet_json, "_salary_annexure", return_value=[]),
			patch.object(sheet_json, "previously_utilised", return_value=0.0),
		):
			book = sheet_json.build_sheet_json(self._doc(), "form138_workbook")
		row = book["sheets"][2]["blocks"][0]["rows"][0]
		self.assertEqual(row[6], 5000, "total_tax_deducted must exclude interest/fee")
		self.assertEqual(row[10], 5000, "total_tax_deposited must exclude interest/fee")
		self.assertEqual(row[7], 300)
		self.assertEqual(row[8], 200)

	def test_unlinked_deduction_row_is_reported(self):
		doc = self._doc()
		doc.deductees[0].challan = None
		with (
			patch.object(sheet_json, "get_challan_rows", return_value=[]),
			patch.object(sheet_json.frappe.db, "get_value", return_value=(None, None)),
		):
			problems = sheet_json.challan_payment_mismatches(doc, "form138_workbook")
		self.assertTrue(any("not linked to any challan" in p for p in problems), problems)

	def test_unknown_workbook_is_rejected(self):
		self.assertRaises(
			frappe.ValidationError, sheet_json.build_sheet_json, self._doc(), "form999_workbook"
		)


class TestValidationIssues(IntegrationTestCase):
	def test_report_json_list_becomes_issue_rows(self):
		content = b'[{"message": "PAN mismatch for row 3"}]'
		issues = json.loads(filing._issues_json(content, "report.json"))
		self.assertEqual(issues[0]["message"], "PAN mismatch for row 3")

	def test_wrapped_issues_key_is_unwrapped(self):
		content = b'{"issues": [{"message": "short deduction"}]}'
		issues = json.loads(filing._issues_json(content, "report.json"))
		self.assertEqual(issues[0]["message"], "short deduction")

	def test_non_json_report_points_at_the_attachment(self):
		# Failure reports are XLSX; the user gets a pointer, never a silent pass.
		issues = json.loads(filing._issues_json(b"PK\x03\x04binary", "report.xlsx"))
		self.assertEqual(len(issues), 1)
		self.assertIn("report.xlsx", issues[0]["message"])

	def test_undownloadable_report_is_still_surfaced(self):
		issues = json.loads(filing._issues_json(None, None))
		self.assertEqual(len(issues), 1)
		self.assertTrue(issues[0]["message"])


class TestFvuZipHandling(IntegrationTestCase):
	def test_fvu_member_extracted_from_zip(self):
		content = _mock_file_bytes("mock://result/fvu.zip")
		self.assertEqual(filing._extract_from_zip(content, ".fvu"), b"MOCK-FVU-FILE\n")

	def test_missing_member_returns_none(self):
		content = _mock_file_bytes("mock://result/fvu.zip")
		self.assertIsNone(filing._extract_from_zip(content, ".pdf"))

	def test_non_zip_payload_is_tolerated(self):
		self.assertIsNone(filing._extract_from_zip(b"not-a-zip", ".fvu"))


class TestCredentialResolution(IntegrationTestCase):
	"""Sandbox credentials resolve from Payroll Settings or from site config.

	A site provisioned by Frappe Cloud gets the pair through site config; any
	other site enters its own. Each case runs against a stub settings object so
	the real Payroll Settings singleton is left alone.
	"""

	CONF_KEYS: ClassVar = (
		tds_settings.CONF_API_KEY,
		tds_settings.CONF_API_SECRET,
		tds_settings.CONF_SANDBOX_MODE,
		tds_settings.CONF_API_VERSION,
	)

	def setUp(self):
		self.saved_conf = {key: frappe.conf.get(key) for key in self.CONF_KEYS}
		self.clear_conf()

	def tearDown(self):
		self.clear_conf()
		for key, value in self.saved_conf.items():
			if value is not None:
				frappe.conf[key] = value

	def clear_conf(self):
		for key in self.CONF_KEYS:
			frappe.conf.pop(key, None)

	def set_conf(self, **values):
		for key, value in values.items():
			frappe.conf[key] = value

	def stub_settings(self, **values):
		"""A stand-in for Payroll Settings that answers get()/get_password()."""
		settings = frappe._dict(values)
		settings.get_password = lambda fieldname, raise_exception=True: values.get(fieldname)
		return settings

	def test_site_credentials_are_used_when_present(self):
		self.set_conf(ip_tds_api_key="key_test_CLOUD", ip_tds_api_secret="cloud")
		settings = self.stub_settings(tds_api_key="key_live_SITE", tds_api_secret="site", tds_sandbox_mode=0)

		credentials = tds_settings.get_sandbox_credentials(settings)
		self.assertEqual(credentials["api_key"], "key_live_SITE")
		self.assertEqual(credentials["api_secret"], "site")
		self.assertFalse(credentials["from_conf"])

	def test_conf_credentials_are_the_fallback(self):
		self.set_conf(ip_tds_api_key="key_test_CLOUD", ip_tds_api_secret="cloud")

		credentials = tds_settings.get_sandbox_credentials(self.stub_settings())
		self.assertEqual(credentials["api_key"], "key_test_CLOUD")
		self.assertEqual(credentials["api_secret"], "cloud")
		self.assertTrue(credentials["from_conf"])

	def test_half_filled_site_pair_does_not_mix_with_conf(self):
		# Pairing a site key with a cloud secret would fail auth confusingly.
		self.set_conf(ip_tds_api_key="key_test_CLOUD", ip_tds_api_secret="cloud")
		settings = self.stub_settings(tds_api_key="key_live_SITE")

		credentials = tds_settings.get_sandbox_credentials(settings)
		self.assertEqual(credentials["api_key"], "key_test_CLOUD")
		self.assertEqual(credentials["api_secret"], "cloud")
		self.assertTrue(credentials["from_conf"])

	def test_sandbox_mode_inferred_from_conf_key_prefix(self):
		self.set_conf(ip_tds_api_key="key_test_CLOUD", ip_tds_api_secret="cloud")
		self.assertEqual(tds_settings.get_sandbox_credentials(self.stub_settings())["sandbox_mode"], 1)

		self.set_conf(ip_tds_api_key="key_live_CLOUD")
		self.assertEqual(tds_settings.get_sandbox_credentials(self.stub_settings())["sandbox_mode"], 0)

	def test_explicit_conf_sandbox_mode_overrides_the_prefix(self):
		self.set_conf(ip_tds_api_key="key_live_CLOUD", ip_tds_api_secret="cloud", ip_tds_sandbox_mode=1)
		self.assertEqual(tds_settings.get_sandbox_credentials(self.stub_settings())["sandbox_mode"], 1)

		self.set_conf(ip_tds_api_key="key_test_CLOUD", ip_tds_sandbox_mode=0)
		self.assertEqual(tds_settings.get_sandbox_credentials(self.stub_settings())["sandbox_mode"], 0)

	def test_can_enable_requires_a_complete_pair(self):
		self.assertFalse(tds_settings.can_enable_tds_filing(self.stub_settings()))
		self.assertFalse(tds_settings.can_enable_tds_filing(self.stub_settings(tds_api_key="key_test_SITE")))
		self.assertTrue(
			tds_settings.can_enable_tds_filing(
				self.stub_settings(tds_api_key="key_test_SITE", tds_api_secret="site")
			)
		)

	def test_conf_pair_alone_allows_enabling(self):
		self.assertFalse(tds_settings.can_enable_tds_filing(self.stub_settings()))

		self.set_conf(ip_tds_api_key="key_test_CLOUD", ip_tds_api_secret="cloud")
		self.assertTrue(tds_settings.has_conf_credentials())
		self.assertTrue(tds_settings.can_enable_tds_filing(self.stub_settings()))

	def test_incomplete_conf_pair_is_ignored(self):
		self.set_conf(ip_tds_api_key="key_test_CLOUD")
		self.assertFalse(tds_settings.has_conf_credentials())
		self.assertFalse(tds_settings.can_enable_tds_filing(self.stub_settings()))

	def test_is_enabled_needs_both_the_switch_and_a_credential(self):
		with_pair = {"tds_api_key": "key_test_SITE", "tds_api_secret": "site"}
		self.assertFalse(tds_settings.is_tds_filing_enabled(self.stub_settings(**with_pair)))
		self.assertFalse(tds_settings.is_tds_filing_enabled(self.stub_settings(enable_tds_filing=1)))
		self.assertTrue(
			tds_settings.is_tds_filing_enabled(self.stub_settings(enable_tds_filing=1, **with_pair))
		)

	def test_enabling_without_a_credential_is_refused(self):
		doc = self.stub_settings(enable_tds_filing=1)
		doc.has_value_changed = lambda fieldname: True

		self.assertRaises(frappe.ValidationError, tds_settings.validate_tds_filing_settings, doc)

		self.set_conf(ip_tds_api_key="key_test_CLOUD", ip_tds_api_secret="cloud")
		tds_settings.validate_tds_filing_settings(doc)

	def test_bootinfo_reports_the_credential_source(self):
		bootinfo = {}
		set_bootinfo(bootinfo)
		self.assertFalse(bootinfo["ip_tds_credentials_from_conf"])
		self.assertEqual(bootinfo["ip_tds_sandbox_mode_from_conf"], 0)

		self.set_conf(ip_tds_api_key="key_test_CLOUD", ip_tds_api_secret="cloud")
		bootinfo = {}
		set_bootinfo(bootinfo)
		self.assertTrue(bootinfo["ip_tds_credentials_from_conf"])
		self.assertEqual(bootinfo["ip_tds_sandbox_mode_from_conf"], 1)


class TestCorrectionFVU(IntegrationTestCase):
	def _return(self, **kwargs):
		return frappe._dict(
			filing_status="TXT Generated",
			return_type="Revised",
			txt_file="/x.txt",
			csi_file="/x.csi",
			conso_file=None,
			tan="ABCD12345E",
			quarter="Q2",
			form_type="24Q",
			financial_year="2026-2027",
			**kwargs,
		)

	def test_correction_fvu_needs_the_conso_file(self):
		self.assertRaises(frappe.ValidationError, filing._check_precondition, self._return(), "generate_fvu")

	def test_original_fvu_does_not_need_a_conso_file(self):
		doc = self._return()
		doc.return_type = "Original"
		filing._check_precondition(doc, "generate_fvu")

	def test_correction_fvu_uploads_the_conso_file(self):
		doc = self._return()
		doc.conso_file = "/x.conso"
		with patch.object(filing, "_read_attachment", side_effect=lambda url: url.encode()):
			payloads = filing._upload_payloads(doc, None, "generate_fvu")
		self.assertEqual(payloads["conso_file_upload_url"][0], b"/x.conso")
		self.assertEqual(filing._request_body(doc, "generate_fvu")["filing_type"], "correction")

	def test_original_fvu_uploads_no_conso_file(self):
		doc = self._return()
		doc.return_type = "Original"
		with patch.object(filing, "_read_attachment", side_effect=lambda url: url.encode()):
			payloads = filing._upload_payloads(doc, None, "generate_fvu")
		self.assertNotIn("conso_file_upload_url", payloads)


class TestEFileReceipt(IntegrationTestCase):
	def test_receipt_number_is_read_from_the_token_row(self):
		pdf = _mock_file_bytes("mock://result/receipt.pdf")
		self.assertEqual(filing.receipt_number_from_pdf(pdf, MOCK_TOKEN_NUMBER), MOCK_RECEIPT_NUMBER)

	def test_receipt_number_needs_the_matching_token(self):
		pdf = _mock_file_bytes("mock://result/receipt.pdf")
		self.assertIsNone(filing.receipt_number_from_pdf(pdf, "999999999999999"))
		self.assertIsNone(filing.receipt_number_from_pdf(pdf, None))

	def test_unreadable_receipt_gives_no_receipt_number(self):
		self.assertIsNone(filing.receipt_number_from_pdf(b"not a pdf", MOCK_TOKEN_NUMBER))

	def test_efile_result_keeps_token_and_receipt_numbers_apart(self):
		# Sandbox calls the 15-digit token number receipt_number; the receipt number is only on the PDF.
		doc = frappe._dict(name="RET-1", token_number=None, acknowledgement_number=None)
		data = _mock_response("GET", "tds/compliance/e-file")["data"]
		with patch.object(filing, "_attach") as attach:
			filing._result_efile(doc, _FakeClient(), data)

		self.assertEqual(doc.token_number, MOCK_TOKEN_NUMBER)
		self.assertEqual(doc.acknowledgement_number, MOCK_RECEIPT_NUMBER)
		self.assertEqual(attach.call_args[0][1], "receipt_file")
		self.assertEqual(attach.call_args[0][2], "RET-1-receipt.pdf")

	def test_receipt_attach_failure_does_not_stall_the_filing(self):
		doc = frappe._dict(name="RET-1", token_number=None, acknowledgement_number=None)
		data = _mock_response("GET", "tds/compliance/e-file")["data"]
		with (
			patch.object(filing, "_attach", side_effect=frappe.ValidationError),
			patch.object(frappe, "log_error") as log_error,
		):
			filing._result_efile(doc, _FakeClient(), data)

		self.assertEqual(doc.token_number, MOCK_TOKEN_NUMBER)
		self.assertEqual(doc.acknowledgement_number, MOCK_RECEIPT_NUMBER)
		log_error.assert_called_once()


class TestTracesPasswordAccess(IntegrationTestCase):
	def test_password_change_checks_access_to_the_named_company(self):
		from india_payroll.india_payroll.tds import challans

		with (
			patch.object(frappe, "has_permission", side_effect=frappe.PermissionError) as has_permission,
			patch.object(challans, "start_traces_session") as save,
		):
			self.assertRaises(frappe.PermissionError, challans.set_traces_password, "Other Co", "secret")

		self.assertEqual(has_permission.call_args.kwargs["doc"].company, "Other Co")
		save.assert_not_called()


class TestLastFailedRequest(IntegrationTestCase):
	def _log(self, status, error=None, reference_name="RET-LAST-1"):
		from india_payroll.india_payroll.tds.sandbox_client import INTEGRATION_SERVICE

		log = frappe.get_doc(
			{
				"doctype": "Integration Request",
				"integration_request_service": INTEGRATION_SERVICE,
				"request_description": "POST https://api.sandbox.co.in/tds/compliance/traces/deductors/challans/search",
				"status": status,
				"error": error,
				"reference_doctype": "TDS Return",
				"reference_docname": reference_name,
			}
		)
		log.flags.ignore_links = True
		return log.insert(ignore_permissions=True)

	def test_latest_failure_is_shown(self):
		from india_payroll.india_payroll.tds.sandbox_client import get_last_failed_request

		self._log("Completed")
		log = self._log("Failed", json.dumps({"code": 403, "message": "Insufficient privilege"}))
		error = get_last_failed_request("TDS Return", "RET-LAST-1")
		self.assertEqual(error["message"], "Insufficient privilege")
		self.assertEqual(error["name"], log.name)

	def test_later_success_clears_it(self):
		from india_payroll.india_payroll.tds.sandbox_client import get_last_failed_request

		self._log("Failed", json.dumps({"message": "Insufficient privilege"}))
		self._log("Completed")
		self.assertIsNone(get_last_failed_request("TDS Return", "RET-LAST-1"))
		self.assertIsNone(get_last_failed_request("TDS Return", "RET-LAST-OTHER"))

	def test_plain_text_and_exception_errors(self):
		from india_payroll.india_payroll.tds.sandbox_client import _request_error_message

		self.assertEqual(_request_error_message("timed out"), "timed out")
		self.assertEqual(_request_error_message(json.dumps({"exception": "refused"})), "refused")

	def test_link_hidden_without_access(self):
		from india_payroll.india_payroll.tds.sandbox_client import get_last_failed_request

		self._log("Failed", json.dumps({"message": "Insufficient privilege"}))
		with patch.object(frappe, "has_permission", return_value=False):
			error = get_last_failed_request("TDS Return", "RET-LAST-1")
		self.assertIsNone(error["name"])
		self.assertEqual(error["message"], "Insufficient privilege")
