// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

// Statuses at or past which validation is no longer outstanding.
const VALIDATION_SETTLED = [
	"Validated",
	"Validation Skipped",
	"TXT Generated",
	"FVU Generated",
	"Filed",
	"Accepted",
];

// Link field -> {field on Address/Contact: field on this return}. Kept in step with
// ADDRESS_AND_CONTACT_MAP in tds_return.py, which fills the same gaps on save.
const ADDRESS_AND_CONTACT_MAP = {
	deductor_address: {
		address_line1: "deductor_flat_door_block_number",
		address_line2: "deductor_road_street",
		county: "deductor_area_locality",
		city: "deductor_district",
		state: "deductor_state",
		pincode: "deductor_postal_code",
		country: "deductor_country",
	},
	deductor_contact: {
		email_id: "deductor_email",
		mobile_no: "deductor_contact_number",
	},
	responsible_person_contact: {
		full_name: "responsible_person_name",
		designation: "responsible_person_designation",
		email_id: "rp_email",
		mobile_no: "rp_contact_number",
	},
	rp_address: {
		address_line1: "rp_flat_door_block_number",
		address_line2: "rp_road_street",
		county: "rp_area_locality",
		city: "rp_district",
		state: "rp_state",
		pincode: "rp_postal_code",
		country: "rp_country",
	},
};

function pull_linked_details(frm, link_field) {
	const source = frm.doc[link_field];
	const mapping = ADDRESS_AND_CONTACT_MAP[link_field];
	if (!source || !mapping) return;

	const doctype = link_field.includes("address") ? "Address" : "Contact";
	frappe.db.get_doc(doctype, source).then((record) => {
		// Selecting a record replaces what it covers; fields it cannot supply
		// (post office, PAN, deductor type) are left untouched.
		Object.entries(mapping).forEach(([from, to]) => {
			frm.set_value(to, record[from] || "");
		});
	});
}

function company_link_query(frm, doctype) {
	const method =
		doctype === "Address"
			? "frappe.contacts.doctype.address.address.address_query"
			: "frappe.contacts.doctype.contact.contact.contact_query";
	return {
		query: method,
		filters: { link_doctype: "Company", link_name: frm.doc.company },
	};
}

frappe.ui.form.on("TDS Return", {
	setup(frm) {
		frm.set_query("deductor_address", () => company_link_query(frm, "Address"));
		frm.set_query("rp_address", () => company_link_query(frm, "Address"));
		frm.set_query("deductor_contact", () => company_link_query(frm, "Contact"));
		frm.set_query("responsible_person_contact", () => company_link_query(frm, "Contact"));
	},

	deductor_address(frm) {
		pull_linked_details(frm, "deductor_address");
	},

	deductor_contact(frm) {
		pull_linked_details(frm, "deductor_contact");
	},

	responsible_person_contact(frm) {
		pull_linked_details(frm, "responsible_person_contact");
	},

	rp_address(frm) {
		pull_linked_details(frm, "rp_address");
	},

	refresh(frm) {
		if (frm.is_new()) return;

		const status = frm.doc.filing_status || "Draft";

		if (frm.doc.docstatus === 0) {
			frm.add_custom_button(__("Fetch from Payroll"), () => {
				frappe.dom.freeze(__("Fetching salary TDS for the quarter..."));
				frm.call("fetch_from_payroll")
					.then((r) => {
						frappe.dom.unfreeze();
						frm.reload_doc();
						frappe.show_alert({
							message: __("Loaded {0} deductee rows.", [r.message.deductee_rows]),
							indicator: "green",
						});
					})
					.catch(() => frappe.dom.unfreeze());
			});

			const unsupported = frm.doc.__onload && frm.doc.__onload.unsupported_reason;
			if (unsupported) {
				frm.dashboard.add_comment(unsupported, "yellow", true);
			} else {
				add_filing_buttons(frm);
			}

			if (!frm.doc.csi_file) {
				frm.add_custom_button(
					__("Fetch CSI"),
					() => prompt_csi_otp(frm),
					__("File Return")
				);
			}

			frm.add_custom_button(
				__("Check Challans on TRACES"),
				() => check_challans_on_traces(frm),
				__("File Return")
			);

			if (!unsupported && !VALIDATION_SETTLED.includes(status)) {
				frm.add_custom_button(
					__("Skip Validation"),
					() => prompt_skip_validation(frm),
					__("File Return")
				);
			}
		}

		if (["Filed", "Accepted"].includes(status) && frm.doc.quarter === "Q4") {
			frm.add_custom_button(__("Create Form 16"), () => {
				frappe.call({
					method: "india_payroll.india_payroll.tds.form16.create_forms_for_return",
					args: { return_name: frm.doc.name },
					freeze: true,
					freeze_message: __("Creating Form 16 records..."),
					callback: (r) => {
						frappe.show_alert({
							message: __("Created {0} Form 16 record(s).", [r.message]),
							indicator: "green",
						});
					},
				});
			});
		}

		frm.dashboard.add_indicator(
			__("Status: {0}", [status]),
			status === "Filed" || status === "Accepted"
				? "green"
				: status === "Failed"
				? "red"
				: "orange"
		);

		render_api_error(frm);
		render_validation_issues(frm);
	},
});

function add_filing_buttons(frm) {
	const step = (label, action) => frm.add_custom_button(label, action, __("File Return"));
	const run = (method) => () => frm.call(method).then(() => frm.reload_doc());

	step(__("1. Validate"), run("validate_return"));
	step(__("2. Generate TXT"), run("generate_txt"));
	step(__("3. Generate FVU"), run("generate_fvu"));
	step(__("4. E-File"), () => e_file(frm));
}

// The portal sends an OTP before it gives the CSI file, so the download runs in two
// user-driven steps rather than inside the filing job.
function prompt_csi_otp(frm) {
	frappe.prompt(
		[
			{
				fieldname: "mobile_number",
				fieldtype: "Data",
				label: __("Mobile Number"),
				default: frm.doc.csi_mobile_number,
				reqd: 1,
				description: __("The e-filing portal sends the OTP to this number."),
			},
			{
				fieldname: "reason",
				fieldtype: "Small Text",
				label: __("Reason"),
				default: __("CSI file for the {0} {1} TDS return", [
					frm.doc.quarter,
					frm.doc.financial_year,
				]),
				reqd: 1,
				description: __("At least 20 characters."),
			},
		],
		(values) => {
			frm.call("request_csi_otp", values).then(() => prompt_csi_code(frm));
		},
		__("Fetch CSI File"),
		__("Send OTP")
	);
}

function prompt_csi_code(frm, description) {
	frappe.prompt(
		[{ fieldname: "otp", fieldtype: "Data", label: __("OTP"), reqd: 1, description }],
		(values) => {
			frm.call({
				method: "submit_csi_otp",
				doc: frm.doc,
				args: values,
				freeze: true,
				freeze_message: __("Downloading the CSI file..."),
			}).then((r) => {
				const { csi_file, message, attempts_left } = r.message;
				if (csi_file) {
					frm.reload_doc();
					frappe.show_alert({ message: __("CSI file attached."), indicator: "green" });
				} else if (attempts_left) {
					prompt_csi_code(frm, with_attempts(message, attempts_left));
				} else {
					frappe.msgprint({ message, title: __("Fetch CSI File"), indicator: "red" });
				}
			});
		},
		__("Enter the OTP"),
		__("Download CSI")
	);
}

function with_attempts(message, attempts_left) {
	return `${frappe.utils.escape_html(message || "")} ${__("Attempts left: {0}", [
		attempts_left,
	])}`;
}

const EFILE_POLL_SECONDS = 4;
const EFILE_MAX_POLLS = 45;
const EFILE_METHODS = {
	aadhaar_otp: __("Send an OTP to the mobile linked with Aadhaar"),
	bank_evc: __("Send an EVC to the mobile of the bank account"),
	demat_evc: __("Send an EVC to the mobile of the demat account"),
	aadhaar_otp_existing: __("Use an Aadhaar OTP received earlier"),
	evc_existing: __("Use an EVC received earlier"),
};

function efile_call(frm, method, args, freeze_message) {
	return frappe
		.call({
			method: `india_payroll.india_payroll.tds.efile.${method}`,
			args: { return_name: frm.doc.name, ...args },
			freeze: true,
			freeze_message,
		})
		.then((r) => r.message);
}

function e_file(frm) {
	if (frm.doc.filing_status === "Filing") {
		efile_call(frm, "get_status").then((job) => show_efile_job(frm, job));
	} else if (is_filing_unconfirmed(frm)) {
		prompt_unconfirmed_filing(frm);
	} else {
		prompt_efile_password(frm);
	}
}

function prompt_efile_password(frm, args = {}) {
	frappe.prompt(
		[
			{
				fieldname: "note",
				fieldtype: "HTML",
				options: `<p class="text-muted">${__(
					"Do not log in to the e-filing portal with this TAN until the filing is done: it would end the filing. The TAN's principal contact gets a code, so have them ready."
				)}</p>`,
			},
			{
				fieldname: "password",
				fieldtype: "Password",
				label: __("E-Filing Portal Password for {0}", [frm.doc.tan]),
				reqd: 1,
				description: __("Used for this login only. It is not saved."),
			},
		],
		({ password }) =>
			efile_call(frm, "start", { ...args, password }, __("Starting...")).then((job) =>
				frm.reload_doc().then(() => show_efile_job(frm, job))
			),
		__("E-File Return"),
		__("Log In")
	);
}

// Shows whatever the job needs from the person next, until it ends.
function show_efile_job(frm, job, polls = 0) {
	const error = job.error || {};

	if (job.status === "ready") {
		prompt_efile_method(frm, job);
	} else if (job.status === "awaiting_code") {
		prompt_efile_code(frm, job);
	} else if (job.status === "succeeded") {
		frm.reload_doc();
		frappe.msgprint({
			message: __(
				"Filed. The token number is {0}. Download the receipt from the portal and attach it here.",
				[job.acknowledgement_number]
			),
			title: __("E-File Return"),
			indicator: "green",
		});
	} else if (error.code === "session_active") {
		frm.reload_doc().then(() =>
			frappe.confirm(
				__(
					"Someone is logged in to the portal with this TAN. End their session and continue?"
				),
				() => prompt_efile_password(frm, { end_other_session: 1 })
			)
		);
	} else if (["failed", "closed"].includes(job.status)) {
		frm.reload_doc().then(() => {
			if (is_filing_unconfirmed(frm)) {
				prompt_unconfirmed_filing(frm);
			} else if (error.message && error.code !== "cancelled") {
				frappe.msgprint({
					message: frappe.utils.escape_html(error.message),
					title: __("E-File Return"),
					indicator: "red",
				});
			}
		});
	} else if (polls < EFILE_MAX_POLLS) {
		frappe.dom.freeze(__("Working on the e-filing portal. This can take a minute."));
		setTimeout(() => {
			frappe.dom.unfreeze();
			efile_call(frm, "get_status").then((next) => show_efile_job(frm, next, polls + 1));
		}, EFILE_POLL_SECONDS * 1000);
	} else {
		frm.reload_doc();
		frappe.msgprint(
			__("The portal is slow. Press E-File again in a few minutes to continue.")
		);
	}
}

function efile_dialog(frm, { title, fields, label, action }) {
	const dialog = new frappe.ui.Dialog({
		title,
		fields,
		primary_action_label: label,
		primary_action(values) {
			dialog.hide();
			action(values);
		},
		secondary_action_label: __("Cancel Filing"),
		secondary_action() {
			dialog.hide();
			efile_call(frm, "cancel").then((job) => show_efile_job(frm, job));
		},
	});
	dialog.show();
	return dialog;
}

function efile_message(job) {
	const message = job.message || (job.error && job.error.message);
	return {
		fieldtype: "HTML",
		fieldname: "message",
		options: message
			? `<div class="alert alert-warning">${frappe.utils.escape_html(message)}</div>`
			: "",
	};
}

function prompt_efile_method(frm, job) {
	efile_dialog(frm, {
		title: __("Verify the Filing"),
		label: __("Continue"),
		fields: [
			efile_message(job),
			{
				fieldname: "method",
				fieldtype: "Select",
				label: __("How will the principal contact verify it?"),
				options: (job.available_methods || []).map((value) => ({
					value,
					label: EFILE_METHODS[value] || value,
				})),
				reqd: 1,
			},
		],
		action: ({ method }) =>
			efile_call(frm, "send_code", { method })
				.then((next) => show_efile_job(frm, next))
				.catch(() => prompt_efile_method(frm, job)),
	});
}

function prompt_efile_code(frm, job) {
	const description = [
		job.masked_mobile && __("Sent to {0}.", [frappe.utils.escape_html(job.masked_mobile)]),
		job.attempts_left && __("Attempts left: {0}", [job.attempts_left]),
	];
	const dialog = efile_dialog(frm, {
		title: __("File the Return"),
		label: __("File Return"),
		fields: [
			efile_message(job),
			{
				fieldname: "code",
				fieldtype: "Data",
				label: __("Code"),
				reqd: 1,
				description: description.filter(Boolean).join(" "),
			},
		],
		action: ({ code }) =>
			efile_call(frm, "verify", { code }, __("Filing the return..."))
				.then((next) => show_efile_job(frm, next))
				// The answer was lost, not the filing: ask what became of it.
				.catch(() =>
					efile_call(frm, "get_status").then((next) => show_efile_job(frm, next))
				),
	});

	if (job.method && !job.method.endsWith("_existing")) {
		dialog.add_custom_action(__("Send Another Code"), () => {
			dialog.hide();
			efile_call(frm, "send_code", { method: job.method })
				.then((next) => show_efile_job(frm, next))
				.catch(() => prompt_efile_code(frm, job));
		});
	}
}

function is_filing_unconfirmed(frm) {
	return frm.doc.__onload && frm.doc.__onload.filing_unconfirmed;
}

// The last attempt may have filed the return. Only the portal can tell, so ask the person.
function prompt_unconfirmed_filing(frm) {
	const dialog = new frappe.ui.Dialog({
		title: __("Was This Return Filed?"),
		fields: [
			{
				fieldname: "note",
				fieldtype: "HTML",
				options: `<p>${__(
					"The portal did not confirm the last attempt. Look for this return in the filed forms on the e-filing portal. If it is there, enter its details here. File again only if it is not."
				)}</p>`,
			},
			{ fieldname: "token_number", fieldtype: "Data", label: __("Token Number"), reqd: 1 },
			{ fieldname: "filing_date", fieldtype: "Datetime", label: __("Filing Date"), reqd: 1 },
		],
		primary_action_label: __("It Is Filed"),
		primary_action(values) {
			efile_call(frm, "record_filing", values).then(() => {
				dialog.hide();
				frm.reload_doc();
			});
		},
		secondary_action_label: __("It Is Not There, File Again"),
		secondary_action() {
			dialog.hide();
			prompt_efile_password(frm, { confirmed_not_filed: 1 });
		},
	});
	dialog.show();
}

function check_challans_on_traces(frm) {
	window.india_payroll.tds
		.with_traces_credentials(frm.doc.company, () =>
			frm
				.call({
					method: "check_challans_on_traces",
					doc: frm.doc,
					freeze: true,
					freeze_message: __("Searching TRACES for this quarter's challans..."),
				})
				.then((r) => r.message)
		)
		.then((result) => result && show_traces_result(frm, result));
}

function show_traces_result(frm, result) {
	const fmt = (value) => format_currency(value, "INR");
	const tds_types = {
		Salary: __("Salary"),
		Hybrid: __("Hybrid"),
		"Non-salary": __("Non-salary"),
	};
	const recorded_rows = result.recorded
		.map((c) => {
			const missing = c.traces_status === "Not Found";
			const differs = !missing && Math.abs(c.traces_amount - c.amount) > 1;
			const color = missing ? "red" : differs ? "orange" : "green";
			return `<tr>
				<td><a href="/app/tds-challan/${encodeURIComponent(c.name)}">${frappe.utils.escape_html(
				c.name
			)}</a></td>
				<td>${frappe.datetime.str_to_user(c.deposit_date)}</td>
				<td>${frappe.utils.escape_html(c.bsr_code)} / ${frappe.utils.escape_html(c.challan_serial)}</td>
				<td class="text-right">${fmt(c.amount)}</td>
				<td><span class="indicator-pill ${color}">${frappe.utils.escape_html(
				differs ? __("Amount on TRACES {0}", [fmt(c.traces_amount)]) : c.traces_status
			)}</span></td>
			</tr>`;
		})
		.join("");

	const fields = [
		{
			fieldtype: "HTML",
			fieldname: "recorded",
			options: result.recorded.length
				? `<p class="text-muted">${__("Challans recorded for this quarter")}</p>
				<table class="table table-bordered table-sm">
					<thead><tr><th>${__("Challan")}</th><th>${__("Deposit Date")}</th><th>${__(
						"BSR / Serial"
				  )}</th><th class="text-right">${__("Amount")}</th><th>${__(
						"TRACES"
				  )}</th></tr></thead>
					<tbody>${recorded_rows}</tbody>
				</table>`
				: `<p class="text-muted">${__(
						"No challans are recorded for this quarter yet."
				  )}</p>`,
		},
	];

	if (result.unrecorded.length) {
		fields.push(
			{
				fieldtype: "HTML",
				fieldname: "unrecorded_help",
				options: `<p class="text-muted">${__(
					"On TRACES but not recorded here. Select the ones that belong to this return to create draft challans. Salary TDS challans are listed first, then Hybrid ones that pay both salary and non-salary TDS, which this return needs too. Non-salary TDS challans belong to other forms, such as 26Q."
				)}</p>`,
			},
			{
				fieldtype: "Table",
				fieldname: "unrecorded",
				cannot_add_rows: true,
				cannot_delete_rows: true,
				in_place_edit: true,
				data: result.unrecorded.map((c) => ({ ...c, tds_type: tds_types[c.tds_type] })),
				fields: [
					{
						fieldname: "deposit_date",
						fieldtype: "Date",
						label: __("Deposit Date"),
						in_list_view: 1,
						columns: 2,
						read_only: 1,
					},
					{
						fieldname: "bsr_code",
						fieldtype: "Data",
						label: __("BSR Code"),
						in_list_view: 1,
						columns: 1,
						read_only: 1,
					},
					{
						fieldname: "challan_serial",
						fieldtype: "Data",
						label: __("Serial"),
						in_list_view: 1,
						columns: 1,
						read_only: 1,
					},
					{
						fieldname: "amount",
						fieldtype: "Currency",
						label: __("Amount"),
						in_list_view: 1,
						columns: 2,
						read_only: 1,
					},
					{
						fieldname: "tds_type",
						fieldtype: "Data",
						label: __("TDS Type"),
						in_list_view: 1,
						columns: 2,
						read_only: 1,
					},
					{
						fieldname: "section",
						fieldtype: "Data",
						label: __("Section"),
						in_list_view: 1,
						columns: 2,
						read_only: 1,
					},
					{ fieldname: "cin", fieldtype: "Data", label: __("CIN"), read_only: 1 },
					{ fieldname: "status", fieldtype: "Data", label: __("Status"), read_only: 1 },
					{
						fieldname: "minor_head",
						fieldtype: "Data",
						label: __("Minor Head"),
						read_only: 1,
					},
				],
			}
		);
	}

	const dialog = new frappe.ui.Dialog({
		title: __("Challans on TRACES"),
		size: "large",
		fields,
		primary_action_label: result.unrecorded.length ? __("Create Draft Challans") : __("Close"),
		primary_action() {
			if (!result.unrecorded.length) return dialog.hide();

			const selected = dialog.fields_dict.unrecorded.grid.get_selected_children();
			if (!selected.length) {
				frappe.msgprint(__("Select the challans to create."));
				return;
			}
			frm.call({
				method: "import_traces_challans",
				doc: frm.doc,
				args: {
					challans: selected.map((c) => ({
						bsr_code: c.bsr_code,
						challan_serial: c.challan_serial,
						deposit_date: c.deposit_date,
					})),
				},
				freeze: true,
			}).then((r) => {
				dialog.hide();
				frappe.msgprint(
					__("Created draft challans {0}. Review and submit them.", [
						(r.message || [])
							.map((name) => frappe.utils.get_form_link("TDS Challan", name, true))
							.join(", "),
					])
				);
			});
		},
	});
	dialog.show();
}

function prompt_skip_validation(frm) {
	frappe.prompt(
		[
			{
				fieldname: "warning",
				fieldtype: "HTML",
				options: `<div class="alert alert-warning">${__(
					"This skips the potential-notice check only. Reconciliation and PAN checks still run, but the return will be filed without screening it for issues that could trigger a notice. The reason below is recorded on the return."
				)}</div>`,
			},
			{
				fieldname: "reason",
				fieldtype: "Small Text",
				label: __("Reason for skipping"),
				reqd: 1,
			},
		],
		(values) => {
			frm.call("skip_validation", { reason: values.reason }).then(() => {
				frm.reload_doc();
				frappe.show_alert({
					message: __("Validation skipped. You can now generate the TXT."),
					indicator: "orange",
				});
			});
		},
		__("Skip Validation"),
		__("Skip Validation")
	);
}

function render_api_error(frm) {
	const error = frm.doc.__onload && frm.doc.__onload.api_error;
	if (!error) return;

	const link = error.name
		? ` ${frappe.utils.get_form_link(
				"Integration Request",
				error.name,
				true,
				__("View request")
		  )}`
		: "";
	frm.dashboard.add_comment(
		`<b>${__(
			"Last API call failed"
		)}</b> <span class="text-muted">(${frappe.datetime.prettyDate(
			error.creation
		)})</span>: ${frappe.utils.escape_html(error.message)}${link}`,
		"red",
		true
	);
}

function render_validation_issues(frm) {
	if (!frm.doc.validation_issues) return;
	let issues;
	try {
		issues = JSON.parse(frm.doc.validation_issues);
	} catch (e) {
		return;
	}
	if (!issues || !issues.length) return;
	const rows = issues
		.map((i) => `<li>${frappe.utils.escape_html(i.message || JSON.stringify(i))}</li>`)
		.join("");
	frm.dashboard.add_comment(
		`<b>${__("Validation issues")}:</b><ul>${rows}</ul>`,
		"yellow",
		true
	);
}
