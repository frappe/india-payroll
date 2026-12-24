// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on("Form 16", {
	refresh(frm) {
		if (frm.is_new() || (frm.doc.part_a_file && frm.doc.part_b_file)) return;

		frm.set_intro(
			__(
				"Downloading Part A and Part B from here is not supported yet. Attach the PDFs by hand."
			)
		);
	},
});
