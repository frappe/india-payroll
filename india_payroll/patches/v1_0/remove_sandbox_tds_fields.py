import frappe

DOCTYPE = "Payroll Settings"
PASSWORD_FIELDS = ("tds_api_key", "tds_api_secret", "tds_access_token")
FIELDS = (
	*PASSWORD_FIELDS,
	"tds_sandbox_mode",
	"tds_credentials_managed_notice",
	"tds_api_version",
	"india_payroll_tds_cb",
	"tds_token_expiry",
)


def execute():
	"""Drop the Sandbox API fields from Payroll Settings, with the values stored in them.

	TDS filing uses the API key in the site config, so these fields are no longer read.
	That includes the site's own Sandbox API key and secret, which are deleted here.
	"""
	for fieldname in FIELDS:
		# Also removes the field's Property Setters.
		frappe.delete_doc_if_exists("Custom Field", f"{DOCTYPE}-{fieldname}")

	frappe.db.delete("Singles", {"doctype": DOCTYPE, "field": ("in", FIELDS)})
	frappe.db.delete("__Auth", {"doctype": DOCTYPE, "name": DOCTYPE, "fieldname": ("in", PASSWORD_FIELDS)})

	# It used to show only once there were credentials.
	if frappe.db.exists("Custom Field", f"{DOCTYPE}-enable_tds_filing"):
		frappe.db.set_value("Custom Field", f"{DOCTYPE}-enable_tds_filing", "depends_on", None)

	frappe.clear_cache(doctype=DOCTYPE)
