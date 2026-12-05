// Veneer Scan: scan bundle stickers and send pieces to a project's Work Order or to a sale (draft bill).
frappe.pages["veneer-scan"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Veneer Scan"), single_column: true });
	wrapper.veneer_scan = new VeneerScan(page);
};

frappe.pages["veneer-scan"].on_page_show = function (wrapper) {
	if (wrapper.veneer_scan) wrapper.veneer_scan.render();
};

const VS_API = "adms_bridge.veneer_scan.";

class VeneerScan {
	constructor(page) {
		this.page = page;
		this.$root = $('<div class="vs-root"></div>').appendTo(page.main);
		this.reset();
		this.inject_style();
		this.render();
	}

	reset() {
		this.mode = null; // 'project' | 'sale'
		this.target = null; // {project card + line} or {customer}
		this.lines = []; // [{info, pieces, sqft}]
		this.view = "home";
		this.result = null;
	}

	esc(v) {
		return frappe.utils.escape_html(v == null ? "" : String(v));
	}

	num(v) {
		return flt(v, 3).toLocaleString("en-US", { maximumFractionDigits: 3 });
	}

	render() {
		const views = { home: "view_home", pick: "view_pick", scan: "view_scan", confirm: "view_confirm", done: "view_done" };
		this.$root.empty();
		this[views[this.view]]();
		window.scrollTo(0, 0);
	}

	// ------------------------------------------------------------ home
	view_home() {
		this.$root.html(`
			<div class="vs-title">${__("Ye veneer kis ke liye hai?")}</div>
			<button class="btn vs-big vs-blue" data-m="project">${__("Project")}<small>${__("Work Order mein jayega")}</small></button>
			<button class="btn vs-big vs-green" data-m="sale">${__("Sale")}<small>${__("Draft bill banega, rate aap lagayenge")}</small></button>`);
		this.$root.find("[data-m]").on("click", (e) => {
			this.mode = $(e.currentTarget).attr("data-m");
			this.target = null;
			this.view = "pick";
			this.render();
		});
	}

	// ------------------------------------------------------------ pick project / customer
	view_pick() {
		const is_p = this.mode === "project";
		this.$root.html(`
			<div class="vs-bar"><button class="btn btn-default btn-sm vs-back">&larr; ${__("Wapis")}</button>
				<b>${is_p ? __("Project chunein") : __("Customer chunein")}</b></div>
			<input type="search" class="form-control vs-search" placeholder="${is_p ? __("Naam, phone ya project no.") : __("Customer ka naam ya phone")}">
			<div class="vs-list"><div class="vs-muted">${__("Load ho raha hai...")}</div></div>`);
		this.$root.find(".vs-back").on("click", () => { this.view = "home"; this.render(); });
		const $s = this.$root.find(".vs-search");
		let t = null;
		$s.on("input", () => { clearTimeout(t); t = setTimeout(() => this.load_pick($s.val()), 300); });
		this.load_pick("");
	}

	load_pick(txt) {
		const $list = this.$root.find(".vs-list");
		const method = this.mode === "project" ? "open_projects" : "customers";
		frappe.call({ method: VS_API + method, args: { txt } }).then((r) => {
			const rows = r.message || [];
			if (!rows.length) { $list.html(`<div class="vs-muted">${__("Kuch nahi mila.")}</div>`); return; }
			if (this.mode === "project") this.render_projects($list, rows);
			else this.render_customers($list, rows);
		});
	}

	render_projects($list, rows) {
		$list.html(rows.map((p, i) => {
			const lines = p.lines.map((l, j) => {
				const wo = (l.work_orders || []).map((w) => `${this.esc(w.name)} (${w.docstatus ? this.esc(w.status) : "Draft"})`).join(", ");
				const used = (l.bundles || []).map((b) => `#${this.esc(b.bundle_no || b.bundle_id)} ${this.esc(b.item_code)}: ${this.num(b.pieces)} pcs`).join("<br>");
				const locked = (l.work_orders || []).some((w) => w.docstatus === 1);
				const can = l.can_scan && !locked;
				return `<div class="vs-line ${can ? "" : "vs-off"}">
					<div class="vs-line-txt">${l.text.map((t) => this.esc(t)).join("<br>") || this.esc(l.item_code)}</div>
					<div class="vs-line-meta">${this.esc(l.item_code)} &middot; ${this.num(l.qty)} ${this.esc(l.uom)}${wo ? ` &middot; WO: ${wo}` : ""}</div>
					${used ? `<div class="vs-line-used">${__("Ab tak dala")}:<br>${used}</div>` : ""}
					${can ? `<button class="btn btn-primary btn-sm vs-pick-line" data-p="${i}" data-l="${j}">${__("Is kaam ke liye scan karein")}</button>`
						: `<div class="vs-muted">${locked ? __("Work Order submit ho chuka") : __("Is line ka Work Order nahi banta (sheet / saman)")}</div>`}
				</div>`;
			}).join("");
			return `<div class="vs-card">
				<div class="vs-card-head"><b>${this.esc(p.customer_name)}</b> <span class="vs-muted">${this.esc(p.customer)}</span></div>
				<div class="vs-muted">${this.esc(p.project)} &middot; ${this.esc(p.project_name)} &middot; ${frappe.datetime.str_to_user(p.date)}</div>
				${lines}</div>`;
		}).join(""));
		$list.find(".vs-pick-line").on("click", (e) => {
			const p = rows[cint($(e.currentTarget).attr("data-p"))];
			const l = p.lines[cint($(e.currentTarget).attr("data-l"))];
			this.target = Object.assign({}, p, { line: l });
			this.lines = [];
			this.view = "scan";
			this.render();
		});
	}

	render_customers($list, rows) {
		$list.html(rows.map((c, i) => `<div class="vs-card vs-tap" data-i="${i}">
			<b>${this.esc(c.customer_name)}</b> <span class="vs-muted">${this.esc(c.name)}</span></div>`).join(""));
		$list.find(".vs-tap").on("click", (e) => {
			this.target = rows[cint($(e.currentTarget).attr("data-i"))];
			this.lines = [];
			this.view = "scan";
			this.render();
		});
	}

	target_html() {
		if (this.mode === "project") {
			const t = this.target;
			return `<div class="vs-target vs-blue-bg">
				<div><b>${__("Project")}: ${this.esc(t.customer_name)}</b> <span>${this.esc(t.customer)}</span></div>
				<div>${this.esc(t.project)} &middot; ${this.esc(t.project_name)}</div>
				<div class="vs-target-line">${t.line.text.map((x) => this.esc(x)).join("<br>")}</div>
				<div><small>${this.esc(t.line.item_code)} &middot; ${this.num(t.line.qty)} ${this.esc(t.line.uom)} &middot; ${this.esc(t.line.so)}</small></div></div>`;
		}
		return `<div class="vs-target vs-green-bg"><div><b>${__("Sale")}: ${this.esc(this.target.customer_name)}</b> <span>${this.esc(this.target.name)}</span></div></div>`;
	}

	// ------------------------------------------------------------ scan
	view_scan() {
		const tot = this.lines.reduce((a, l) => a + flt(l.sqft), 0);
		this.$root.html(`
			<div class="vs-bar"><button class="btn btn-default btn-sm vs-back">&larr; ${__("Badlein")}</button><b>${__("Bundles scan karein")}</b></div>
			${this.target_html()}
			<button class="btn vs-big vs-dark vs-scan">${__("Scan Bundle")}<small>${__("Camera se sticker ka QR")}</small></button>
			<div class="vs-manual"><input type="text" inputmode="numeric" class="form-control vs-code" placeholder="${__("Ya bundle ID likhein")}">
				<button class="btn btn-default vs-open">${__("Kholein")}</button></div>
			<div class="vs-sub">${__("Is dafa ke bundles")} (${this.lines.length})</div>
			${this.lines.length ? this.lines_table(true) : `<div class="vs-muted">${__("Abhi koi bundle nahi.")}</div>`}
			${this.lines.length ? `<div class="vs-total">${__("Total")}: ${this.num(tot)} sqft</div>
				<button class="btn vs-big vs-blue vs-next">${__("Aagay: Confirm")}</button>` : ""}`);
		this.$root.find(".vs-back").on("click", () => {
			const go = () => { this.lines = []; this.view = "pick"; this.render(); };
			if (this.lines.length) frappe.confirm(__("Scan kiye bundles hat jayenge. Project/customer badlein?"), go);
			else go();
		});
		this.$root.find(".vs-scan").on("click", () => this.open_camera());
		const open = () => { const v = this.$root.find(".vs-code").val(); if (v) this.lookup(v); };
		this.$root.find(".vs-open").on("click", open);
		this.$root.find(".vs-code").on("keydown", (e) => { if (e.key === "Enter") open(); });
		this.bind_line_actions();
		this.$root.find(".vs-next").on("click", () => { this.view = "confirm"; this.render(); });
	}

	lines_table(editable) {
		return `<table class="table table-bordered vs-table"><thead><tr>
			<th>${__("Bundle")}</th><th>${__("Veneer")}</th><th>${__("Size")}</th><th class="text-right">${__("Pcs")}</th><th class="text-right">SQFT</th>${editable ? "<th></th>" : ""}</tr></thead>
			<tbody>${this.lines.map((l, i) => `<tr>
				<td><b>#${this.esc(l.info.bundle_no || "-")}</b><br><small>${this.esc(l.info.bundle_id)}</small></td>
				<td>${this.esc(l.info.item_name)}${l.warn ? `<br><span class="vs-warn-txt">${this.esc(l.warn)}</span>` : ""}</td>
				<td>${l.info.L} x ${l.info.W}</td>
				<td class="text-right">${this.num(l.pieces)}</td>
				<td class="text-right">${this.num(l.sqft)}</td>
				${editable ? `<td><button class="btn btn-xs btn-default vs-edit" data-i="${i}">${__("Badlein")}</button>
					<button class="btn btn-xs btn-danger vs-del" data-i="${i}">&times;</button></td>` : ""}</tr>`).join("")}</tbody></table>`;
	}

	bind_line_actions() {
		this.$root.find(".vs-del").on("click", (e) => {
			this.lines.splice(cint($(e.currentTarget).attr("data-i")), 1);
			this.render();
		});
		this.$root.find(".vs-edit").on("click", (e) => {
			const l = this.lines[cint($(e.currentTarget).attr("data-i"))];
			this.ask_pieces(l.info, l);
		});
	}

	open_camera() {
		if (!frappe.ui.Scanner) { frappe.msgprint(__("Is browser mein scanner nahi chal raha. Bundle ID likh dein.")); return; }
		new frappe.ui.Scanner({
			dialog: true,
			multiple: false,
			on_scan: (data) => {
				const code = (data && (data.decodedText || data.result && data.result.text)) || "";
				if (code) setTimeout(() => this.lookup(code), 300);
			},
		});
	}

	lookup(code) {
		frappe.call({ method: VS_API + "get_bundle", args: { code }, freeze: true }).then((r) => {
			if (r.message) this.ask_pieces(r.message, null);
		});
	}

	wood_warning(info) {
		if (this.mode !== "project") return "";
		const t = this.target;
		const hay = (t.line.text.join(" ") + " " + t.project_name).toLowerCase();
		const words = (info.item_name || "").replace(/\(.*?\)/g, " ").toLowerCase().split(/\s+/).filter((w) => w && !/\d/.test(w));
		const key = words.slice(0, 2).filter((w) => !["straight", "flower", "veneer"].includes(w));
		if (!key.length || key.every((w) => hay.includes(w))) return "";
		return __("Is project mein {0} nahi likha", [info.item_name]);
	}

	ask_pieces(info, existing) {
		// pieces already taken from this bundle in this session (other than the row being edited)
		const others = this.lines.filter((l) => l.info.bundle_id === info.bundle_id && l !== existing).reduce((a, l) => a + flt(l.pieces), 0);
		const left = flt(flt(info.avail_pieces) - others, 1);
		const warn = this.wood_warning(info);
		const res = (info.reserved || []).map((r) => `${this.esc(r.name)}: ${this.num(r.sqft)} sqft`).join("<br>");
		const d = new frappe.ui.Dialog({
			title: `${__("Bundle")} #${info.bundle_no || "-"} (${info.bundle_id})`,
			fields: [
				{ fieldtype: "HTML", fieldname: "info" },
				{ fieldtype: "Float", fieldname: "pieces", label: __("Kitne pieces?"), default: existing ? existing.pieces : null },
				{ fieldtype: "HTML", fieldname: "calc" },
			],
			primary_action_label: existing ? __("Update") : __("Add"),
			primary_action: (v) => {
				const pcs = flt(v.pieces);
				if (pcs <= 0) { frappe.msgprint(__("Pieces likhein.")); return; }
				if (pcs > left + 0.05) { frappe.msgprint(__("Sirf {0} pieces bache hain.", [left])); return; }
				const go = () => {
					const sqft = this.sqft_of(info, pcs, left);
					if (existing) Object.assign(existing, { pieces: pcs, sqft, info, warn });
					else this.lines.push({ info, pieces: pcs, sqft, warn });
					d.hide();
					frappe.show_alert({ message: __("Bundle #{0}: {1} pcs add ho gaye", [info.bundle_no || info.bundle_id, pcs]), indicator: "green" }, 4);
					this.render();
				};
				if (warn && !existing) frappe.confirm(`<b>${this.esc(warn)}.</b><br>${__("Phir bhi isi project mein daalun?")}`, go);
				else go();
			},
		});
		d.fields_dict.info.$wrapper.html(`<div class="vs-binfo">
			<div class="vs-bwood">${this.esc(info.item_name)}</div>
			<div>${__("Size")}: <b>${info.L} x ${info.W}</b> &middot; ${__("1 piece")} = ${this.num(info.psq)} sqft</div>
			<div>${__("Bache pieces")}: <b class="vs-left">${left}</b> (${this.num(flt(info.avail_sqft) - others * flt(info.psq))} sqft)
				&middot; ${__("Kahan")}: ${this.esc((info.warehouse || "").replace(" - UTPL", ""))}</div>
			${res ? `<div class="vs-muted">${__("Pehle se reserve")}:<br>${res}</div>` : ""}
			${others ? `<div class="vs-muted">${__("Is scan mein pehle")}: ${others} pcs</div>` : ""}
			${warn ? `<div class="vs-warn">${this.esc(warn)}</div>` : ""}
			${left <= 0 ? `<div class="vs-warn">${__("Is bundle mein koi piece nahi bacha.")}</div>` : ""}</div>`);
		const calc = () => {
			const pcs = flt(d.get_value("pieces"));
			d.fields_dict.calc.$wrapper.html(pcs ? `<div class="vs-calc">${pcs} pcs = <b>${this.num(this.sqft_of(info, pcs, left))} sqft</b></div>` : "");
		};
		d.fields_dict.pieces.$input.attr("inputmode", "decimal").on("input", calc);
		d.show();
		calc();
		setTimeout(() => d.fields_dict.pieces.$input.focus(), 300);
	}

	sqft_of(info, pcs, left) {
		if (!pcs) return 0;
		if (pcs >= left - 0.05 && Math.abs(left - flt(info.avail_pieces)) < 0.05) return flt(info.avail_sqft, 3);
		return flt(pcs * flt(info.psq), 3);
	}

	// ------------------------------------------------------------ confirm
	view_confirm() {
		const tot = this.lines.reduce((a, l) => a + flt(l.sqft), 0);
		const warn = this.lines.some((l) => l.warn);
		const where = this.mode === "project"
			? __("Ye bundles is project ke Work Order mein jayenge (Work Order na ho to ban jayega).")
			: __("Is customer ka Draft bill banega. Rate aap khud lagayenge.");
		this.$root.html(`
			<div class="vs-bar"><button class="btn btn-default btn-sm vs-back">&larr; ${__("Wapis")}</button><b>${__("Confirm karein")}</b></div>
			${this.target_html()}
			<div class="vs-sub">${where}</div>
			${this.lines_table(false)}
			<div class="vs-total">${__("Total")}: ${this.lines.length} ${__("bundles")} &middot; ${this.num(tot)} sqft</div>
			${warn ? `<div class="vs-warn">${__("Kuch bundles ki lakri project se nahi milti. Dobara dekh lein.")}</div>` : ""}
			<button class="btn vs-big vs-blue vs-go">${__("Confirm")}</button>`);
		this.$root.find(".vs-back").on("click", () => { this.view = "scan"; this.render(); });
		this.$root.find(".vs-go").on("click", () => this.save());
	}

	save() {
		const args = {
			purpose: this.mode,
			lines: JSON.stringify(this.lines.map((l) => ({ bundle_id: l.info.bundle_id, pieces: l.pieces }))),
		};
		if (this.mode === "project") args.so_item = this.target.line.so_item;
		else args.customer = this.target.name;
		frappe.call({ method: VS_API + "save", args, freeze: true, freeze_message: __("Save ho raha hai...") }).then((r) => {
			if (!r.message) return;
			this.result = r.message;
			this.view = "done";
			this.render();
		});
	}

	// ------------------------------------------------------------ done
	view_done() {
		const r = this.result;
		const url = `/app/${frappe.router.slug(r.doctype)}/${encodeURIComponent(r.name)}`;
		this.$root.html(`
			<div class="vs-done">&#10003;</div>
			<div class="vs-title">${r.doctype === "Work Order" ? __("Work Order mein add ho gaye") : __("Draft bill ban gaya")}</div>
			<div class="vs-center"><a class="btn btn-default" href="${url}">${this.esc(r.doctype)}: ${this.esc(r.name)}</a></div>
			<button class="btn vs-big vs-dark vs-again">${__("Isi ke liye aur scan")}</button>
			<button class="btn vs-big vs-light vs-new">${__("Naya scan (shuru se)")}</button>`);
		this.$root.find(".vs-again").on("click", () => { this.lines = []; this.view = "scan"; this.render(); });
		this.$root.find(".vs-new").on("click", () => { this.reset(); this.render(); });
	}

	inject_style() {
		if (document.getElementById("vs-style")) return;
		$(`<style id="vs-style">
			.vs-root { max-width: 640px; margin: 0 auto; padding: 8px 4px 40px; }
			.vs-title { font-size: 20px; font-weight: 700; text-align: center; margin: 18px 0; }
			.vs-big { display: block; width: 100%; font-size: 20px; font-weight: 700; padding: 18px 12px; margin: 12px 0; border-radius: 12px; color: #fff; }
			.vs-big small { display: block; font-size: 13px; font-weight: 400; opacity: .9; margin-top: 2px; }
			.vs-blue { background: #1f5fbf; } .vs-green { background: #1e8a4c; } .vs-dark { background: #2b2b2b; }
			.vs-light { background: var(--control-bg); color: var(--text-color); }
			.vs-big:hover, .vs-big:focus { color: #fff; filter: brightness(1.08); } .vs-light:hover { color: var(--text-color); }
			.vs-bar { display: flex; align-items: center; gap: 10px; margin: 4px 0 10px; font-size: 16px; }
			.vs-search { font-size: 16px; height: 44px; margin-bottom: 10px; }
			.vs-card { border: 1px solid var(--border-color); border-radius: 10px; padding: 10px 12px; margin-bottom: 10px; background: var(--card-bg); }
			.vs-card-head { font-size: 16px; }
			.vs-tap { cursor: pointer; font-size: 16px; padding: 14px 12px; }
			.vs-line { border-top: 1px dashed var(--border-color); margin-top: 8px; padding-top: 8px; }
			.vs-line-txt { font-weight: 600; } .vs-line-meta { font-size: 12px; color: var(--text-muted); margin: 2px 0 6px; }
			.vs-line-used { font-size: 12px; background: var(--subtle-fg); border-radius: 6px; padding: 4px 6px; margin-bottom: 6px; }
			.vs-off { opacity: .6; }
			.vs-muted { color: var(--text-muted); font-size: 13px; }
			.vs-target { border-radius: 10px; padding: 10px 12px; margin-bottom: 6px; color: #fff; }
			.vs-target span, .vs-target small { opacity: .9; } .vs-target-line { margin: 4px 0; font-weight: 600; }
			.vs-blue-bg { background: #1f5fbf; } .vs-green-bg { background: #1e8a4c; }
			.vs-manual { display: flex; gap: 8px; margin-bottom: 14px; } .vs-manual input { font-size: 16px; height: 40px; }
			.vs-sub { font-weight: 600; margin: 10px 0 6px; }
			.vs-table { font-size: 13px; background: var(--card-bg); } .vs-table td, .vs-table th { padding: 6px !important; vertical-align: middle !important; }
			.vs-total { font-size: 16px; font-weight: 700; text-align: right; margin: 6px 0; }
			.vs-binfo { font-size: 14px; line-height: 1.6; } .vs-bwood { font-size: 17px; font-weight: 700; }
			.vs-warn { background: #fff3cd; color: #7a5a00; border-radius: 6px; padding: 6px 8px; margin-top: 6px; font-weight: 600; }
			.vs-warn-txt { color: #b07800; font-size: 12px; font-weight: 600; }
			.vs-calc { font-size: 16px; margin-top: -4px; }
			.vs-done { font-size: 64px; text-align: center; color: #1e8a4c; margin-top: 20px; }
			.vs-center { text-align: center; margin-bottom: 10px; }
		</style>`).appendTo("head");
	}
}
