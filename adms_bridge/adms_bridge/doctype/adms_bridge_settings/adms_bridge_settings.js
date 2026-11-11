frappe.ui.form.on("ADMS Bridge Device", {
	test_connection(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (frm.is_dirty()) {
			frappe.msgprint(__("Save the settings first, then test."));
			return;
		}
		frappe.call({
			method: "adms_bridge.adms.forward.test_connection",
			args: { serial_number: row.serial_number },
			freeze: true,
			freeze_message: __("Checking the other site..."),
			callback(r) {
				const res = r.message || { ok: false, lines: [] };
				const icon = (ok) => (ok === true ? "✅" : ok === false ? "❌" : "⚠️");
				frappe.msgprint({
					title: res.ok ? __("Connection OK") : __("Connection needs fixing"),
					indicator: res.ok ? "green" : "red",
					message: res.lines.map((l) => `<p>${icon(l[0])} ${frappe.utils.escape_html(l[1])}</p>`).join(""),
				});
			},
		});
	},
});
