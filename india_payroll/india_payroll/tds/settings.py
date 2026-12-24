"""TDS configuration: the API key and doc_event hooks.

The key comes from site config, so there is nothing to enter on Payroll Settings.
Deductor details live on Company, an ERPNext doctype extended via custom fields, so
the behavior is attached through hooks rather than a controller.
"""

import frappe
from frappe import _

from india_payroll.india_payroll.tds.validators import is_valid_pan, is_valid_tan

CONF_API_KEY = "ic_api_secret"


def get_api_key() -> str | None:
	return frappe.conf.get(CONF_API_KEY)


def throw_missing_api_key() -> None:
	frappe.throw(
		_("TDS Return Filing needs an API key, and this site has none. Set {0} in the site config.").format(
			CONF_API_KEY
		),
		title=_("API Key Missing"),
	)


def validate_tds_filing_settings(doc, method=None):
	"""Refuse to enable TDS filing without an API key to file with."""
	if not doc.get("enable_tds_filing") or not doc.has_value_changed("enable_tds_filing"):
		return

	if not get_api_key():
		throw_missing_api_key()


def validate_deductor_details(doc, method=None):
	"""Validate TAN and responsible-person PAN format on Company, if provided."""
	if doc.get("tan"):
		doc.tan = doc.tan.strip().upper()
		if not is_valid_tan(doc.tan):
			frappe.throw(_("TAN '{0}' is not a valid TAN (expected format AAAA99999A).").format(doc.tan))

	if doc.get("responsible_person_pan"):
		doc.responsible_person_pan = doc.responsible_person_pan.strip().upper()
		if not is_valid_pan(doc.responsible_person_pan):
			frappe.throw(
				_("Responsible Person PAN '{0}' is not a valid PAN (expected format AAAAA9999A).").format(
					doc.responsible_person_pan
				)
			)
