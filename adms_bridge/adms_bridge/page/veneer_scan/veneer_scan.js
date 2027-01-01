// Veneer Scan: scan bundle stickers and send pieces to a project's Work Order or to a sale (draft bill).
frappe.pages["veneer-scan"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Veneer Scan"), single_column: true });
	wrapper.veneer_scan = new VeneerScan(page);
};

frappe.pages["veneer-scan"].on_page_show = function (wrapper) {
	if (wrapper.veneer_scan) wrapper.veneer_scan.render();
};

const VS_API = "adms_bridge.veneer_scan.";
const VS_VERSION = "0.40.2"; // must match adms_bridge.__version__: an older page kept by the browser asks to reload

class VeneerScan {
	constructor(page) {
		this.page = page;
		this.UR = ((frappe.boot || {}).lang || "") === "ur"; // Urdu users see the customer's Urdu name (Alias)
		this.$root = $('<div class="vs-root"></div>').appendTo(page.main);
		this.reset();
		this.inject_style();
		this.render();
		this.check_version();
	}

	check_version() {
		// after a deploy the browser can keep showing the old page: tell the user to reload it
		frappe.call({ method: VS_API + "app_version", args: {} }).then((r) => {
			const v = r.message;
			if (!v || v === VS_VERSION) return;
			$(`<div class="vs-card" style="border-left:4px solid var(--orange-500);margin-bottom:8px">
				🔄 ${__("Scan ka naya version ({0}) aa gaya hai. Naye buttons ke liye page reload karein.", [this.esc(v)])}
				<button class="btn btn-sm btn-warning" style="margin-left:6px">${__("Reload")}</button></div>`)
				.prependTo(this.page.main).find("button").on("click", () => window.location.reload());
		});
	}

	reset() {
		this.mode = null; // 'project' | 'sale'
		this.target = null; // {project card + line} or {customer}
		this.lines = []; // [{info, pieces, sqft}]
		this.view = "home";
		this.result = null;
		this.edit = null; // {doctype, name, docstatus, quote}: an existing sale / quotation being changed
	}

	esc(v) {
		return frappe.utils.escape_html(v == null ? "" : String(v));
	}

	num(v) {
		return flt(v, 3).toLocaleString("en-US", { maximumFractionDigits: 3 });
	}

	is_manager() {
		// owner, or staff trusted with project money (Veneer Scan Manager): see what projects are owed, submit their bills
		return frappe.user.has_role("System Manager") || frappe.user.has_role("Veneer Scan Manager");
	}

	render() {
		const views = { home: "view_home", pick: "view_pick", scan: "view_scan", confirm: "view_confirm", done: "view_done",
			complete: "view_complete", deliver: "view_deliver", history: "view_history", ret: "view_return",
			bill: "view_bill", pay: "view_pay", phist: "view_phist", proj: "view_proj", newproj: "view_newproj", npdone: "view_npdone", erates: "view_erates" };
		this.$root.empty();
		this[views[this.view]]();
		window.scrollTo(0, 0);
	}

	// ------------------------------------------------------------ home
	view_home() {
		// owner's approvals (delivery permission, payments, returns) right on the main screen
		this.$root.html(`
			<div class="vs-cash"></div>
			<div class="vs-title">${__("Ye veneer kis ke liye hai?")}</div>
			<button class="btn vs-big vs-blue" data-m="project">${__("Project")}<small>${__("Work Order mein jayega")}</small></button>
			<button class="btn vs-big vs-green" data-m="sale">${__("Sale")}<small>${__("Draft bill banega, rate aap lagayenge")}</small></button>
			<button class="btn vs-big vs-light vs-hist">${__("Sale History / Return")}<small>${__("Pichli sales, bill share, maal wapis")}</small></button>
			<button class="btn vs-big vs-light vs-phist">${__("Projects History")}<small>${__("Sab projects, har ek ka step")}</small></button>`);
		this.load_pending();
		this.$root.find(".vs-hist").on("click", () => { this.view = "history"; this.render(); });
		this.$root.find(".vs-phist").on("click", () => { this.view = "phist"; this.render(); });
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
			${is_p ? `<button class="btn btn-default vs-newproj">➕ ${__("Naya Project")}</button>` : `<button class="btn btn-default vs-newcust">+ ${__("Naya Customer")}</button>`}
			<input type="search" class="form-control vs-search" placeholder="${is_p ? __("Naam, phone ya project no.") : __("Customer ka naam ya phone")}">
			<div class="vs-list"><div class="vs-muted">${__("Load ho raha hai...")}</div></div>`);
		this.$root.find(".vs-back").on("click", () => { this.view = "home"; this.render(); });
		this.$root.find(".vs-newcust").on("click", () => this.new_customer());
		this.$root.find(".vs-newproj").on("click", () => this.start_newproj("pick"));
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
			if (this.mode === "project") this.render_projects($list, rows, () => this.load_pick(this.$root.find(".vs-search").val() || ""));
			else this.render_customers($list, rows);
		});
	}

	steps_html(p) {
		const icon = { done: "✓", part: "◐", warn: "⚠", todo: "○" };
		return `<div class="vs-steps">${(p.steps || []).map((s) => `<span class="vs-step vs-st-${s.state}${s.key === p.next ? " vs-next" : ""}">${icon[s.state] || "○"} ${this.esc(s.label)}</span>`).join("")}</div>`;
	}

	proj_status(p) {
		// one clear status per project, from its next pending step
		if (p.status === "Completed") return { tone: "done", label: "✓ " + __("Complete") };
		if (p.received) return p.status === "Open" ? { tone: "new", label: "📥 " + __("Maal aya, design / rate baqi") } : { tone: "close", label: __("Band") };
		const st = {};
		(p.steps || []).forEach((x) => { st[x.key] = x.state; });
		const map = {
			maal: ["new", __("Maal baqi")],
			kaam: st.kaam === "warn" ? ["warn", __("Kaam: masla")] : ["work", __("Kaam chal raha")],
			delivery: ["deliv", st.delivery === "part" ? __("Delivery adhoori") : __("Delivery baqi")],
			bill: ["bill", __("Bill baqi")],
			paise: ["due", __("Paise baqi")],
			complete: ["close", __("Complete karna baqi")],
		};
		const m = map[p.next] || ["work", __("Chal raha")];
		return { tone: m[0], label: m[1] };
	}

	cname(en, ur) {
		// customer name for display: Urdu users get the Urdu name first, with the English name beside it
		if (this.UR && ur) return `${this.esc(ur)}${en && en !== ur ? ` <span class="vs-muted vs-en">${this.esc(en)}</span>` : ""}`;
		return this.esc(en || "");
	}

	proj_head(p) {
		const s = this.proj_status(p);
		const pname = p.project_name && p.project_name !== p.customer_name ? ` &middot; ${this.esc(p.project_name)}` : "";
		const cid = p.customer && p.customer !== p.customer_name ? ` &middot; ${this.esc(p.customer)}` : "";
		return `<div class="vs-pc-head">
			<div class="vs-pc-top"><div class="vs-pc-name">${this.UR && p.customer_ur ? this.esc(p.customer_ur) : this.esc(p.customer_name || p.customer)}</div><span class="vs-pc-badge">${s.label}</span></div>
			<div class="vs-pc-sub"><span class="vs-pc-no">${this.esc(p.project)}</span>${this.UR && p.customer_ur ? ` &middot; ${this.esc(p.customer_name)}` : ""}${pname} &middot; ${frappe.datetime.str_to_user(p.date)}${cid}</div>
		</div>`;
	}

	money_html(p) {
		const m = p.money;
		if (!m) return "";
		return `<div class="vs-money">${__("Kul")} <b>${format_currency(m.total)}</b> &middot; ${__("Mila")} <b>${format_currency(m.received)}</b> &middot;
			${m.due < 0 ? `<span style="color:var(--green-600)">${__("Advance zyada")} <b>${format_currency(-m.due)}</b></span>`
				: m.due > 0 ? `<span style="color:var(--red-600)">${__("Baqi")} <b>${format_currency(m.due)}</b></span>` : `<span style="color:var(--green-600)">${__("Poore mil gaye")} ✓</span>`}</div>`;
	}

	received_html(rec) {
		// what the customer left: one line per size
		const sq = (rec.rows || []).reduce((a, z) => a + (flt(z.L) * flt(z.W) * flt(z.pcs)) / 144, 0);
		return `<div class="vs-line"><div class="vs-pc-lbl" style="margin-top:0">📥 ${__("Customer ka maal")}</div>
			${(rec.rows || []).map((z) => `<div><b>${this.num(z.L)} x ${this.num(z.W)} x ${this.num(z.pcs)}</b>${z.what ? ` <span class="vs-muted">${this.esc(z.what)}</span>` : ""}</div>`).join("")}
			<div class="vs-muted"><small>${this.num((rec.rows || []).reduce((a, z) => a + flt(z.pcs), 0))} ${__("piece")} &middot; ${this.num(flt(sq, 2))} sqft${rec.by ? ` &middot; ${this.esc(rec.by)}` : ""}</small></div>
			${rec.note ? `<div style="margin-top:4px">📝 ${this.esc(rec.note)}</div>` : ""}</div>`;
	}

	render_projects($list, rows, reload) {
		const owner = frappe.user.has_role("System Manager");
		$list.html(rows.map((p, i) => {
			const lines = (p.lines || []).map((l, j) => {
				const wo = (l.work_orders || []).map((w) => `${this.esc(w.name)} (${w.docstatus ? this.esc(w.status) : "Draft"})`).join(", ");
				const used = (l.bundles || []).map((b) => `#${this.esc(b.bundle_no || b.bundle_id)} ${this.esc(b.item_code)}: ${this.num(b.pieces)} pcs`).join("<br>");
				const locked = (l.work_orders || []).some((w) => w.docstatus === 1);
				const can = l.can_scan && !locked && p.status !== "Completed";
				const done_btn = l.complete_wo ? `<button class="btn btn-success btn-sm vs-complete" data-p="${i}" data-l="${j}">${__("Kaam ho gaya?")}</button>` : "";
				// veneer the customer gets as it is: bundles scanned onto the line, or from the waste stock
				const vb = l.veneer === "bundle", vw = l.veneer === "waste";
				const att = (l.attached || []).map((b) => `#${this.esc(b.bundle_no || b.bundle_id)}: ${this.num(b.pieces)} pcs &middot; ${this.num(b.sqft)} sqft`).join("<br>");
				const vbtn = vb && l.can_attach ? `<button class="btn btn-primary btn-sm vs-vgive" data-p="${i}" data-l="${j}">${__("Veneer do (scan)")}</button>` : "";
				const vinfo = vb ? `<div class="vs-line-used">${__("Customer ko jayega")}: <b>${this.num(l.attached_sqft)}</b> / ${this.num(l.need_sqft)} sqft ${__("scan hua")}${att ? `<br>${att}` : ""}
						${l.left_ok ? `<br>✓ ${__("Deliver ho gaya")}` : (l.attached_sqft ? `<br><small>${__("Delivery par stock se niklega")}</small>` : "")}</div>`
					: vw ? `<div class="vs-muted">${__("Waste se jayega (Veneer Department), scan ki zaroorat nahi")}</div>` : "";
				return `<div class="vs-line ${can || done_btn || vbtn ? "" : "vs-off"}">
					<div class="vs-line-txt">${l.text.map((t) => this.esc(t)).join("<br>") || this.esc(l.item_code)}</div>
					<div class="vs-line-meta">${this.esc(l.item_code)} &middot; ${this.num(l.qty)} ${this.esc(l.uom)}${wo ? ` &middot; WO: ${wo}` : ""}
						${l.has_bom ? ` &middot; ${__("Kaam")}: ${this.num(l.produced)} &middot; ${__("Deliver")}: ${this.num(l.delivered)}` : ""}</div>
					${used ? `<div class="vs-line-used">${__("Ab tak dala")}:<br>${used}</div>` : ""}
					${vinfo}
					<div class="vs-btns">${can ? `<button class="btn btn-primary btn-sm vs-pick-line" data-p="${i}" data-l="${j}">${__("Maal add (scan)")}</button>` : ""}
						${done_btn}${vbtn}
						${p.status !== "Completed" && (l.work_orders || []).some((w) => w.docstatus === 0) && (l.bundles || []).length
							? `<button class="btn btn-default btn-sm vs-matfix" data-p="${i}" data-l="${j}">✏️ ${__("Maal theek karein")}</button>` : ""}</div>
					${!can && !done_btn && !vb && !vw ? `<div class="vs-muted">${locked ? (l.work_done ? __("Kaam mukammal") : __("Work Order submit ho chuka")) : (l.can_scan ? "" : __("Is line ka Work Order nahi banta (sheet / saman)"))}</div>` : ""}
				</div>`;
			}).join("");
			const gate = p.delivery_gate;
			const dbtn = !p.can_deliver ? ""
				: gate === "requested" ? `<button class="btn btn-default btn-sm" disabled>⏳ ${__("Delivery: ijazat ka intezar")}</button>`
				: gate === "need" ? `<button class="btn btn-warning btn-sm vs-askdel" data-p="${i}">${__("Delivery ho gayi?")}</button>`
				: `<button class="btn btn-primary btn-sm vs-deliver" data-p="${i}">${__("Delivery ho gayi?")}${gate === "approved" ? " (" + __("ijazat mil gayi") + ")" : ""}</button>`;
			const bills = p.manager ? (p.draft_bills || []) : [];
			const bbtn = p.manager && (p.unbilled || []).length
				? (bills.length ? bills.map((b) => `<button class="btn btn-info btn-sm vs-billsub" data-p="${i}" data-b="${this.esc(b.name)}" data-t="${flt(b.rounded_total || b.grand_total)}">${__("Bill submit")} ${format_currency(b.rounded_total || b.grand_total)}</button>`).join(" ")
					: `<span class="vs-warn-txt">${__("Bill nahi bana")}: ${p.unbilled.map((n) => `<a href="/app/sales-order/${encodeURIComponent(n)}">${this.esc(n)}</a>`).join(", ")}</span>`)
				: "";
			const cbtn = p.can_close ? `<button class="btn btn-dark btn-sm vs-close" data-p="${i}">${__("Project Complete")}</button>`
				: owner && p.status !== "Completed" && !p.received ? `<button class="btn btn-default btn-sm vs-fclose" data-p="${i}">⛔ ${__("Project khatam (owner)")}</button>` : "";
			const ebtn = p.can_edit ? `<button class="btn btn-default btn-sm vs-pedit" data-p="${i}">✏️ ${__("Edit")}</button>` : "";
			// the project's bills: send / print from here (owner and manager)
			const shbtn = (p.bills || []).map((b) => `<div class="vs-pbill"><span>📄 <b>${this.esc(b.name.replace(/^ACC-SINV-\d{4}-0*/, "SI-"))}</b>
				${format_currency(b.total)}${b.docstatus === 0 ? ` (${__("Draft")})` : flt(b.outstanding) > 0.99 ? ` &middot; ${__("baqi")} ${format_currency(b.outstanding)}` : " ✓"}</span>
				<span class="vs-btns"><button class="btn btn-success btn-xs vs-pbsh" data-n="${this.esc(b.name)}" data-h="wa">WhatsApp</button>
				<button class="btn btn-default btn-xs vs-pbsh" data-n="${this.esc(b.name)}" data-h="pdf">PDF</button>
				<button class="btn btn-default btn-xs vs-pbsh" data-n="${this.esc(b.name)}" data-h="print">🖨</button>
				${owner ? `<button class="btn btn-danger btn-xs vs-pbdel" data-n="${this.esc(b.name)}" data-d="${b.docstatus}" data-t="${flt(b.total)}" data-o="${flt(b.outstanding)}" title="${__(b.docstatus === 0 ? "Delete" : "Cancel")}">🗑</button>` : ""}</span></div>`).join("");
			const pool = (p.lines || []).filter((l) => l.can_scan);
			const allbtn = p.status !== "Completed" && pool.length >= 2
				? `<div class="vs-line vs-pool"><div class="vs-muted"><small>${__("Poore project ka veneer ek dafa: kaam mukammal hone par har kaam mein SQFT ke hisaab se bant jayega.")}</small></div>
					<div class="vs-btns"><button class="btn btn-primary btn-sm vs-allscan" data-p="${i}">${__("Maal add (poora project)")}</button>
					${pool.some((l) => (l.bundles || []).length) ? `<button class="btn btn-success btn-sm vs-alldone" data-p="${i}">${__("Kaam ho gaya (poora project)")}</button>` : ""}</div></div>` : "";
			const pbtn = owner && p.money && p.money.due > 0.99 ? `<button class="btn btn-success btn-sm vs-ppay" data-p="${i}">💰 ${__("Payment")}</button>
				<button class="btn btn-default btn-sm vs-pdisc" data-p="${i}">🏷️ ${__("Discount")}</button>` : "";
			// owner: the customer's loose money (advance / extra paid earlier, not tied to anything) can be joined here
			const credit_html = owner && flt(p.credit) > 0.99 ? `<div class="vs-card" style="border-left:4px solid var(--green-500);margin-top:6px">
				💰 ${__("Customer ka khula paisa")}: <b>${format_currency(p.credit)}</b>
				<div class="vs-muted"><small>${__("Pehle aaya advance / zyada paisa jo kisi project ya bill se nahi juda")}</small></div>
				<button class="btn btn-success btn-sm vs-plink" data-p="${i}" style="margin-top:4px">📎 ${__("Is project se jorein")}</button></div>` : "";
			const nl = (p.lines || []).length;
			const ibtn = p.received && p.can_fill ? `<button class="btn btn-primary btn-sm vs-ifill" data-p="${i}">📝 ${__("Design aur rate bharein")}</button>
				<button class="btn btn-default btn-sm vs-iedit" data-p="${i}">✏️ ${__("Maal badlein")}</button>
				${p.can_drop ? `<button class="btn btn-default btn-sm vs-idrop" data-p="${i}">🗑 ${__("Maal wapis / kaam nahi hua")}</button>` : ""}` : "";
			return `<div class="vs-pc vs-tone-${this.proj_status(p).tone}">
				${this.proj_head(p)}
				<div class="vs-pc-body">
					${this.steps_html(p)}
					${this.money_html(p)}
					${shbtn}
					${credit_html}
					${(p.warnings || []).map((w) => `<div class="vs-warn-txt">⚠ ${this.esc(w)}</div>`).join("")}
					${p.received ? this.received_html(p.received) : ""}
					${nl ? `<div class="vs-pc-lbl">${__("Kaam")} (${nl})</div>` : ""}
					${allbtn}
					${lines}
				</div>
				${dbtn || bbtn || cbtn || pbtn || ebtn || ibtn || p.can_undo ? `<div class="vs-pc-foot vs-btns">${ibtn} ${pbtn} ${dbtn} ${bbtn} ${cbtn} ${ebtn}
					${p.can_undo ? `<button class="btn btn-default btn-sm vs-undo" data-p="${i}">↩️ ${__("Wapis kholein")}</button>` : ""}</div>` : ""}
				<div class="vs-pc-end">${__("Project khatam")}: ${this.UR && p.customer_ur ? this.esc(p.customer_ur) : this.esc(p.customer_name || p.customer)} &middot; ${this.esc(p.project)}</div></div>`;
		}).join(""));
		$list.find(".vs-complete").on("click", (e) => {
			const p = rows[cint($(e.currentTarget).attr("data-p"))];
			const l = p.lines[cint($(e.currentTarget).attr("data-l"))];
			this.target = Object.assign({}, p, { line: l });
			this.waste = {};
			this.view = "complete";
			this.render();
		});
		$list.find(".vs-close").on("click", (e) => this.close_project(rows[cint($(e.currentTarget).attr("data-p"))]));
		$list.find(".vs-fclose").on("click", (e) => this.force_close(rows[cint($(e.currentTarget).attr("data-p"))], reload));
		$list.find(".vs-pbdel").on("click", (e) => {
			const el = $(e.currentTarget), name = el.attr("data-n"), draft = cint(el.attr("data-d")) === 0;
			const tot = flt(el.attr("data-t")), paid = tot - flt(el.attr("data-o"));
			const msg = draft ? __("Draft bill {0} ({1}) delete ho jayega.", [name, format_currency(tot)])
				: __("Bill {0} ({1}) cancel ho jayega.", [name, format_currency(tot)])
					+ (paid > 0.99 ? "<br>" + __("Is par aayi payment {0} bill se hat kar customer ke khule paise ban jayegi.", [format_currency(paid)]) : "")
					+ "<br>" + __("Bill mein diya gaya maal (agar tha) wapis stock mein aa jayega.");
			frappe.confirm(`<b>${msg}</b><br>${__("Pakka?")}`, () =>
				frappe.call({ method: VS_API + "cancel_project_bill", args: { invoice: name }, freeze: true }).then((r) => {
					if (!r.message) return;
					frappe.show_alert({ message: r.message.done === "deleted" ? __("Bill {0} delete ho gaya", [name]) : __("Bill {0} cancel ho gaya", [name]), indicator: "orange" }, 6);
					if (reload) reload(); else this.render();
				}));
		});
		$list.find(".vs-ppay").on("click", (e) => this.project_pay(rows[cint($(e.currentTarget).attr("data-p"))]));
		$list.find(".vs-plink").on("click", (e) => {
			const p = rows[cint($(e.currentTarget).attr("data-p"))];
			this.link_dialog(p.customer, () => (reload ? reload() : this.render()), { project: p.project, project_name: p.project_name });
		});
		$list.find(".vs-allscan").on("click", (e) => {
			const p = rows[cint($(e.currentTarget).attr("data-p"))];
			const pool = p.lines.filter((l) => l.can_scan);
			this.mode = "project";
			this.target = Object.assign({}, p, { line: pool[0], all: pool });
			this.lines = [];
			this.view = "scan";
			this.render();
		});
		$list.find(".vs-alldone").on("click", (e) => {
			const p = rows[cint($(e.currentTarget).attr("data-p"))];
			const pool = p.lines.filter((l) => l.can_scan);
			const bundles = [].concat(...pool.map((l) => l.bundles || []));
			this.mode = "project";
			this.target = Object.assign({}, p, { all: pool, line: { all: true, bundles, text: [__("Poora project")], item_code: "", qty: 0, uom: "" } });
			this.waste = {};
			this.view = "complete";
			this.render();
		});
		$list.find(".vs-pdisc").on("click", (e) => this.project_discount(rows[cint($(e.currentTarget).attr("data-p"))], reload));
		$list.find(".vs-deliver").on("click", (e) => {
			this.target = rows[cint($(e.currentTarget).attr("data-p"))];
			this.view = "deliver";
			this.render();
		});
		$list.find(".vs-askdel").on("click", (e) => {
			const p = rows[cint($(e.currentTarget).attr("data-p"))];
			frappe.confirm(`<b>${__("Is project ke paise baqi hain.")}</b><br>${__("Deliver karne ke liye owner ki ijazat chahiye. Ijazat maangein?")}`, () =>
				frappe.call({ method: VS_API + "request_delivery", args: { project: p.project }, freeze: true }).then((r) => {
					if (!r.message) return;
					frappe.show_alert({ message: __("Owner se ijazat maang li. Jawab aane par notification aayegi."), indicator: "orange" }, 6);
					if (reload) reload();
				}));
		});
		$list.find(".vs-billsub").on("click", (e) => {
			const name = $(e.currentTarget).attr("data-b"), tot = flt($(e.currentTarget).attr("data-t"));
			frappe.confirm(__("Bill {0} poori raqam {1} par submit hoga. Pakka?", [name, format_currency(tot)]), () =>
				frappe.call({ method: VS_API + "submit_project_bill", args: { invoice: name }, freeze: true }).then((r) => {
					if (!r.message) return;
					frappe.show_alert({ message: __("Bill {0} submit ho gaya. Baqi: {1}", [r.message.name, format_currency(r.message.outstanding)]), indicator: "green" }, 6);
					if (reload) reload();
				}));
		});
		$list.find(".vs-ifill").on("click", (e) => this.fill_project(rows[cint($(e.currentTarget).attr("data-p"))], false));
		$list.find(".vs-iedit").on("click", (e) => this.fill_project(rows[cint($(e.currentTarget).attr("data-p"))], true));
		$list.find(".vs-idrop").on("click", (e) => {
			const p = rows[cint($(e.currentTarget).attr("data-p"))];
			frappe.confirm(`<b>${this.esc(p.customer_name)}</b>: ${__("ye project band ho jayega (customer ne maal wapis le liya ya kaam nahi karwaya). Pakka?")}`, () =>
				frappe.call({ method: VS_API + "drop_intake", args: { project: p.project }, freeze: true }).then((r) => {
					if (!r.message) return;
					frappe.show_alert({ message: __("Project band ho gaya"), indicator: "orange" }, 5);
					if (this.view === "proj") { this.view = "phist"; this.render(); } else if (reload) reload();
				}));
		});
		$list.find(".vs-undo").on("click", (e) => this.undo_dialog(rows[cint($(e.currentTarget).attr("data-p"))], reload));
		$list.find(".vs-matfix").on("click", (e) => {
			const p = rows[cint($(e.currentTarget).attr("data-p"))];
			this.material_dialog(p.lines[cint($(e.currentTarget).attr("data-l"))], reload);
		});
		$list.find(".vs-pedit").on("click", (e) => this.edit_project(rows[cint($(e.currentTarget).attr("data-p"))].project));
		$list.find(".vs-pbsh").on("click", (e) => this.share($(e.currentTarget).attr("data-n"), $(e.currentTarget).attr("data-h")));
		$list.find(".vs-vgive").on("click", (e) => {
			const p = rows[cint($(e.currentTarget).attr("data-p"))];
			const l = p.lines[cint($(e.currentTarget).attr("data-l"))];
			this.mode = "project";
			this.target = Object.assign({}, p, { line: l });
			this.lines = [];
			this.view = "scan";
			this.render();
		});
		$list.find(".vs-pick-line").on("click", (e) => {
			const p = rows[cint($(e.currentTarget).attr("data-p"))];
			const l = p.lines[cint($(e.currentTarget).attr("data-l"))];
			this.mode = "project";
			this.target = Object.assign({}, p, { line: l });
			this.lines = [];
			this.view = "scan";
			this.render();
		});
	}

	undo_dialog(p, reload) {
		// owner: take the delivery back, or open the finished job too so its material can be corrected
		frappe.call({ method: VS_API + "undo_info", args: { project: p.project }, freeze: true }).then((r) => {
			const m = r.message;
			if (!m) return;
			const dl = m.deliveries || [], jobs = m.jobs || [], muted = "color:var(--text-muted)";
			// delivered before any veneer was put on it: once the delivery is back, the line can be scanned
			const nojob = (p.lines || []).filter((l) => l.has_bom && !(l.work_orders || []).length);
			const box = "border:1px solid var(--border-color);border-radius:8px;padding:8px 10px;margin-bottom:6px";
			const d = new frappe.ui.Dialog({ title: __("Wapis kholein: {0}", [this.esc(p.project)]), fields: [{ fieldtype: "HTML", fieldname: "h" }] });
			const $h = d.fields_dict.h.$wrapper;
			$h.html(`<div style="max-height:70vh;overflow-y:auto">
				${dl.length && nojob.length ? `<div style="${box}">⚠ ${__("In par abhi koi maal nahi dala gaya")}: <b>${nojob.map((l) => this.esc((l.text || [])[0] || l.item_code)).join(", ")}</b><br>
					<small>${__("Delivery wapis karein, phir 'Maal add (scan)' se veneer aur waste dalein.")}</small></div>` : ""}
				${jobs.length ? `<div style="font-weight:600;margin-bottom:6px">${__("Kaunsa kaam theek karna hai?")}</div>` : ""}
				${jobs.map((j, k) => `<label style="${box};display:flex;gap:10px;align-items:flex-start;font-weight:normal;${j.can ? "" : "opacity:.6"}">
					<input type="checkbox" class="vs-uj" data-k="${k}" ${j.can ? "checked" : "disabled"} style="margin-top:4px">
					<span><b>${this.esc(j.text)}</b><br><small style="${muted}">${this.esc(j.item)} &middot; ${this.esc(j.work_order)}</small>
						${j.bundles.map((b) => `<br><small>${this.esc(b.item_code)} ${b.bundle_id ? `#${this.esc(b.bundle_no || b.bundle_id)}: ${this.num(b.pieces)} pcs &middot; ` : ""}${this.num(b.sqft)} sqft</small>`).join("")}
						${j.waste ? `<br><small>${__("Waste wapis aaya tha")}: ${this.num(j.waste)} sqft</small>` : ""}
						${j.can ? "" : `<br><small>${__("Purana Work Order, bundles scan nahi hue: yahan se nahi khulta")}</small>`}</span></label>`).join("")}
				${dl.length ? `<div style="font-weight:600;margin:10px 0 6px">${__("Delivery jo wapis hogi")}</div>${dl.map((x) => `<div style="${box}"><b>${this.esc(x.name)}</b> &middot; ${frappe.datetime.str_to_user(x.date)}
					<br><small style="${muted}">${x.lines.map((t) => this.esc(t)).join(", ")}</small></div>`).join("")}` : ""}
				<div style="${muted};margin:8px 0"><small>${__("Bill aur payment nahi badlenge. Dobara mukammal aur deliver karne par entries us din ki tareekh par hongi.")}</small></div>
				<div style="display:flex;flex-direction:column;gap:8px">
					${jobs.some((j) => j.can) ? `<button class="btn btn-warning vs-uall">${__("Kaam wapis kholein (delivery samet)")}</button>` : ""}
					${dl.length ? `<button class="btn btn-default vs-udel">${jobs.length ? __("Sirf delivery wapis") : __("Delivery wapis kholein")}</button>` : ""}
					${!dl.length && m.status === "Completed" ? `<button class="btn btn-default vs-udel">${__("Sirf project dobara Open karein")}</button>` : ""}</div></div>`);
			const run = (list, msg) => frappe.confirm(msg, () =>
				frappe.call({ method: VS_API + "reopen_project", args: { project: p.project, jobs: JSON.stringify(list) }, freeze: true, freeze_message: __("Wapis khul raha hai...") }).then((q) => {
					const o = q.message;
					if (!o) return;
					d.hide();
					const waste = (o.jobs || []).filter((x) => x.waste);
					frappe.msgprint({ title: __("Project wapis khul gaya"), indicator: "green", message:
						((o.jobs || []).length ? `${__("Ab kaam ki line par:")}<br>• <b>${__("Maal add (scan)")}</b>: ${__("aur veneer dalein")}<br>• <b>${__("Maal theek karein")}</b>: ${__("ghatayein ya hatayein")}<br>${__("Phir 'Kaam ho gaya?' aur 'Delivery ho gayi?' dobara dabayein.")}`
							: nojob.length ? __("Ab kaam ki line par 'Maal add (scan)' se veneer aur waste dalein, phir 'Kaam ho gaya?' aur 'Delivery ho gayi?' dabayein.")
							: __("Ab 'Delivery ho gayi?' dobara dabayein jab maal jaye."))
						+ (waste.length ? `<br><br>⚠ <b>${__("Pehle ye waste likha tha, mukammal karte waqt dobara likhein:")}</b><br>${waste.map((x) => `${this.esc(x.waste_note)} = ${this.num(x.waste)} sqft`).join("<br>")}` : "") });
					if (reload) reload(); else this.render();
				}));
			$h.on("click", ".vs-uall", () => {
				const list = $h.find(".vs-uj:checked").toArray().map((el) => jobs[cint($(el).attr("data-k"))].work_order);
				if (!list.length) { frappe.msgprint(__("Kam az kam ek kaam chunein.")); return; }
				run(list, __("{0} kaam wapis khulenge: un ka veneer stock mein wapis aa kar isi project ke liye rakha rahega. Pakka?", [list.length]));
			});
			$h.on("click", ".vs-udel", () => run([], dl.length ? __("Delivery cancel hogi aur maal stock mein wapis aayega. Pakka?") : __("Project dobara Open hoga. Pakka?")));
			d.show();
		});
	}

	material_dialog(l, reload) {
		// correct the veneer on a job that is not finished yet: fewer pieces, or take a bundle off
		const wo = (l.work_orders || []).find((w) => w.docstatus === 0), rows = l.bundles || [], left = rows.map((b) => (b.bundle_id ? flt(b.pieces) : flt(b.sqft)));
		const d = new frappe.ui.Dialog({ title: __("Maal theek karein"), fields: [{ fieldtype: "HTML", fieldname: "h" }],
			primary_action_label: __("Save"), primary_action: () => {
				const out = {};
				let bad = false;
				rows.forEach((b, k) => {
					const v = flt($h.find(`.vs-mfq[data-k="${k}"]`).val(), 3);
					if (v < 0 || v > left[k] + 0.0005) bad = true;
					if (Math.abs(v - left[k]) > 0.0005) out[b.name] = v;
				});
				if (bad) { frappe.msgprint(__("Yahan sirf kam kar sakte hain. Zyada karna ho to 'Maal add (scan)' se dalein.")); return; }
				if (!Object.keys(out).length) { d.hide(); return; }
				frappe.call({ method: VS_API + "edit_job_material", args: { work_order: wo.name, rows: JSON.stringify(out) }, freeze: true }).then((r) => {
					if (!r.message) return;
					d.hide();
					frappe.show_alert({ message: __("Maal theek ho gaya"), indicator: "green" }, 5);
					if (reload) reload(); else this.render();
				});
			} });
		const $h = d.fields_dict.h.$wrapper;
		$h.html(`<div>${(l.text || []).slice(0, 1).map((t) => `<b>${this.esc(t)}</b>`).join("")} <small style="color:var(--text-muted)">${this.esc(wo.name)}</small></div>
			${rows.map((b, k) => `<div style="border:1px solid var(--border-color);border-radius:8px;padding:8px 10px;margin-top:6px">
				<div>${this.esc(b.item_code)} ${b.bundle_id ? `<b>#${this.esc(b.bundle_no || b.bundle_id)}</b>` : ""} <small style="color:var(--text-muted)">${this.esc(b.size || "")} &middot; ${this.num(b.sqft)} sqft</small></div>
				<div style="display:flex;gap:8px;align-items:center;margin-top:6px"><input class="form-control vs-mfq" data-k="${k}" inputmode="decimal" value="${left[k]}" style="width:90px">
					<span>${b.bundle_id ? __("pieces") : "sqft"}</span><button class="btn btn-xs btn-danger vs-mfx" data-k="${k}" style="margin-left:auto">${__("Hata dein")}</button></div></div>`).join("")}
			<div style="color:var(--text-muted);margin-top:8px"><small>${__("Aur veneer dalna ho to 'Maal add (scan)' use karein.")}</small></div>`);
		$h.on("click", ".vs-mfx", (e) => { const $q = $h.find(`.vs-mfq[data-k="${$(e.currentTarget).attr("data-k")}"]`); $q.val(0); });
		d.show();
	}

	project_pay(p) {
		// owner: payment straight from the project - into its bill, or as an advance on its Sales Order
		frappe.call({ method: VS_API + "project_payment_target", args: { project: p.project }, freeze: true }).then((r) => {
			const m = r.message;
			if (!m) return;
			const go = (bill) => {
				this.bill = bill;
				this.pay_back = { project: p.project, view: this.view };
				this.pay_state = null;
				this.view = "pay";
				this.render();
			};
			if (m.kind === "advance") {
				go({ kind: "advance", name: m.sales_order, customer: m.customer, customer_name: m.customer_name, outstanding: m.due, pending_amount: 0 });
				return;
			}
			const bills = m.bills || [];
			if (bills.length === 1) { go(Object.assign({ kind: "bill" }, bills[0])); return; }
			const d = new frappe.ui.Dialog({ title: __("Kaun se bill ki payment?"), fields: [{ fieldtype: "HTML", fieldname: "h" }] });
			d.fields_dict.h.$wrapper.html(bills.map((b, i) => `<div class="vs-card vs-tap vs-pb" data-i="${i}"><b>${this.esc(b.name)}</b> &middot; ${frappe.datetime.str_to_user(b.date)}
				<div>${__("Bill")} ${format_currency(b.total)} &middot; ${__("Baqi")} <b>${format_currency(b.outstanding)}</b></div></div>`).join(""));
			d.$wrapper.find(".vs-pb").on("click", (e) => { d.hide(); go(Object.assign({ kind: "bill" }, bills[cint($(e.currentTarget).attr("data-i"))])); });
			d.show();
		});
	}

	project_discount(p, reload) {
		// owner: discount on the project, taken off its bill (a draft bill is submitted at full value first)
		const due = p.money ? flt(p.money.due) : 0;
		const draft = (p.draft_bills || []).length && (p.unbilled || []).length;
		frappe.prompt({ fieldtype: "Currency", fieldname: "amount", label: __("Discount kitna? (baqi {0})", [format_currency(due)]), reqd: 1 }, (v) => {
			const amt = flt(v.amount);
			if (amt <= 0 || amt > due + 0.99) { frappe.msgprint(__("Discount 0 se zyada aur baqi raqam tak hona chahiye.")); return; }
			const msg = `${__("Discount")}: <b>${format_currency(amt)}</b> ${__("project")} ${this.esc(p.project)}`
				+ (draft ? `<br>${__("Bill abhi Draft hai: pehle poori raqam par submit hoga, phir discount lagega.")}` : "")
				+ `<br>${__("Is ke baad baqi")}: <b>${format_currency(due - amt)}</b>`;
			frappe.confirm(msg, () =>
				frappe.call({ method: VS_API + "project_discount", args: { project: p.project, amount: amt, submit_draft: draft ? 1 : 0 }, freeze: true }).then((r) => {
					if (!r.message) return;
					frappe.show_alert({ message: __("Discount lag gaya. Ab baqi: {0}", [format_currency(r.message.due)]), indicator: "green" }, 6);
					if (reload) reload();
				}));
		}, __("Project Discount"), __("Aage"));
	}

	pay_done() {
		const b = this.pay_back;
		this.pay_back = null;
		this.pay_state = null;
		if (b && b.npdone) { this.view = "npdone"; this.render(); return; }
		if (b && b.project) { this.open_project(b.project); return; }
		this.view = "history";
		this.render();
	}

	// ------------------------------------------------------------ projects history
	view_phist() {
		this.phist = this.phist || { txt: "", show: "all" };
		const chips = [["all", __("Sab")], ["open", __("Chal rahe")], ["delivery", __("Delivery baqi")], ["complete", __("Complete")]]
			.concat(this.is_manager() ? [["due", __("Paise baqi")]] : []);
		this.$root.html(`
			<div class="vs-bar"><button class="btn btn-default btn-sm vs-back">&larr; ${__("Wapis")}</button><b>${__("Projects History")}</b></div>
			<button class="btn btn-default vs-newproj">➕ ${__("Naya Project")}</button>
			<input type="search" class="form-control vs-search" placeholder="${__("Naam, phone ya project no.")}" value="${this.esc(this.phist.txt)}">
			<div class="vs-chips">${chips.map(([k, l]) => `<button class="btn btn-xs ${this.phist.show === k ? "btn-primary" : "btn-default"} vs-chip" data-k="${k}">${l}</button>`).join("")}</div>
			<div class="vs-list"><div class="vs-muted">${__("Load ho raha hai...")}</div></div>
			<button class="btn btn-default vs-more" style="width:100%;display:none">${__("Aur dikhayein")}</button>`);
		this.$root.find(".vs-back").on("click", () => { this.view = "home"; this.render(); });
		const $s = this.$root.find(".vs-search");
		let t = null;
		$s.on("input", () => { clearTimeout(t); t = setTimeout(() => { this.phist.txt = $s.val(); this.load_phist(true); }, 350); });
		this.$root.find(".vs-chip").on("click", (e) => { this.phist.show = $(e.currentTarget).attr("data-k"); this.render(); });
		this.$root.find(".vs-newproj").on("click", () => this.start_newproj("phist"));
		this.$root.find(".vs-more").on("click", () => this.load_phist(false));
		this.load_phist(true);
	}

	load_phist(fresh) {
		const st = this.phist;
		if (fresh) { st.rows = []; st.next = 0; }
		const $list = this.$root.find(".vs-list"), $more = this.$root.find(".vs-more");
		$more.prop("disabled", true);
		frappe.call({ method: VS_API + "projects_history", args: { txt: st.txt, show: st.show, start: st.next || 0 } }).then((r) => {
			const m = r.message || {};
			st.rows = (st.rows || []).concat(m.rows || []);
			st.next = m.next;
			$more.toggle(m.next != null).prop("disabled", false);
			if (!st.rows.length) { $list.html(`<div class="vs-muted">${__("Kuch nahi mila.")}</div>`); return; }
			$list.html(st.rows.map((p, i) => `<div class="vs-pc vs-pc-tap vs-pcard vs-tone-${this.proj_status(p).tone}" data-i="${i}">
				${this.proj_head(p)}
				<div class="vs-pc-body">
					${this.steps_html(p)}
					${this.money_html(p)}
					${(p.warnings || []).length ? `<div class="vs-warn-txt">⚠ ${__("{0} cheez(ein) adhoori", [p.warnings.length])}</div>` : ""}
					<div class="vs-pc-open">${__("Kholein")} &rsaquo;</div>
				</div>
			</div>`).join(""));
			$list.find(".vs-pcard").on("click", (e) => this.open_project(st.rows[cint($(e.currentTarget).attr("data-i"))].project));
		});
	}

	open_project(project) {
		frappe.call({ method: VS_API + "get_project", args: { project }, freeze: true }).then((r) => {
			if (!r.message) return;
			this.proj = r.message;
			this.mode = "project";
			this.view = "proj";
			this.render();
		});
	}

	view_proj() {
		this.$root.html(`
			<div class="vs-bar"><button class="btn btn-default btn-sm vs-back">&larr; ${__("Wapis")}</button><b>${this.esc(this.proj.project)}</b></div>
			<div class="vs-list"></div>`);
		this.$root.find(".vs-back").on("click", () => { this.view = "phist"; this.render(); });
		this.render_projects(this.$root.find(".vs-list"), [this.proj], () => this.open_project(this.proj.project));
	}

	phone_btn(c, k) {
		// the customer's main number (+ how many more) with a pencil; without one, a button to add it. Not for the walk-in customer.
		if (/^walk/i.test(c.name || "")) return "";
		const n = c.phones || [];
		return n.length ? `<button class="btn btn-xs btn-default vs-cph" data-k="${k}">📞 ${this.esc(n[0])}${n.length > 1 ? ` +${n.length - 1}` : ""} ✎</button>`
			: `<button class="btn btn-xs btn-warning vs-cph" data-k="${k}">📞 ${__("Number add karein")}</button>`;
	}

	cust_id(c) {
		// the ID beside the name, unless it only repeats the name or the number shown on the button
		return [c.customer_name, (c.phones || [])[0]].some((v) => (v || "").trim() === (c.name || "").trim()) ? "" : `<span class="vs-muted">${this.esc(c.name)}</span>`;
	}

	phone_clean(v) {
		// 03001234567 from any way of writing it (+92 300..., 0300-...); "" when the digits are not complete
		let x = (v || "").replace(/\D/g, "").replace(/^0092/, "");
		if (x.startsWith("92") && x.length === 12) x = x.slice(2);
		if (x.length === 10 && x.startsWith("3")) x = "0" + x;
		return /^03\d{9}$/.test(x) ? x : "";
	}

	phone_hint(v) {
		// while typing: how many digits are still missing, or too many
		if (!(v || "").trim()) return "";
		if (this.phone_clean(v)) return `<span style="color:var(--green-600)">✓ ${__("11 hinse poore")}</span>`;
		const x = v.replace(/\D/g, "").replace(/^(0092|92)(?=3)/, "0").replace(/^3/, "03"), n = x.length;
		const t = !x.startsWith("03") && n >= 2 ? __("Number 03 se shuru hona chahiye")
			: n < 11 ? __("{0} hinse likhe, {1} aur chahiye", [n, 11 - n]) : __("{0} hinse zyada hain", [n - 11]);
		return `<span style="color:var(--red-600)">${t}</span>`;
	}

	phone_confirm(name, nums, go) {
		// read the number back before it is saved, in groups so it is easy to compare
		frappe.confirm(`<div>${this.esc(name)}</div>${nums.map((x) => `<div style="font-size:24px;font-weight:700;letter-spacing:1px;margin:8px 0" dir="ltr">${this.esc(x.slice(0, 4))} ${this.esc(x.slice(4, 7))} ${this.esc(x.slice(7))}</div>`).join("")}
			<div>${nums.length > 1 ? __("Yehi numbers hain?") : __("Yehi number hai?")}</div>`, go);
	}

	phone_dialog(c, done) {
		// all numbers of one customer: the main one gets the bills on WhatsApp; any of them finds this account
		let list = (c.phones || []).slice();
		const manager = this.is_manager(), had = list.slice();
		const d = new frappe.ui.Dialog({ title: __("Numbers: {0}", [this.esc(c.customer_name || c.name)]), fields: [{ fieldtype: "HTML", fieldname: "h" }],
			primary_action_label: __("Save"), primary_action: () => {
				const more = ($h.find(".vs-phin").val() || "").trim();
				if (more && !add()) return;
				if (!list.length) { frappe.msgprint(__("Kam az kam ek number likhein.")); return; }
				const send = () => frappe.call({ method: VS_API + "save_customer_phones", args: { customer: c.name, phones: JSON.stringify(list) }, freeze: true }).then((r) => {
					const m = r.message;
					if (!m) return;
					if (m.taken) {
						list = list.filter((x) => x !== m.taken.phone);
						draw();
						$h.find(".vs-pherr").html(`<b>${this.esc(m.taken.phone)}</b> ${__("pehle se")} <b>${this.esc(m.taken.customer_name)}</b> (${this.esc(m.taken.name)}) ${__("ka hai, is liye save nahi hua. Ho sakta hai ek hi banday ke do khatay hon.")}`);
						return;
					}
					d.hide();
					c.phones = m.phones;
					c.name = m.name;  // the main number is his ID
					frappe.show_alert({ message: __("Number save ho gaye"), indicator: "green" }, 5);
					done();
				});
				const fresh = list.filter((x) => !had.includes(x));
				if (fresh.length) this.phone_confirm(c.customer_name || c.name, fresh, send); else send();
			} });
		const $h = d.fields_dict.h.$wrapper;
		const err = (t) => $h.find(".vs-pherr").text(t || "");
		const add = () => {
			const x = this.phone_clean($h.find(".vs-phin").val());
			if (!x) { $h.find(".vs-pherr").html(this.phone_hint($h.find(".vs-phin").val()) || __("Number likhein, jaise 03001234567")); return false; }
			if (!list.includes(x)) list.push(x);
			$h.find(".vs-phin").val("");
			err();
			draw();
			return true;
		};
		const draw = () => $h.find(".vs-phl").html(list.map((x, k) => `<div style="display:flex;gap:6px;align-items:center;border:1px solid var(--border-color);border-radius:8px;padding:8px 10px;margin-bottom:6px">
			<b style="flex:1">${this.esc(x)}</b>
			${k === 0 ? `<small style="color:var(--green-600)">✓ ${__("Main (ID, WhatsApp)")}</small>` : manager || !had.length ? `<button class="btn btn-xs btn-default vs-phm" data-k="${k}">${__("Main banayein")}</button>` : ""}
			${manager || !had.includes(x) ? `<button class="btn btn-xs btn-danger vs-phx" data-k="${k}">&times;</button>` : ""}</div>`).join("")
			|| `<div style="color:var(--text-muted);margin-bottom:6px">${__("Abhi koi number nahi.")}</div>`);
		$h.html(`<div class="vs-phl"></div><div style="display:flex;gap:6px"><input class="form-control vs-phin" inputmode="tel" placeholder="${__("Naya number, jaise 03001234567")}">
			<button class="btn btn-default vs-pha" style="white-space:nowrap">+ ${__("Aur number")}</button></div><div class="vs-pherr" style="color:var(--red-600);margin-top:8px"></div>`);
		draw();
		$h.on("click", ".vs-pha", add);
		$h.on("input", ".vs-phin", (e) => $h.find(".vs-pherr").html(this.phone_hint(e.target.value)));
		$h.on("click", ".vs-phm", (e) => { const x = list.splice(cint($(e.currentTarget).attr("data-k")), 1)[0]; list.unshift(x); draw(); });
		$h.on("click", ".vs-phx", (e) => { list.splice(cint($(e.currentTarget).attr("data-k")), 1); draw(); });
		d.show();
	}

	render_customers($list, rows) {
		$list.html(rows.map((c, i) => `<div class="vs-card vs-tap" data-i="${i}">
			<b>${this.cname(c.customer_name, c.customer_ur)}</b> ${this.cust_id(c)} ${this.phone_btn(c, i)}
			${flt(c.credit) > 0.99 ? ` <span class="indicator-pill green">${__("Credit")} ${format_currency(c.credit)}</span>` : ""}
			${flt(c.advance) > 0.99 ? ` <span class="indicator-pill blue">${__("Project advance")} ${format_currency(c.advance)}</span>` : ""}</div>`).join(""));
		$list.find(".vs-cph").on("click", (e) => {
			e.stopPropagation(); // the number, not picking the customer
			this.phone_dialog(rows[cint($(e.currentTarget).attr("data-k"))], () => this.render_customers($list, rows));
		});
		$list.find(".vs-tap").on("click", (e) => {
			this.target = rows[cint($(e.currentTarget).attr("data-i"))];
			this.lines = [];
			this.view = "scan";
			this.render();
		});
	}

	target_html() {
		if (this.mode === "project" && this.target.all) {
			const t = this.target;
			return `<div class="vs-target vs-blue-bg">
				<div><b>${__("Project")}: ${this.cname(t.customer_name, t.customer_ur)}</b> <span>${this.esc(t.customer)}</span></div>
				<div>${this.esc(t.project)} &middot; ${this.esc(t.project_name)}</div>
				<div class="vs-target-line">${__("Poora project")} (${t.all.length} ${__("kaam")}):</div>
				<div><small>${t.all.map((l) => `${this.esc((l.text || [])[0] || l.item_code)} &middot; ${this.num(l.qty)} ${this.esc(l.uom)}`).join("<br>")}</small></div></div>`;
		}
		if (this.mode === "project") {
			const t = this.target;
			return `<div class="vs-target vs-blue-bg">
				<div><b>${__("Project")}: ${this.cname(t.customer_name, t.customer_ur)}</b> <span>${this.esc(t.customer)}</span></div>
				<div>${this.esc(t.project)} &middot; ${this.esc(t.project_name)}</div>
				<div class="vs-target-line">${t.line.text.map((x) => this.esc(x)).join("<br>")}</div>
				<div><small>${this.esc(t.line.item_code)} &middot; ${this.num(t.line.qty)} ${this.esc(t.line.uom)} &middot; ${this.esc(t.line.so)}</small></div></div>`;
		}
		const cr = flt(this.target.credit), ad = flt(this.target.advance);
		const owner = frappe.user.has_role("System Manager");
		return `<div class="vs-target vs-green-bg"><div><b>${__("Sale")}: ${this.cname(this.target.customer_name, this.target.customer_ur)}</b> <span>${this.esc(this.target.name)}</span>
				${this.edit ? ` <button class="btn btn-xs btn-default vs-chcust">${__("Customer badlein")}</button>` : ""}</div>
			${cr > 0.99 ? `<div>${__("Customer ka credit")}: <b>${format_currency(cr)}</b>${owner
				? `${flt(this.target.refundable) > 0.99 ? ` <button class="btn btn-xs btn-default vs-refund">${__("Wapis bhejein")}</button>` : ""} <button class="btn btn-xs btn-default vs-link">${__("Project/Bill se jorein")}</button>` : ""}</div>` : ""}
			${ad > 0.99 ? `<div><small>${__("Project advance")}: ${format_currency(ad)}</small></div>` : ""}</div>`;
	}

	// ------------------------------------------------------------ scan
	view_scan() {
		const tot = this.lines.reduce((a, l) => a + flt(l.sqft), 0);
		this.$root.html(`
			<div class="vs-bar"><button class="btn btn-default btn-sm vs-back">&larr; ${this.edit ? __("Wapis") : __("Badlein")}</button><b>${this.edit
				? `✏️ ${__("Edit")}: ${this.esc(this.edit.name)}` : __("Bundles scan karein")}</b></div>
			${this.edit ? `<div class="vs-muted" style="margin-bottom:6px">${this.edit.docstatus === 1 ? __("Submit hua bill: save par purana cancel ho kar naya banega, payment us par jur jayegi.")
				: __("Bundle hatayein (×), pieces badlein (Badlein) ya naya bundle scan karein.")}</div>` : ""}
			${this.target_html()}
			<button class="btn vs-big vs-dark vs-scan">${__("Scan Bundle")}<small>${__("Camera se sticker ka QR")}</small></button>
			<div class="vs-manual"><input type="text" inputmode="numeric" class="form-control vs-code" placeholder="${__("Bundle ID ya bundle number (jaise 7)")}">
				<button class="btn btn-default vs-open">${__("Kholein")}</button></div>
			${this.mode === "project" && this.target.line && this.target.line.veneer ? `<div class="vs-muted" style="margin-top:6px">${__("Is line ki lakdi ke bundles scan karein: ye pieces customer ko jayenge.")}</div>`
				: `<button class="btn btn-default vs-addwaste" style="width:100%;margin-top:6px">+ ${__("Waste se (bina bundle)")}</button>`}
			<div class="vs-sub">${__("Is dafa ke bundles")} (${this.lines.length})</div>
			${this.lines.length ? this.lines_table(true) : `<div class="vs-muted">${__("Abhi koi bundle nahi.")}</div>`}
			${this.lines.length ? `<div class="vs-total">${__("Total")}: ${this.num(tot)} sqft</div>
				<button class="btn vs-big vs-blue vs-next">${__("Aagay: Confirm")}</button>` : ""}`);
		this.$root.find(".vs-back").on("click", () => {
			if (this.edit) {
				frappe.confirm(__("Edit chhor dein? Kuch nahi badlega."), () => { this.lines = []; this.edit = null; this.view = "history"; this.render(); });
				return;
			}
			const go = () => { this.lines = []; this.view = "pick"; this.render(); };
			if (this.lines.length) frappe.confirm(__("Scan kiye bundles hat jayenge. Project/customer badlein?"), go);
			else go();
		});
		this.$root.find(".vs-chcust").on("click", () => this.change_customer());
		this.$root.find(".vs-scan").on("click", () => this.open_camera());
		const upd = (c) => { this.target.credit = c.loose; this.target.refundable = c.free; this.target.advance = c.advance; this.render(); };
		this.$root.find(".vs-refund").on("click", () => this.refund_dialog(this.target.name, flt(this.target.refundable), upd));
		this.$root.find(".vs-link").on("click", () => this.link_dialog(this.target.name, upd));
		const open = () => { const v = this.$root.find(".vs-code").val(); if (v) this.lookup(v); };
		this.$root.find(".vs-open").on("click", open);
		this.$root.find(".vs-code").on("keydown", (e) => { if (e.key === "Enter") open(); });
		this.bind_line_actions();
		this.$root.find(".vs-addwaste").on("click", () => {
			if (this.mode === "sale") return this.add_waste_sale();
			frappe.prompt([
				{ fieldtype: "Data", fieldname: "wood", label: __("Lakri (jaise White Ash)") },
				{ fieldtype: "Float", fieldname: "sqft", label: __("Kitni SQFT waste lagi"), reqd: 1 },
			], (v) => {
				if (flt(v.sqft) <= 0) return;
				this.lines.push({ waste: true, wood: v.wood || "", pieces: 0, sqft: flt(v.sqft, 3),
					info: { item_name: __("Waste Veneer") + (v.wood ? " (" + v.wood + ")" : ""), bundle_no: "Waste", bundle_id: "", L: "-", W: "-" } });
				this.render();
			}, __("Waste se veneer"), __("Add"));
		});
		this.$root.find(".vs-next").on("click", () => { this.view = "confirm"; this.render(); });
	}

	add_waste_sale() {
		// waste sold to a customer: the bill shows only the wood and the sizes, never that it is waste
		const parse = (txt) => {
			const sizes = [], bad = [];
			(txt || "").split(/\n+/).map((x) => x.trim()).filter(Boolean).forEach((ln) => {
				const p = ln.split(/\s*[x×*X]\s*/);
				const L = this.parse_inch(p[0]), W = this.parse_inch(p[1]), pcs = flt(p[2]);
				if (p.length === 3 && L > 0 && W > 0 && pcs > 0) sizes.push({ Ls: p[0].trim(), Ws: p[1].trim(), L, W, pcs });
				else bad.push(ln);
			});
			return { sizes, bad, sqft: flt(sizes.reduce((a, z) => a + (z.L * z.W * z.pcs) / 144, 0), 3) };
		};
		const d = new frappe.ui.Dialog({
			title: __("Waste se sale"),
			fields: [
				{ fieldtype: "HTML", fieldname: "wpick", options: `<button class="btn btn-default btn-sm vs-wsale-pick">🪵 ${__("Lakdi chunein")}</button>` },
				{ fieldtype: "Link", fieldname: "wood", options: "Item", reqd: 1, label: __("Lakdi (bill par yehi naam aayega)"),
					get_query: () => ({ filters: { has_batch_no: 1, disabled: 0 } }) },
				{ fieldtype: "Small Text", fieldname: "sizes", label: __("Sizes: har line par L x W x pieces (jaise 40.5 x 12 x 5)") },
				{ fieldtype: "HTML", fieldname: "calc" },
				{ fieldtype: "Float", fieldname: "sqft", label: __("Ya seedha SQFT (agar sizes nahi likhe)") },
				{ fieldtype: "HTML", fieldname: "note", options: `<div class="vs-muted"><small>${__("Bill par sirf lakdi ka naam aur sizes jayenge. Stock Waste-Veneer se niklegi.")}</small></div>` },
			],
			primary_action_label: __("Add"),
			primary_action: (v) => {
				const r = parse(v.sizes);
				if (r.bad.length) return frappe.msgprint(__("Ye line samajh nahi aayi: {0}", [this.esc(r.bad[0])]));
				const sqft = r.sizes.length ? r.sqft : flt(v.sqft, 3);
				if (!v.wood || sqft <= 0) return frappe.msgprint(__("Lakdi aur sizes (ya SQFT) likhein."));
				this.lines.push({ waste: true, wood_item: v.wood, sizes: r.sizes, pieces: r.sizes.reduce((a, z) => a + z.pcs, 0), sqft,
					info: { item_name: v.wood, bundle_no: "Waste", bundle_id: "", L: "-", W: "-" } });
				d.hide();
				this.render();
			},
		});
		const recalc = () => {
			const r = parse(d.get_value("sizes"));
			d.fields_dict.calc.$wrapper.html(r.sizes.length || r.bad.length ? `<div class="vs-calc">${r.sizes.length ? `${__("Total")}: <b>${this.num(r.sqft)} sqft</b>` : ""}
				${r.bad.length ? `<div class="vs-warn-txt">${__("Samajh nahi aayi")}: ${this.esc(r.bad.join(", "))}</div>` : ""}</div>` : "");
		};
		d.fields_dict.sizes.$input && d.fields_dict.sizes.$input.on("input", recalc);
		d.fields_dict.wpick.$wrapper.on("click", ".vs-wsale-pick", () => {
			const go = (w) => this.wood_dialog((w.items || []).map((x) => ({ value: x.name, en: x.item_name, ur: x.ur })), (v) => d.set_value("wood", v));
			if (this.wood_cache) return go(this.wood_cache);
			frappe.call({ method: VS_API + "wood_list" }).then((r) => { this.wood_cache = r.message || {}; go(this.wood_cache); });
		});
		d.show();
	}

	lines_table(editable) {
		return `<table class="table table-bordered vs-table"><thead><tr>
			<th>${__("Bundle")}</th><th>${__("Veneer")}</th><th>${__("Size")}</th><th class="text-right">${__("Pcs")}</th><th class="text-right">SQFT</th>${editable ? "<th></th>" : ""}</tr></thead>
			<tbody>${this.lines.map((l, i) => `<tr>
				<td>${l.waste ? `<b>${__("Waste")}</b>` : `<b>#${this.esc(l.info.bundle_no || "-")}</b><br><small>${this.esc(l.info.bundle_id)}</small>`}</td>
				<td>${this.esc(l.info.item_name)}${l.strips ? `<br><b>${__("Strips")}</b>: ${this.esc(l.strips.sl)} x ${this.esc(l.strips.sw)} x ${l.strips.sc} = ${this.num(l.strips.rft)} RFT` : ""}${l.warn ? `<br><span class="vs-warn-txt">${this.esc(l.warn)}</span>` : ""}</td>
				<td>${l.waste ? ((l.sizes || []).length ? l.sizes.map((z) => `${this.esc(z.Ls)} x ${this.esc(z.Ws)} x ${this.num(z.pcs)}`).join("<br>") : "-") : `${l.info.L} x ${l.info.W}`}${this.bill_sqft(l) ? `<br><small class="vs-bill">${__("Bill")}: ${l.csize ? `${this.esc(l.csize.L)} x ${this.esc(l.csize.W)}` : `${l.info.BL} x ${l.info.BW}`}</small>` : ""}</td>
				<td class="text-right">${this.num(l.pieces)}</td>
				<td class="text-right">${this.num(l.sqft)}${this.bill_sqft(l) ? `<br><small class="vs-bill">${__("Bill")}: ${this.num(this.bill_sqft(l))}</small>` : ""}</td>
				${editable ? `<td>${l.waste ? "" : `<button class="btn btn-xs btn-default vs-edit" data-i="${i}">${__("Badlein")}</button>`}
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
		frappe.call({ method: VS_API + "find_bundles", args: { code }, freeze: true }).then((r) => {
			const m = r.message || {};
			const rows = m.rows || [], gone = m.gone || [];
			// a bundle number that also sits on finished bundles is always shown as a list, so the right one is picked
			if (rows.length === 1 && !gone.length) { this.ask_pieces(rows[0], null); return; }
			if (!rows.length && !gone.length) { frappe.msgprint(__("{0} naam ka koi bundle nahi mila.", [this.esc(code)])); return; }
			this.choose_bundle(code, rows, m.empty, gone);
		});
	}

	choose_bundle(code, rows, empty, gone) {
		// one bundle number can sit on several bundles (different woods / deliveries): pick the right one
		const d = new frappe.ui.Dialog({ title: __("Bundle #{0}: {1} bundles", [code.replace(/^#/, ""), rows.length]), fields: [{ fieldtype: "HTML", fieldname: "h" }] });
		d.fields_dict.h.$wrapper.html(`${rows.map((b, i) => `<div class="vs-card vs-pickb" data-i="${i}" style="cursor:pointer">
				<div><b>#${this.esc(b.bundle_no)}</b> &middot; <b>${this.esc(b.item_name)}</b></div>
				<div>${__("Size")}: <b>${b.L} x ${b.W}</b> in${flt(b.bpsq) ? ` <span class="vs-bill">(${__("Bill")}: ${b.BL} x ${b.BW})</span>` : ""} &middot; ${this.num(b.avail_pieces)} / ${this.num(b.total_pieces)} pcs ${__("baqi")}
					${b.reserved_sqft ? ` <span class="vs-warn-txt">(${__("kuch reserved")})</span>` : ""}</div>
				<div class="vs-muted"><small>ID ${this.esc(b.bundle_id)}${b.date ? ` &middot; ${frappe.datetime.str_to_user(b.date)}` : ""}</small></div>
			</div>`).join("")}
			${(gone || []).length ? `<div class="vs-sub" style="margin-top:10px">${__("Is number ke ye bundle khatam hain (ERP mein):")}</div>
				${gone.map((b) => `<div class="vs-card" style="opacity:.7">
					<div><b>#${this.esc(b.bundle_no)}</b> &middot; ${this.esc(b.item_name)} &middot; ${b.L} x ${b.W} in &middot; ${this.num(b.total_pieces)} pcs</div>
					<div class="vs-warn-txt"><small>${__("Khatam")}${b.gone_to ? `: ${this.esc(b.gone_to)}` : ""}</small></div>
					<div class="vs-muted"><small>ID ${this.esc(b.bundle_id)}${b.date ? ` &middot; ${frappe.datetime.str_to_user(b.date)}` : ""}</small></div></div>`).join("")}
				<div class="vs-muted"><small>${__("Jo bundle aap ke haath mein hai wo yahan khatam dikh raha hai to us bill ko pehle theek karwayein; doosra bundle na chunein.")}</small></div>`
				: (empty ? `<div class="vs-muted"><small>${__("Is number ke {0} aur bundle(s) ka stock khatam hai.", [empty])}</small></div>` : "")}`);
		d.$wrapper.find(".vs-pickb").on("click", (e) => {
			const b = rows[cint($(e.currentTarget).attr("data-i"))];
			d.hide();
			this.ask_pieces(b, null);
		});
		d.show();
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
		// Shesham etc.: the size on the bill is written here; stock still gives out the system size
		const ask = this.mode === "sale" && cint(info.ask_size);
		const csize_of = (v) => {
			if (!ask || v.is_strips) return null;
			const L = this.parse_inch(v.cl), W = this.parse_inch(v.cw);
			if (!(L > 0 && W > 0)) return null;
			if (L === flt(info.L) && W === flt(info.W)) return null;
			return { L: String(v.cl).trim(), W: String(v.cw).trim(), BL: L, BW: W };
		};
		const d = new frappe.ui.Dialog({
			title: `${__("Bundle")} #${info.bundle_no || "-"} (${info.bundle_id})`,
			fields: [
				{ fieldtype: "HTML", fieldname: "info" },
				{ fieldtype: "Float", fieldname: "pieces", label: __("Kitne pieces?"), default: existing ? existing.pieces : null },
				...(ask ? [
					{ fieldtype: "Data", fieldname: "cl", label: __("Bill par lambai (inch)"), depends_on: "eval:!doc.is_strips",
						default: existing ? (existing.csize ? existing.csize.L : "") : (flt(info.bpsq) ? this.inch_text(info.BL) : ""),
						description: __("Customer ka size. Khaali chhorein to system size lagega. 40.5 = saadhe 40, 40-3 = 40 inch 3 sutar") },
					{ fieldtype: "Data", fieldname: "cw", label: __("Bill par chaurai (inch)"), depends_on: "eval:!doc.is_strips",
						default: existing ? (existing.csize ? existing.csize.W : "") : (flt(info.bpsq) ? this.inch_text(info.BW) : "") },
				] : []),
				{ fieldtype: "HTML", fieldname: "calc" },
				{ fieldtype: "Check", fieldname: "is_strips", label: __("Clapper par strips banai hain"), default: existing && existing.strips ? 1 : 0 },
				{ fieldtype: "Data", fieldname: "sl", label: __("Strip lambai (inch)"), depends_on: "is_strips", default: existing && existing.strips ? existing.strips.sl : "",
					description: __("40.5 = saadhe 40, 40-3 = 40 inch 3 sutar") },
				{ fieldtype: "Data", fieldname: "sw", label: __("Strip chaurai (inch)"), depends_on: "is_strips", default: existing && existing.strips ? existing.strips.sw : "" },
				{ fieldtype: "Int", fieldname: "sc", label: __("Kitni strips bani"), depends_on: "is_strips", default: existing && existing.strips ? existing.strips.sc : null },
				{ fieldtype: "HTML", fieldname: "scalc", depends_on: "is_strips" },
			],
			primary_action_label: existing ? __("Update") : __("Add"),
			primary_action: (v) => {
				const pcs = flt(v.pieces);
				if (pcs <= 0) { frappe.msgprint(__("Pieces likhein.")); return; }
				if (pcs > left + 0.05) { frappe.msgprint(__("Sirf {0} pieces bache hain.", [left])); return; }
				if (ask && !v.is_strips && (this.parse_inch(v.cl) > 0) !== (this.parse_inch(v.cw) > 0)) {
					frappe.msgprint(__("Bill ka size likhna hai to lambai aur chaurai dono likhein.")); return;
				}
				const csize = csize_of(v);
				let strips = null;
				if (v.is_strips) {
					strips = { sl: v.sl, sw: v.sw, sc: cint(v.sc), rft: this.strip_rft(v) };
					if (!(this.parse_inch(v.sl) > 0 && this.parse_inch(v.sw) > 0 && cint(v.sc) > 0)) {
						frappe.msgprint(__("Strip ki lambai, chaurai aur kitni strips, teeno likhein."));
						return;
					}
				}
				const go = () => {
					const sqft = this.sqft_of(info, pcs, left);
					if (existing) Object.assign(existing, { pieces: pcs, sqft, info, warn, strips, csize });
					else this.lines.push({ info, pieces: pcs, sqft, warn, strips, csize });
					d.hide();
					frappe.show_alert({ message: __("Bundle #{0}: {1} pcs add ho gaye", [info.bundle_no || info.bundle_id, pcs]), indicator: "green" }, 4);
					this.render();
				};
				const wide = strips && this.parse_inch(v.sw) > 3;
				const ask_wide = (next) => wide
					? frappe.confirm(__("Strip 3 inch se chauri hai. Aam tor par aisi strip sqft mein bikti hai. Phir bhi strips (RFT) mein daalun?"), next)
					: next();
				// a typo like 960 instead of 96 would bill ten times over: ask when the bill is far from the real sqft
				const ratio = csize ? (pcs * csize.BL * csize.BW / 144) / (this.sqft_of(info, pcs, left) || 1) : 1;
				const ask_size = (next) => ratio > 1.5 || ratio < 0.5
					? frappe.confirm(__("Bill ka size ({0} x {1}) system size ({2} x {3}) se bahut alag hai. Sahi hai?", [this.esc(csize.L), this.esc(csize.W), info.L, info.W]), next)
					: next();
				if (warn && !existing) frappe.confirm(`<b>${this.esc(warn)}.</b><br>${__("Phir bhi isi project mein daalun?")}`, () => ask_size(() => ask_wide(go)));
				else ask_size(() => ask_wide(go));
			},
		});
		d.fields_dict.info.$wrapper.html(`<div class="vs-binfo">
			<div class="vs-bwood">${this.esc(info.item_name)}</div>
			<div>${__("Size")}: <b>${info.L} x ${info.W}</b> &middot; ${__("1 piece")} = ${this.num(info.psq)} sqft</div>
			${flt(info.bpsq) && this.mode === "sale" && !ask ? `<div class="vs-bill">${__("Customer size (bill par)")}: <b>${info.BL} x ${info.BW}</b> &middot; ${__("1 piece")} = ${this.num(info.bpsq)} sqft</div>` : ""}
			${ask ? `<div class="vs-bill">${__("Bill par size aap likhein; stock se system size ki sqft niklegi.")}</div>` : ""}
			<div>${__("Bache pieces")}: <b class="vs-left">${left}</b> (${this.num(flt(info.avail_sqft) - others * flt(info.psq))} sqft)
				&middot; ${__("Kahan")}: ${this.esc((info.warehouse || "").replace(" - UTPL", ""))}</div>
			${res ? `<div class="vs-muted">${__("Pehle se reserve")}:<br>${res}</div>` : ""}
			${others ? `<div class="vs-muted">${__("Is scan mein pehle")}: ${others} pcs</div>` : ""}
			${warn ? `<div class="vs-warn">${this.esc(warn)}</div>` : ""}
			${left <= 0 ? `<div class="vs-warn">${__("Is bundle mein koi piece nahi bacha.")}</div>` : ""}
			<div><a class="vs-bhist" style="cursor:pointer">${__("Is bundle ki history dekhein")}</a></div></div>`);
		d.fields_dict.info.$wrapper.find(".vs-bhist").on("click", () => this.show_bundle_history(info.bundle_id));
		const calc = () => {
			const pcs = flt(d.get_value("pieces"));
			const cs = csize_of(d.get_values(true) || {});
			const bill = cs ? flt((pcs * cs.BL * cs.BW) / 144, 3)
				: (flt(info.bpsq) && this.mode === "sale" && !ask ? flt((pcs * flt(info.BL) * flt(info.BW)) / 144, 3) : 0);
			d.fields_dict.calc.$wrapper.html(pcs ? `<div class="vs-calc">${pcs} pcs = <b>${this.num(this.sqft_of(info, pcs, left))} sqft</b>${bill ? ` <small class="vs-muted">(${__("stock se")})</small>` : ""}
				${bill ? `<br><span class="vs-bill">${__("Bill par")}: <b>${this.num(bill)} sqft</b> (${cs ? `${this.esc(cs.L)} x ${this.esc(cs.W)}` : `${info.BL} x ${info.BW}`})</span>` : ""}</div>` : "");
		};
		d.fields_dict.pieces.$input.attr("inputmode", "decimal").on("input", calc);
		if (ask) ["cl", "cw"].forEach((f) => d.fields_dict[f].$input.attr("inputmode", "decimal").on("input", calc));
		const scalc = () => {
			const v = d.get_values(true) || {};
			const rft = this.strip_rft(v);
			d.fields_dict.scalc.$wrapper.html(rft ? `<div class="vs-calc">${cint(v.sc)} ${__("strips")} &times; ${this.num(this.parse_inch(v.sl))}" = <b>${this.num(rft)} RFT</b>
				${this.mode === "sale" ? `<br><small class="vs-muted">${__("Bill RFT mein banega, stock se poore pieces ki sqft niklegi.")}</small>` : ""}</div>` : "");
		};
		["sl", "sw", "sc"].forEach((f) => d.fields_dict[f].$input.on("input", scalc));
		d.fields_dict.sl.$input.attr("inputmode", "decimal");
		d.fields_dict.sw.$input.attr("inputmode", "decimal");
		d.fields_dict.sc.$input.attr("inputmode", "numeric");
		setTimeout(scalc, 200);
		d.show();
		calc();
		setTimeout(() => d.fields_dict.pieces.$input.focus(), 300);
	}

	strip_rft(v) {
		const sl = this.parse_inch(v.sl), sc = cint(v.sc);
		return sl > 0 && sc > 0 ? flt((sc * sl) / 12, 3) : 0;
	}

	bill_sqft(l) {
		// sale lines of a bundle with a customer size: the SQFT the customer is billed (stock gives the real SQFT)
		if (this.mode !== "sale" || l.waste || l.strips) return 0;
		if (l.csize) return flt(flt(l.pieces) * l.csize.BL * l.csize.BW / 144, 3);
		// woods whose size is written at sale time: nothing written = the system size
		if (!flt((l.info || {}).bpsq) || cint(l.info.ask_size)) return 0;
		return flt(flt(l.pieces) * flt(l.info.BL) * flt(l.info.BW) / 144, 3);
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
		const where = this.mode === "project" && this.target.line && this.target.line.veneer
			? __("Ye pieces is line par customer ke liye rakh diye jayenge (dobara nahi milenge). Delivery par stock se niklenge.")
			: this.mode === "project"
			? (this.target.all ? __("Ye veneer poore project ka hai. Kaam mukammal karte waqt har kaam mein SQFT ke hisaab se bant jayega.")
				: __("Ye bundles is project ke Work Order mein jayenge (Work Order na ho to ban jayega)."))
			: __("Is customer ka Draft bill banega. Rate aap khud lagayenge.");
		this.$root.html(`
			<div class="vs-bar"><button class="btn btn-default btn-sm vs-back">&larr; ${__("Wapis")}</button><b>${__("Confirm karein")}</b></div>
			${this.target_html()}
			<div class="vs-sub">${where}</div>
			${this.lines_table(false)}
			<div class="vs-total">${__("Total")}: ${this.lines.length} ${__("bundles")} &middot; ${this.num(tot)} sqft</div>
			${this.lines.some((l) => this.bill_sqft(l)) ? `<div class="vs-sub vs-bill">${__("Customer size wale bundles bill par apne size se lagenge; stock se asal sqft niklegi.")}</div>` : ""}
			${warn ? `<div class="vs-warn">${__("Kuch bundles ki lakri project se nahi milti. Dobara dekh lein.")}</div>` : ""}
			<button class="btn vs-big vs-blue vs-go">${!this.edit ? __("Confirm") : this.edit.docstatus === 1 ? __("Aagay: Rate") : __("Save (Edit)")}${this.edit
				? `<small>${this.edit.docstatus === 1 ? __("Purana bill cancel ho kar naya banega") : __("Isi {0} mein badlega", [this.esc(this.edit.name)])}</small>` : ""}</button>
			${this.mode === "sale" && !this.edit ? `<button class="btn vs-big vs-light vs-quote">${__("Quotation banao")}<small>${__("Stock se kuch nahi niklega, sirf rate batane ke liye")}</small></button>` : ""}`);
		this.$root.find(".vs-back").on("click", () => { this.view = "scan"; this.render(); });
		this.$root.find(".vs-go").on("click", () => this.save());
		this.$root.find(".vs-quote").on("click", () => this.save(true));
	}

	save(quote) {
		const args = {
			purpose: this.mode,
			lines: JSON.stringify(this.lines.filter((l) => !l.waste).map((l) => ({ bundle_id: l.info.bundle_id, pieces: l.pieces, rate: flt(l.rate),
				strips: l.strips ? { sl: l.strips.sl, sw: l.strips.sw, sc: l.strips.sc } : null,
				bill_L: l.csize && this.mode === "sale" ? l.csize.L : null, bill_W: l.csize && this.mode === "sale" ? l.csize.W : null }))),
		};
		const waste = this.lines.filter((l) => l.waste).map((l) => (this.mode === "sale"
			? { item_code: l.wood_item, sqft: l.sqft, rate: flt(l.rate), sizes: (l.sizes || []).map((z) => ({ L: z.L, W: z.W, pcs: z.pcs })) }
			: { sqft: l.sqft, wood: l.wood }));
		if (waste.length) args.waste = JSON.stringify(waste);
		if (this.mode === "project") args.so_item = this.target.line.so_item;
		else args.customer = this.target.name;
		if (quote && this.mode === "sale") args.quote = 1;
		if (this.edit && this.edit.docstatus === 1) { this.view = "erates"; this.render(); return; }
		if (this.edit) { args.edit_doctype = this.edit.doctype; args.edit_name = this.edit.name; }
		frappe.call({ method: VS_API + "save", args, freeze: true, freeze_message: __("Save ho raha hai...") }).then((r) => {
			if (!r.message) return;
			if (this.edit) frappe.show_alert({ message: __("{0} badal gaya", [r.message.name]), indicator: "green" }, 5);
			this.edit = null;
			this.result = r.message;
			if (r.message.doctype === "Quotation") {
				// quotation: rates next, nothing leaves stock
				this.bill = Object.assign({ docstatus: 0 }, r.message);
				this.view = "bill";
				this.render();
				return;
			}
			if (this.mode !== "project" && r.message.doctype === "Sales Invoice") {
				// sale: straight on to rates & submit, then payment - no trip through Sale History
				frappe.call({ method: VS_API + "sale_history", args: { txt: r.message.name } }).then((x) => {
					const bill = (x.message || []).find((y) => y.name === r.message.name);
					if (bill) { this.bill = bill; this.pay_state = null; this.view = "bill"; }
					else this.view = "done";
					this.render();
				});
				return;
			}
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
			<div class="vs-title">${{ complete: __("Kaam mukammal ho gaya"), deliver: __("Delivery ho gayi") }[r.kind]
				|| (r.veneer ? __("Veneer line par rakh diya (delivery par niklega)") : r.doctype === "Work Order" ? __("Work Order mein add ho gaye") : (r.quote ? __("Quotation ban gayi") : __("Draft bill ban gaya")))}</div>
			${r.veneer ? `<div class="vs-center vs-muted">${__("Is line par")}: ${this.num(r.attached_sqft)} / ${this.num(r.need_sqft)} sqft</div>` : ""}
			${r.quote ? `<div class="vs-center vs-muted">${format_currency(r.total)} &middot; ${__("Stock se kuch nahi nikla")}</div>
				<div class="vs-btns"><button class="btn btn-default vs-qshare" data-h="pdf" style="flex:1">${__("PDF Share")}</button>
				<button class="btn btn-default vs-qshare" data-h="wa" style="flex:1">${__("WhatsApp")}</button></div>` : ""}
			${r.kind === "complete" ? `<div class="vs-center vs-muted">${__("Bundles")}: ${this.num(r.used_sqft)} sqft &middot; ${__("Waste wapis")}: ${this.num(r.waste_sqft)} sqft</div>` : ""}
			<div class="vs-center"><a class="btn btn-default" href="${url}">${this.esc(r.doctype)}: ${this.esc(r.name)}</a>
				${(r.others || []).map((n) => `<a class="btn btn-default" href="/app/${r.others_doctype || "delivery-note"}/${encodeURIComponent(n)}">${this.esc(n)}</a>`).join(" ")}</div>
				${(r.shares || []).length > 1 ? `<div class="vs-center vs-muted"><small>${r.shares.map((x) => `${this.esc(x.item_code)}: ${x.share}%`).join(" &middot; ")}</small></div>` : ""}
			${r.kind === "complete" && this.target && this.target.can_deliver ? `<button class="btn vs-big vs-blue vs-todeliver">${__("Ab Deliver karein")}</button>` : ""}
			${r.kind === "deliver" ? `<button class="btn vs-big vs-dark vs-afterdeliver">${__("Project Complete karein")}<small>${__("Agar sab deliver ho gaya aur paise mil gaye")}</small></button>` : ""}
			${r.kind ? "" : `<button class="btn vs-big vs-dark vs-again">${__("Isi ke liye aur scan")}</button>`}
			<button class="btn vs-big vs-light vs-new">${__("Naya scan (shuru se)")}</button>`);
		this.$root.find(".vs-again").on("click", () => { this.lines = []; this.view = "scan"; this.render(); });
		this.$root.find(".vs-qshare").on("click", (e) => this.share(r.name, $(e.currentTarget).attr("data-h"), "Quotation"));
		this.$root.find(".vs-todeliver").on("click", () => this.reload_target_and_deliver());
		this.$root.find(".vs-afterdeliver").on("click", () => {
			const proj = this.target.project;
			frappe.call({ method: VS_API + "get_project", args: { project: proj } }).then((x) => {
				const p = x.message;
				if (!p || !p.can_close) { frappe.msgprint(__("Is project mein abhi kuch deliver ya mukammal hona baqi hai.")); return; }
				this.close_project(p);
			});
		});
		this.$root.find(".vs-new").on("click", () => { this.reset(); this.render(); });
	}

	reload_target_and_deliver() {
		const proj = this.target.project;
		frappe.call({ method: VS_API + "get_project", args: { project: proj } }).then((r) => {
			const p = r.message;
			if (!p) { frappe.msgprint(__("Project nahi mila.")); return; }
			if (p.delivery_gate === "need" || p.delivery_gate === "requested") {
				frappe.msgprint(p.delivery_gate === "requested" ? __("Delivery ki ijazat ka intezar hai.")
					: __("Is project ke paise baqi hain. Projects mein ja kar 'Delivery ho gayi?' se owner ki ijazat maangein."));
				return;
			}
			this.target = p;
			this.view = "deliver";
			this.render();
		});
	}

	// owner: finish the project anyway, after seeing what is still pending
	force_close(p, reload) {
		frappe.call({ method: VS_API + "project_left", args: { project: p.project } }).then((r) => {
			const left = (r.message && r.message.problems) || [];
			const html = (left.length ? `<b>${__("Abhi ye baqi hai")}:</b><br>${left.join("<br>")}<br><br>` : "")
				+ `${__("Project")} <b>${this.esc(p.project)}</b> (${this.esc(p.customer_name)}) ${__("phir bhi khatam (Complete) ho jayega")}.`
				+ (left.length ? `<br><small>${__("Baqi paise customer ke khate mein rahenge; Sales Order aur Work Order jaise hain waise rahenge.")}</small>` : "");
			frappe.confirm(html, () =>
				frappe.call({ method: VS_API + "force_complete_project", args: { project: p.project }, freeze: true }).then((x) => {
					if (!x.message) return;
					frappe.show_alert({ message: __("Project {0} khatam ho gaya", [p.project]), indicator: "green" }, 5);
					if (reload) reload();
					else { this.reset(); this.mode = "project"; this.view = "pick"; this.render(); }
				}));
		});
	}

	close_project(p) {
		const stop = [];
		const due = p.money ? flt(p.money.due) : 0;
		if (p.money && due > 0.99) stop.push(__("Customer par is project ke abhi {0} baqi hain.", [format_currency(due)]));
		if ((p.unbilled || []).length) stop.push(__("Bill (Sales Invoice) poora submit nahi hua: {0}", [p.unbilled.join(", ")]) + (this.is_manager() ? "" : " " + __("(owner submit karenge)")));
		if (stop.length) {
			if (frappe.user.has_role("System Manager")) { this.force_close(p); return; }
			frappe.msgprint({ title: __("Project abhi Complete nahi ho sakta"), indicator: "red", message: stop.join("<br>") });
			return;
		}
		frappe.confirm(`${__("Project")} <b>${this.esc(p.project)}</b> (${this.esc(p.customer_name)}) ${__("Complete ho jayega")}.`, () => {
			frappe.call({ method: VS_API + "complete_project", args: { project: p.project }, freeze: true }).then((r) => {
				if (!r.message) return;
				frappe.show_alert({ message: __("Project {0} Complete ho gaya", [p.project]), indicator: "green" }, 5);
				this.reset();
				this.mode = "project";
				this.view = "pick";
				this.render();
			});
		});
	}

	// ------------------------------------------------------------ bundle history
	show_bundle_history(bid) {
		frappe.call({ method: VS_API + "bundle_history", args: { code: bid } }).then((r) => {
			const rows = (r.message && r.message.rows) || [];
			frappe.msgprint({
				title: __("Bundle {0} ki history", [bid]),
				message: rows.length ? `<table class="table table-bordered vs-table"><thead><tr><th>${__("Date")}</th><th>${__("Kya")}</th><th>${__("Kis ka")}</th><th class="text-right">${__("Pcs")}</th></tr></thead><tbody>
					${rows.map((x) => `<tr><td>${frappe.datetime.str_to_user(x.date)}</td>
						<td>${this.esc(x.type)}<br><a href="/app/${frappe.router.slug(x.doctype)}/${encodeURIComponent(x.doc)}"><small>${this.esc(x.doc)}</small></a></td>
						<td>${this.esc(x.party || "")}</td><td class="text-right">${x.pieces > 0 ? "+" : ""}${this.num(x.pieces)}</td></tr>`).join("")}</tbody></table>`
					: __("Koi history nahi."),
				wide: true,
			});
		});
	}

	// ------------------------------------------------------------ sale history, share, return
	view_history() {
		this.$root.html(`
			<div class="vs-bar"><button class="btn btn-default btn-sm vs-back">&larr; ${__("Wapis")}</button><b>${__("Sale History")}</b></div>
			<div class="vs-cash"></div>
			<input type="search" class="form-control vs-search" placeholder="${__("Customer, phone, bill no. ya bundle ID")}">
			<div class="vs-list"><div class="vs-muted">${__("Load ho raha hai...")}</div></div>`);
		this.$root.find(".vs-back").on("click", () => { this.view = "home"; this.render(); });
		this.load_pending();
		const $s = this.$root.find(".vs-search");
		let t = null;
		$s.on("input", () => { clearTimeout(t); t = setTimeout(() => this.load_history($s.val()), 300); });
		this.load_history("");
	}

	load_history(txt) {
		const $list = this.$root.find(".vs-list");
		frappe.call({ method: VS_API + "sale_history", args: { txt } }).then((r) => {
			const rows = r.message || [];
			this.history = rows;
			if (!rows.length) { $list.html(`<div class="vs-muted">${__("Kuch nahi mila.")}</div>`); return; }
			$list.html(rows.map((h, i) => {
				const badge = h.docstatus === 0 ? `<span class="indicator-pill orange">Draft</span>`
					: h.outstanding > 0.99 ? `<span class="indicator-pill red">${__("Baqi")} ${format_currency(h.outstanding)}</span>`
					: h.outstanding < -0.99 ? `<span class="indicator-pill blue">${__("Credit")} ${format_currency(-h.outstanding)}</span>`
					: `<span class="indicator-pill green">${__("Paid")}</span>`;
				const rets = h.returns || [];
				const ret_badge = !rets.length ? "" : h.full_return
					? `<span class="indicator-pill red vs-retpill">↩️ ${__("RETURN")}</span>`
					: `<span class="indicator-pill orange vs-retpill">↩️ ${__("Partial Return")}</span>`;
				return `<div class="vs-card${rets.length ? " vs-card-ret" : ""}">
					<div class="vs-card-head"><b>${this.cname(h.customer_name, h.customer_ur)}</b> <span class="vs-muted">${this.esc(h.customer)}</span></div>
					<div class="vs-muted">${this.esc(h.name)} &middot; ${frappe.datetime.str_to_user(h.date)} &middot; <b>${format_currency(h.total)}</b> ${h.full_return ? "" : badge} ${ret_badge}</div>
					${rets.map((x) => `<div class="vs-retline">↩️ ${__("Return")}: <a href="/app/sales-invoice/${encodeURIComponent(x.name)}">${this.esc(x.name)}</a>
						&middot; ${frappe.datetime.str_to_user(x.date)} &middot; ${this.num(x.pieces)} pcs &middot; <b>${format_currency(x.amount)}</b></div>`).join("")}
					${h.items.map((x) => `<div class="vs-hline">${x.bundle_no ? `<b>#${this.esc(x.bundle_no)}</b> ` : ""}${this.esc(x.wood)}
						&middot; ${this.num(x.pieces)} pcs &middot; ${this.num(x.qty)} ${this.esc(x.uom)}${x.waste ? ` &middot; <small class="vs-bill">${__("waste se, return nahi")}</small>` : x.cut ? ` &middot; <small class="vs-muted">${__("cut, return nahi")}</small>` : ""}${x.returned ? ` &middot; <span class="vs-warn-txt">${__("Wapis")}: ${this.num(x.returned)} pcs</span>` : ""}</div>`).join("")}
					${h.project_sale ? `<div class="vs-muted"><small>${__("Project ka bill: return nahi hota")}</small></div>` : ""}
					${(h.return_pending || []).length ? `<div class="vs-warn-txt"><small>↩️ ${__("Return owner confirm ka intezar")}: ${h.return_pending.map((n) => this.esc(n)).join(", ")}</small></div>` : ""}
					<div class="vs-muted"><small>${__("Sale")}: ${this.esc(h.sold_by)}</small></div>
					${(h.payments || []).map((x) => `<div class="vs-hline">${this.pay_label(x)}
						${x.mode === "online" && x.reference ? ` &middot; Ref ${this.esc(x.reference)}` : ""}
						&middot; ${this.esc(x.by)}
						${x.pending ? ` &middot; <span class="vs-warn-txt">${__("owner confirm ka intezar")}</span>` : ""}</div>`).join("")}
					<div class="vs-btns" style="margin-top:8px">
						<button class="btn btn-success btn-sm vs-wa" data-i="${i}">WhatsApp</button>
						<button class="btn btn-default btn-sm vs-pdf" data-i="${i}">PDF Share</button>
						<button class="btn btn-default btn-sm vs-print" data-i="${i}">Print</button>
						${h.docstatus === 0 ? `<button class="btn btn-primary btn-sm vs-bill" data-i="${i}">${__("Rate & Submit")}</button>` : ""}
						${h.can_edit ? `<button class="btn btn-default btn-sm vs-sedit" data-i="${i}">✏️ ${__("Edit")}</button>` : ""}
						${h.can_delete ? `<button class="btn btn-danger btn-sm vs-sdel" data-i="${i}">🗑 ${__("Khatam karo")}</button>` : ""}
						${h.docstatus === 1 && h.outstanding > 0.99 ? `<button class="btn btn-primary btn-sm vs-pay" data-i="${i}">${__("Payment")}</button>` : ""}
						${h.items.some((x) => x.can_return && x.pieces - x.returned > 0.05) ? `<button class="btn btn-danger btn-sm vs-ret" data-i="${i}">${__("Return")}</button>` : ""}
					</div></div>`;
			}).join(""));
			const pick = (e) => rows[cint($(e.currentTarget).attr("data-i"))];
			$list.find(".vs-wa").on("click", (e) => this.share(pick(e).name, "wa"));
			$list.find(".vs-pdf").on("click", (e) => this.share(pick(e).name, "pdf"));
			$list.find(".vs-print").on("click", (e) => this.share(pick(e).name, "print"));
			$list.find(".vs-ret").on("click", (e) => { this.ret = { bill: pick(e), pcs: {} }; this.view = "ret"; this.render(); });
			$list.find(".vs-bill").on("click", (e) => { this.bill = pick(e); this.view = "bill"; this.render(); });
			$list.find(".vs-sedit").on("click", (e) => this.edit_sale("Sales Invoice", pick(e).name));
			$list.find(".vs-sdel").on("click", (e) => { const h = pick(e); this.delete_draft("Sales Invoice", h.name, h.customer_name, () => this.load_history(txt)); });
			$list.find(".vs-pay").on("click", (e) => { this.bill = pick(e); this.view = "pay"; this.render(); });
		});
	}

	delete_draft(doctype, name, party, after) {
		// a draft sale / quotation made by mistake: thrown away, its pieces are free again
		frappe.confirm(`${__("Draft {0} ({1}) khatam ho jayega aur us ke pieces dobara mil jayenge. Pakka?", [this.esc(name), this.esc(party || "")])}`, () =>
			frappe.call({ method: VS_API + "delete_draft", args: { doctype, name }, freeze: true }).then((r) => {
				if (!r.message) return;
				frappe.show_alert({ message: __("Draft {0} khatam ho gaya", [name]), indicator: "green" }, 5);
				if (after) after();
			}));
	}

	pay_label(x) {
		if (x.mode === "discount") return `🏷️ ${__("Sirf discount")} ${format_currency(x.discount)}`;
		const icon = x.mode === "cash" ? "💵" : "🏦";
		const what = x.type === "Pay" ? __("Cash wapis (return)") : (x.mode === "cash" ? __("Cash") : __("Online"));
		return `${icon} ${what} ${format_currency(x.amount)}${x.discount ? ` + ${__("Discount")} ${format_currency(x.discount)}` : ""}`;
	}

	load_pending() {
		frappe.call({ method: VS_API + "pending_payments" }).then((r) => {
			const m = r.message || {};
			const rows = m.rows || [], rets = m.returns || [], old = m.old_drafts || [], dels = m.deliveries || [];
			if (!rows.length && !rets.length && !old.length && !dels.length) return;
			const people = Object.entries(m.cash_by_person || {});
			const refund_txt = { cash: __("cash wapis diye"), credit: __("khate mein credit"), bill: __("bill se kam") };
			let html = dels.length ? `<div class="vs-card vs-pend"><b>🚚 ${__("Delivery ki ijazat")}</b>
				${dels.map((x, i) => `<div class="vs-prow">
					<div><b>${this.esc(x.party)}</b> &middot; ${this.esc(x.project)}</div>
					<div class="vs-muted"><small>${this.esc(x.by)} &middot; ${frappe.datetime.str_to_user(x.date)} &middot; ${__("Baqi")}: <b>${format_currency(x.due)}</b></small></div>
					<div class="vs-btns" style="margin-top:4px">
						<button class="btn btn-xs btn-success vs-dok" data-i="${i}">✓ ${__("Ijazat")}</button>
						<button class="btn btn-xs btn-default vs-dno" data-i="${i}">✗ ${__("Nahi")}</button></div>
				</div>`).join("")}</div>` : "";
			if (rows.length || rets.length) {
				const head = m.owner
					? `<b>${__("Confirm ka intezar")}</b>${people.length ? `<div class="vs-muted">${people.map(([who, amt]) => `${this.esc(who)}: ${__("cash")} <b>${format_currency(amt)}</b>`).join(" &middot; ")}</div>` : ""}`
					: `<b>${__("Owner ke confirm ka intezar")}</b>${people.length ? `<div class="vs-muted">${__("Owner ko dena hai")}: <b>${format_currency(people[0][1])}</b></div>` : ""}`;
				html += `<div class="vs-card vs-pend">${head}
					${rets.map((x, i) => `<div class="vs-prow">
						<div>↩️ <b>${__("Return")} ${format_currency(x.amount)}</b> &middot; ${this.esc(refund_txt[x.refund] || "")}</div>
						<div class="vs-muted"><small>${this.esc(x.party || "")} &middot; ${this.esc(x.against || "")} &middot; ${this.esc(x.by)} &middot; ${frappe.datetime.str_to_user(x.date)}</small></div>
						<div class="vs-muted"><small>${x.lines.map((l) => this.esc(l)).join("<br>")}</small></div>
						${m.owner ? `<div class="vs-btns" style="margin-top:4px">
							<button class="btn btn-xs btn-success vs-rok2" data-i="${i}">✓ ${__("Maal wapis aa gaya")}</button>
							<button class="btn btn-xs btn-default vs-rno" data-i="${i}">✗ ${__("Reject")}</button></div>` : ""}
					</div>`).join("")}
					${rows.map((x, i) => `<div class="vs-prow">
						<div><b>${this.pay_label(x)}</b></div>
						<div class="vs-muted"><small>${this.esc(x.party || "")} &middot; ${this.esc(x.invoice || "")} &middot; ${this.esc(x.by)} &middot; ${frappe.datetime.str_to_user(x.date)}
							${x.reference ? ` &middot; Ref <b>${this.esc(x.reference)}</b>` : ""}</small></div>
						${(x.files || []).map((f) => `<a href="${encodeURI(f)}" target="_blank">📎 ${__("Picture")}</a>`).join(" ")}
						${m.owner ? `<div class="vs-btns" style="margin-top:4px">
							<button class="btn btn-xs btn-success vs-pok" data-i="${i}">✓ ${x.mode === "discount" ? __("Discount theek hai") : x.mode === "cash" ? (x.type === "Pay" ? __("Hisaab mein minus") : __("Cash mil gaya")) : __("Bank mein aa gaye")}</button>
							<button class="btn btn-xs btn-default vs-pno" data-i="${i}">✗ ${__("Reject")}</button></div>` : ""}
					</div>`).join("")}</div>`;
			}
			if (old.length) {
				html += `<div class="vs-card vs-pend"><b>${__("Purane draft (3+ din) - pieces roke hue")}</b>
					${old.map((x, i) => `<div class="vs-prow"><a href="/app/${frappe.router.slug(x.doctype)}/${encodeURIComponent(x.name)}">${this.esc(x.name)}</a>
						<span class="vs-muted"><small>&middot; ${this.esc(x.party || "")} &middot; ${frappe.datetime.str_to_user(x.date)}
						&middot; ${x.pieces ? `${this.num(x.pieces)} pcs` : `${this.num(x.sqft)} sqft`}</small></span>
						${x.can_delete ? ` <button class="btn btn-xs btn-default vs-odel" data-i="${i}" style="color:var(--red-600)">🗑 ${__("Khatam karo")}</button>` : ""}</div>`).join("")}
					<div class="vs-muted"><small>${__("Bill submit karein ya delete karein, tab pieces dobara mil jayenge.")}</small></div></div>`;
			}
			this.$root.find(".vs-cash").html(html);
			this.$root.find(".vs-odel").on("click", (e) => {
				const x = old[cint($(e.currentTarget).attr("data-i"))];
				this.delete_draft(x.doctype, x.name, x.party, () => this.render());
			});
			this.$root.find(".vs-dok, .vs-dno").on("click", (e) => {
				const x = dels[cint($(e.currentTarget).attr("data-i"))];
				const allow = $(e.currentTarget).hasClass("vs-dok") ? 1 : 0;
				frappe.call({ method: VS_API + "answer_delivery", args: { todo: x.todo, allow }, freeze: true }).then((rr) => {
					if (rr.message) { frappe.show_alert({ message: allow ? __("Ijazat de di") : __("Ijazat nahi di"), indicator: allow ? "green" : "orange" }, 4); this.render(); }
				});
			});
			this.$root.find(".vs-pok").on("click", (e) => {
				const x = rows[cint($(e.currentTarget).attr("data-i"))];
				frappe.confirm(__("{0} confirm karein?", [this.pay_label(x)]), () =>
					frappe.call({ method: VS_API + "confirm_payment", args: { payment: x.name }, freeze: true }).then((rr) => {
						if (rr.message) { frappe.show_alert({ message: __("Confirm ho gaya"), indicator: "green" }, 4); this.render(); }
					}));
			});
			this.$root.find(".vs-pno").on("click", (e) => {
				const x = rows[cint($(e.currentTarget).attr("data-i"))];
				frappe.prompt({ fieldtype: "Data", fieldname: "reason", label: __("Wajah (optional)") }, (v) =>
					frappe.call({ method: VS_API + "reject_payment", args: { payment: x.name, reason: v.reason || "" }, freeze: true }).then((rr) => {
						if (rr.message) { frappe.show_alert({ message: __("Reject kar diya"), indicator: "orange" }, 4); this.render(); }
					}), __("Reject karein"), __("Reject"));
			});
			this.$root.find(".vs-rok2").on("click", (e) => {
				const x = rets[cint($(e.currentTarget).attr("data-i"))];
				frappe.confirm(__("Pieces check kar liye? Return {0} confirm karein?", [format_currency(x.amount)]), () =>
					frappe.call({ method: VS_API + "confirm_return", args: { credit_note: x.name }, freeze: true }).then((rr) => {
						if (!rr.message) return;
						frappe.show_alert({ message: rr.message.cash_pending
							? __("Return confirm. Cash wapis wali entry list mein hai: cash lete waqt us par bhi tick karein.")
							: __("Return confirm ho gaya, pieces bundle mein wapis."), indicator: "green" }, 7);
						this.render();
					}));
			});
			this.$root.find(".vs-rno").on("click", (e) => {
				const x = rets[cint($(e.currentTarget).attr("data-i"))];
				frappe.prompt({ fieldtype: "Data", fieldname: "reason", label: __("Wajah (optional)") }, (v) =>
					frappe.call({ method: VS_API + "reject_return", args: { credit_note: x.name, reason: v.reason || "" }, freeze: true }).then((rr) => {
						if (rr.message) { frappe.show_alert({ message: __("Return reject kar diya"), indicator: "orange" }, 4); this.render(); }
					}), __("Return reject karein"), __("Reject"));
			});
		});
	}

	view_bill() {
		const h = this.bill;
		const total = () => h.items.reduce((a, x) => a + flt(x.qty) * flt(this.$root.find(`.vs-rate[data-r="${x.row}"]`).val() || x.rate), 0);
		this.$root.html(`
			<div class="vs-bar"><button class="btn btn-default btn-sm vs-back">&larr; ${__("Wapis")}</button><b>${h.quote ? __("Quotation: rate lagayein") : __("Rate lagayein & Submit")}</b></div>
			<div class="vs-target vs-green-bg"><div><b>${this.cname(h.customer_name, h.customer_ur)}</b> <span>${this.esc(h.customer)}</span></div><div>${this.esc(h.name)} &middot; ${h.quote ? __("Quotation (Draft)") : "Draft"}</div></div>
			${h.items.map((x) => `<div class="vs-card">
				<div>${x.bundle_no ? `<b>#${this.esc(x.bundle_no)}</b> ` : ""}${this.esc(x.wood)}</div>
				<div class="vs-muted">${this.num(x.pieces)} pcs &middot; ${this.num(x.qty)} ${this.esc(x.uom)}${x.cost ? ` &middot; ${__("Kharid")}: <b class="vs-cost" data-r="${this.esc(x.row)}" data-c="${x.cost}">${format_currency(x.cost)}</b> / ${this.esc(x.uom)}` : ""}</div>
				<div class="vs-wrow"><span>${__("Rate")} / ${this.esc(x.uom)}:</span>
					<input class="form-control vs-rate" data-r="${this.esc(x.row)}" inputmode="decimal" value="${flt(x.rate) || ""}" style="width:100px">
					<span class="vs-amt" data-r="${this.esc(x.row)}">${format_currency(flt(x.qty) * flt(x.rate))}</span></div></div>`).join("")}
			<div class="vs-total">${__("Total")}: <span class="vs-btot">${format_currency(total())}</span></div>
			<button class="btn vs-big vs-blue vs-sub-go">${__("Submit")}<small>${h.quote ? __("Quotation final ho jayegi, stock nahi niklega") : __("Bill final ho jayega")}</small></button>
			${h.can_edit ? `<button class="btn btn-default vs-bedit" style="width:100%;margin-bottom:6px">✏️ ${__("Maal badlein (bundle / pieces / customer)")}</button>` : ""}
			${h.can_delete ? `<button class="btn btn-default vs-bdel" style="width:100%;color:var(--red-600)">🗑 ${h.quote ? __("Ye quotation khatam karo") : __("Ye draft bill khatam karo")}</button>` : ""}`);
		this.$root.find(".vs-bedit").on("click", () => this.edit_sale(h.quote ? "Quotation" : "Sales Invoice", h.name));
		this.$root.find(".vs-bdel").on("click", () => this.delete_draft(h.quote ? "Quotation" : "Sales Invoice", h.name, h.customer_name, () => {
			this.view = h.quote ? "home" : "history";
			this.render();
		}));
		this.$root.find(".vs-back").on("click", () => { this.view = h.quote ? "home" : "history"; this.render(); });
		this.$root.find(".vs-rate").on("input", (e) => {
			const row = $(e.currentTarget).attr("data-r");
			const x = h.items.find((y) => y.row === row);
			this.$root.find(`.vs-amt[data-r="${row}"]`).text(format_currency(flt(x.qty) * flt($(e.currentTarget).val())));
			if (x.cost) this.$root.find(`.vs-cost[data-r="${row}"]`).css("color", flt($(e.currentTarget).val()) < x.cost ? "var(--red-600)" : "");
			this.$root.find(".vs-btot").text(format_currency(total()));
		});
		this.$root.find(".vs-sub-go").on("click", () => {
			const rates = {};
			let bad = false;
			this.$root.find(".vs-rate").each((_, el) => { const v = flt($(el).val()); if (v <= 0) bad = true; rates[$(el).attr("data-r")] = v; });
			if (bad) { frappe.msgprint(__("Har line ka rate likhein.")); return; }
			const low = h.items.filter((x) => x.cost && flt(rates[x.row]) < x.cost).length;
			if (h.quote) {
				frappe.confirm(__("Quotation {0} final hogi: {1}. Pakka?", [h.name, format_currency(total())])
					+ (low ? `<br><b style="color:var(--red-600)">${__("{0} line(s) ka rate kharid se kam hai.", [low])}</b>` : ""), () =>
					frappe.call({ method: VS_API + "submit_quote", args: { quotation: h.name, rates: JSON.stringify(rates) }, freeze: true }).then((r) => {
						if (!r.message) return;
						frappe.show_alert({ message: __("Quotation ban gayi"), indicator: "green" }, 5);
						this.result = { doctype: "Quotation", name: r.message.name, quote: 1, total: r.message.total };
						this.view = "done";
						this.render();
					}));
				return;
			}
			frappe.confirm(__("Bill {0} submit hoga: {1}. Pakka?", [h.name, format_currency(total())])
				+ (low ? `<br><b style="color:var(--red-600)">${__("{0} line(s) ka rate kharid se kam hai.", [low])}</b>` : ""), () =>
				frappe.call({ method: VS_API + "submit_bill", args: { invoice: h.name, rates: JSON.stringify(rates) }, freeze: true }).then((r) => {
					if (!r.message) return;
					frappe.show_alert({ message: __("Bill submit ho gaya"), indicator: "green" }, 5);
					this.bill = Object.assign({}, h, { docstatus: 1, outstanding: r.message.total, total: r.message.total, pending_amount: 0 });
					this.pay_state = null;
					this.view = "pay";  // straight on to payment; "Baad mein" leaves it for later
					this.render();
				}));
		});
	}

	view_pay() {
		const h = this.bill;
		const owner = frappe.user.has_role("System Manager");
		const base = Math.max(flt(h.outstanding) - flt(h.pending_amount), 0);
		this.pay_mode = this.pay_mode || "cash";
		const ps = this.pay_state = this.pay_state && this.pay_state.bill === h.name ? this.pay_state
			: { bill: h.name, open: null, others: [], amount: base, discount: "", reference: "", date: frappe.datetime.get_today(), amt_touched: false, file: null, ocr: null, extra_as: null };
		const online = this.pay_mode === "online";
		const adv = h.kind === "advance";
		// other open bills of this customer ticked to be paid with the same money; the oldest bill is filled first
		const picked = (ps.open || []).filter((b) => ps.others.includes(b.name));
		const due = flt(base + picked.reduce((a, b) => a + flt(b.due), 0), 2);
		const me = (ps.open || []).find((b) => b.name === h.name);
		const chain = picked.length ? (ps.open || []).filter((b) => b.name === h.name || ps.others.includes(b.name)) : [];
		if (picked.length && !me) chain.push({ name: h.name, due: base });
		const short = (n) => this.esc(n.replace(/^ACC-SINV-\d{4}-0*/, "SI-"));
		this.$root.html(`
			<div class="vs-bar"><button class="btn btn-default btn-sm vs-back">&larr; ${__("Baad mein")}</button><b>${adv ? __("Advance") : __("Payment")}</b></div>
			<div class="vs-target vs-green-bg"><div><b>${this.cname(h.customer_name, h.customer_ur)}</b> <span>${this.esc(h.customer)}</span></div>
				<div>${this.esc(h.name)} &middot; ${__("Baqi")}: <b>${format_currency(base)}</b>${flt(h.pending_amount) ? ` <small>(${format_currency(h.pending_amount)} ${__("confirm ka intezar")})</small>` : ""}</div>
				${adv ? `<div><small>${__("Bill abhi submit nahi hua: ye advance Sales Order mein lagega")}</small></div>` : ""}</div>
			${(ps.open || []).some((b) => b.name !== h.name) ? `<div class="vs-card" style="border-left:4px solid var(--blue-500)">
				<div><b>${__("Isi payment se aur bill bhi settle karein?")}</b></div>
				${ps.open.filter((b) => b.name !== h.name).map((b) => `<label style="display:flex;gap:10px;align-items:flex-start;margin:8px 0 0;font-weight:normal">
					<input type="checkbox" class="vs-pob" data-n="${this.esc(b.name)}" ${ps.others.includes(b.name) ? "checked" : ""} style="margin-top:4px">
					<span style="flex:1"><b>${short(b.name)}</b> &middot; ${frappe.datetime.str_to_user(b.date)} <small class="vs-muted">${this.esc(b.project || __("Veneer sale"))}${b.text ? ` &middot; ${this.esc(b.text)}` : ""}</small></span>
					<b>${format_currency(b.due)}</b></label>`).join("")}
				${picked.length ? `<div class="vs-total" style="margin-top:8px">${__("{0} bill ka kul baqi", [picked.length + 1])}: ${format_currency(due)}</div>` : ""}</div>` : ""}
			<div class="vs-credit-box"></div>
			<label style="margin-top:10px">📷 ${__("Picture (slip / screenshot)")}</label><input type="file" class="form-control vs-pimg" accept="image/*,application/pdf">
			<div class="vs-ocr"></div>
			<div class="vs-btns" style="margin:10px 0">
				<button class="btn ${!online ? "btn-primary" : "btn-default"} vs-pm" data-m="cash" style="flex:1">💵 ${__("Cash")}</button>
				<button class="btn ${online ? "btn-primary" : "btn-default"} vs-pm" data-m="online" style="flex:1">🏦 ${__("Online Transfer")}</button></div>
			<label>${__("Amount (jo paise aaye)")}</label><input class="form-control vs-pamt" inputmode="decimal" value="${this.esc(String(ps.amount))}">
			${adv ? "" : `<label style="margin-top:8px">${__("Discount (agar diya)")}</label><input class="form-control vs-pdis" inputmode="decimal" placeholder="0" value="${this.esc(String(ps.discount))}">
			<div class="vs-muted"><small>${__("Discount likhne se Amount khud kam ho jata hai. Sirf discount dena ho (paisa nahi aaya) to Amount 0 likhein.")}</small></div>`}
			${online ? `<label style="margin-top:8px">${__("Reference / Transaction ID")} *</label><input class="form-control vs-pref" value="${this.esc(ps.reference)}">
				<label style="margin-top:8px">${__("Slip ki date")}</label><input type="date" class="form-control vs-pdate" value="${this.esc(ps.date)}" max="${frappe.datetime.get_today()}">` : ""}
			<div class="vs-muted" style="margin-top:6px">${owner
				? (!online ? __("Cash seedha Cash account mein darj hoga.") : __("Paise company ke bank account mein, slip ki date par darj honge."))
				: (!online ? __("Ye cash owner ko dena hai. Owner ke tick karne par payment darj hogi.") : __("Owner bank mein check karke confirm karenge, tab payment darj hogi."))}</div>
			<div class="vs-total vs-pcalc"></div>
			<button class="btn vs-big vs-blue vs-pgo">${adv ? __("Confirm: Advance") : __("Confirm: Payment")}</button>`);
		if (!adv) this.load_credit(h, base);
		if (!adv && !ps.open) {
			frappe.call({ method: VS_API + "open_bills", args: { customer: h.customer } }).then((r) => {
				ps.open = r.message || [];
				if (this.view === "pay" && this.pay_state === ps && ps.open.some((b) => b.name !== h.name)) this.render();
			});
		}
		this.$root.find(".vs-pob").on("change", (e) => {
			const n = $(e.currentTarget).attr("data-n"), b = ps.open.find((x) => x.name === n), on = $(e.currentTarget).is(":checked");
			ps.others = on ? ps.others.concat(n) : ps.others.filter((x) => x !== n);
			ps.extra_as = null;
			if (!ps.amt_touched) ps.amount = Math.max(flt(due + (on ? 1 : -1) * flt(b.due) - flt(ps.discount), 2), 0);
			this.render();
		});
		const $amt = this.$root.find(".vs-pamt"), $dis = this.$root.find(".vs-pdis");
		// money over the bill: Round off (income, the bill closes and the ledger shows no difference)
		// or Advance (stays on the customer's account); until chosen, up to Rs 10 rounds off
		const extra_as = (ex) => ps.extra_as || (ex <= 10 ? "round" : "credit");
		const extra_txt = (ex) => extra_as(ex) === "round"
			? __("{0} bill se zyada: round off mein jayenge, bill poora ho jayega", [format_currency(ex)])
			: __("{0} bill se zyada: customer ke khate mein advance (credit) rahenge", [format_currency(ex)]);
		const split_txt = () => {
			// which bill gets how much, and what stays open on it
			if (!chain.length) return "";
			let left = Math.min(flt(ps.amount) + flt(ps.discount), due);
			return `<div style="font-weight:normal;margin-top:6px">${chain.map((b) => {
				const part = Math.min(flt(b.due), left), rest = flt(b.due - part, 2);
				left = flt(left - part, 2);
				return `<div>${short(b.name)}: <b>${format_currency(part)}</b> ${rest <= 0.99 ? `<span style="color:var(--green-600)">✓ ${__("poora")}</span>` : `<span style="color:var(--red-600)">${__("baqi")} ${format_currency(rest)}</span>`}</div>`;
			}).join("")}</div>`;
		};
		const calc = () => {
			ps.amount = $amt.val(); ps.discount = $dis.val();
			const left = due - flt(ps.amount) - flt(ps.discount);
			const extra_ok = !adv && flt(ps.discount) <= 0 && due > 0.99;  // a bill may be paid a little over
			this.$root.find(".vs-pcalc").html(left >= -0.99
				? `${__("Is ke baad baqi")}: ${format_currency(left)}`
				: !extra_ok
					? `<span style="color:var(--red-600)">${__("Amount + discount baqi se {0} zyada hai", [format_currency(-left)])}</span>`
					: `<div class="vs-btns" style="margin-bottom:6px">
						<button class="btn btn-sm ${extra_as(-left) === "round" ? "btn-primary" : "btn-default"} vs-xas" data-x="round" style="flex:1">${__("Round off")}<br><small>${__("Ledger barabar")}</small></button>
						<button class="btn btn-sm ${extra_as(-left) === "credit" ? "btn-primary" : "btn-default"} vs-xas" data-x="credit" style="flex:1">${__("Advance")}<br><small>${__("Customer ke khate mein")}</small></button></div>
						<span class="vs-bill">${extra_txt(-left)}</span>
						${(ps.open || []).length > picked.length + 1 ? `<div style="font-weight:normal">👆 ${__("Is customer ka aur bill bhi khula hai: upar tick karein to zyada paise us mein lagenge.")}</div>` : ""}`)
				.append(split_txt());
		};
		this.$root.find(".vs-pcalc").on("click", ".vs-xas", (e) => { ps.extra_as = $(e.currentTarget).attr("data-x"); calc(); });
		$amt.on("input", () => { ps.amt_touched = true; calc(); });
		$dis.on("input", () => {
			// a discount lowers what is paid, it never adds on top
			if (!ps.amt_touched) $amt.val(Math.max(flt(due - flt($dis.val()), 2), 0));
			calc();
		});
		this.$root.find(".vs-pref").on("input", (e) => { ps.reference = $(e.currentTarget).val(); });
		this.$root.find(".vs-pdate").on("change", (e) => { ps.date = $(e.currentTarget).val(); });
		calc();
		// picture is only attached on upload; reading the reference is a separate button
		const show_ocr = () => {
			const img = ps.file && (ps.file.type || "").startsWith("image/");
			const $o = this.$root.find(".vs-ocr");
			$o.html(`${ps.file ? `<div class="vs-muted"><small>📎 ${this.esc(ps.file.name || __("picture"))} ${__("lagi hui hai")}</small></div>` : ""}
				${online && img ? `<button class="btn btn-default btn-sm vs-ocrgo" style="margin-top:6px">🔍 ${ps.ocr ? __("Dobara parho") : __("Reference parho (picture se)")}</button>` : ""}
				${online && ps.file && !img ? `<div class="vs-muted"><small>${__("PDF se reference nahi parha jata, khud likh dein.")}</small></div>` : ""}
				${this.ocr_html(ps.ocr, due)}`);
			$o.find(".vs-ocrgo").on("click", () => {
				$o.html(`<div class="vs-muted">⏳ ${__("Picture parh raha hai...")}</div>`);
				this.read_slip(ps.file).then((o) => {
					if (this.view !== "pay" || this.pay_state !== ps) return;
					ps.ocr = o || { failed: true };
					if (o && o.reference) { ps.reference = o.reference; }
					if (o && o.date) ps.date = o.date;
					if (o && o.amount && !ps.amt_touched && (!adv || flt(o.amount) <= due + 0.99)) { ps.amount = o.amount; ps.amt_touched = true; }
					this.render();
				});
			});
		};
		show_ocr();
		this.$root.find(".vs-pimg").on("change", (e) => {
			const file = (e.currentTarget.files || [])[0];
			if (!file) return;
			ps.file = file; ps.ocr = null;
			show_ocr();
		});
		this.$root.find(".vs-back").on("click", () => this.pay_done());
		this.$root.find(".vs-pm").on("click", (e) => { this.pay_mode = $(e.currentTarget).attr("data-m"); this.render(); });
		this.$root.find(".vs-pgo").on("click", () => {
			const amount = flt($amt.val()), discount = flt($dis.val());
			const reference = (this.$root.find(".vs-pref").val() || "").trim();
			const posting_date = this.$root.find(".vs-pdate").val() || null;
			const file = (this.$root.find(".vs-pimg")[0].files || [])[0] || ps.file;
			if (amount + discount <= 0) { frappe.msgprint(__("Amount likhein.")); return; }
			if (amount <= 0 && picked.length) { frappe.msgprint(__("Sirf discount ek waqt mein ek hi bill par lagta hai. Doosre bill ka tick hata dein.")); return; }
			const extra = flt(amount + discount - due, 2);
			if (extra > 0.99 && (adv || discount > 0 || due <= 0.99)) { frappe.msgprint(__("Amount + discount baqi raqam se zyada hai.")); return; }
			if (amount > 0 && online && !reference) { frappe.msgprint(__("Online payment ka Reference / Transaction ID likhna zaroori hai.")); return; }
			const msg = amount > 0
				? `${online ? __("Online") : __("Cash")}: <b>${format_currency(amount)}</b>${discount ? `, ${__("Discount")}: <b>${format_currency(discount)}</b>` : ""}${online ? `<br>Ref: <b>${this.esc(reference)}</b> &middot; ${frappe.datetime.str_to_user(posting_date)}` : ""}`
				: `${__("Sirf discount")}: <b>${format_currency(discount)}</b> (${__("koi paisa nahi")})`;
			const extra_note = extra > 0.99 ? `<br><span class="vs-bill">${extra_txt(extra)}</span>` : "";
			frappe.confirm(msg + extra_note + split_txt(), async () => {
				const image = file ? await this.shrink(file) : null;
				const r = adv
					? await frappe.call({ method: VS_API + "record_advance", freeze: true,
						args: { sales_order: h.name, mode: this.pay_mode, amount, reference, image, posting_date: online ? posting_date : null } })
					: await frappe.call({ method: VS_API + "record_payment", freeze: true,
						args: { invoice: h.name, mode: this.pay_mode, amount, discount, reference, image, posting_date: online ? posting_date : null,
							extra_as: extra > 0.99 ? extra_as(extra) : null, others: JSON.stringify(picked.map((b) => b.name)) } });
				if (!r || !r.message) return;
				frappe.msgprint(r.message.status === "pending"
					? { title: __("Payment owner ko bhej di"), indicator: "orange", message: __("Owner ke confirm karne par darj hogi.") }
					: { title: __("Payment darj ho gayi"), indicator: "green",
						message: `${this.esc(r.message.name)}<br>${(r.message.bills || []).length > 1
							? r.message.bills.map((b) => `${short(b.name)}: ${b.outstanding > 0.99 ? `${__("baqi")} ${format_currency(b.outstanding)}` : `✓ ${__("poora")}`}`).join("<br>")
							: `${adv ? __("Project par ab baqi") : __("Bill par ab baqi")}: ${format_currency(r.message.outstanding)}`}` });
				if (this.pay_back && this.pay_back.npdone && this.np_result)
					this.np_result.advance = { name: r.message.name, amount, status: r.message.status, mode: this.pay_mode };
				this.pay_mode = null;
				this.pay_done();
			});
		});
	}

	ocr_html(o, due) {
		if (!o) return "";
		if (o.failed || (!o.reference && !o.amount)) return `<div class="vs-muted"><small>${__("Picture se kuch parha nahi gaya, khud likh dein.")}</small></div>`;
		const diff = o.amount ? flt(due - o.amount, 2) : 0;
		return `<div class="vs-ocrbox">📷 <b>${__("Picture se mila")}</b> (${__("check kar lein")}):
			${o.reference ? `<br>Ref: <b>${this.esc(o.reference)}</b>` : ""}
			${o.amount ? `<br>${__("Amount")}: <b>${format_currency(o.amount)}</b>` : ""}
			${o.date ? `<br>${__("Date")}: <b>${frappe.datetime.str_to_user(o.date)}</b>` : ""}
			${o.amount && diff > 0.99 ? `<br><span class="vs-warn-txt">${__("Bill ka baqi {0} hai: {1} ka farq. Discount dena ho to Discount mein likhein.", [format_currency(due), format_currency(diff)])}</span>` : ""}
			${o.amount && diff < -0.99 ? `<br><span class="vs-bill">${__("Slip ki raqam bill ke baqi se {0} zyada hai.", [format_currency(-diff)])}</span>` : ""}</div>`;
	}

	read_slip(file) {
		// reads a bank slip / screenshot on the phone itself (Tesseract OCR), nothing is sent anywhere
		const load = () => window.Tesseract ? Promise.resolve() : new Promise((ok, fail) => {
			const sc = document.createElement("script");
			sc.src = "https://cdn.jsdelivr.net/npm/tesseract.js@5.1.1/dist/tesseract.min.js";
			sc.onload = ok; sc.onerror = fail;
			document.head.appendChild(sc);
		});
		return load().then(async () => {
			if (!this.ocr_worker) this.ocr_worker = await window.Tesseract.createWorker("eng");
			const { data } = await this.ocr_worker.recognize(file);
			return VeneerScan.parse_slip(data.text);
		}).catch(() => null);
	}

	static parse_slip(text) {
		const t = (text || "").replace(/\r/g, "");
		const fix = (tok) => {
			tok = tok.replace(/[\s\-]/g, "").toUpperCase();
			const m = tok.match(/^([A-Z]{0,6})(.*)$/);  // bank prefix (UBL, MBMB, FT...) then mostly digits
			let rest = m[2];
			if ((rest.match(/\d/g) || []).length >= rest.length * 0.7)
				rest = rest.replace(/[OQD]/g, "0").replace(/[IL|]/g, "1").replace(/S/g, "5").replace(/B/g, "8").replace(/Z/g, "2");
			return (m[1] + rest).replace(/[^A-Z0-9]/g, "");
		};
		const label = /(?:REF(?:ERENCE)?\s*(?:#|NO\.?|NUMBER|ID)?|T\.?I\.?D|TRX\s*ID|TXN\s*(?:ID|NO\.?)|TRANS(?:ACTION)?\s*(?:ID|NO\.?|#|REF(?:ERENCE)?(?:\s*NO\.?)?)|RRN|STAN|RAAST\s*ID)\s*[:#.\-]*\s*([A-Z0-9][A-Z0-9 \-]{5,40})/i;
		let reference = null, strong = false;
		const m = t.match(label);
		if (m) { reference = fix(m[1].split(/\s{2,}|\n/)[0]); strong = reference.length >= 6; }
		if (!strong) {
			const toks = (t.toUpperCase().match(/[A-Z0-9]{8,}/g) || [])
				.filter((x) => (x.match(/\d/g) || []).length >= 6 && !/^PK\d/.test(x) && !/^03\d{9}$/.test(x) && !/^\d{1,2}\d{1,2}20\d\d$/.test(x));
			toks.sort((a, b) => b.length - a.length);
			reference = toks[0] ? fix(toks[0]) : null;
		}
		const am = t.match(/(?:PKR|Rs\.?)\s*([\d,]+(?:\.\d{1,2})?)/i);
		const dm = t.match(/(\d{1,2})[\/\-.](\d{1,2})[\/\-.](\d{2,4})/);
		let date = null;
		if (dm) {
			const y = dm[3].length === 2 ? "20" + dm[3] : dm[3];
			const iso = `${y}-${dm[2].padStart(2, "0")}-${dm[1].padStart(2, "0")}`;  // slips are day/month/year
			if (!isNaN(Date.parse(iso)) && iso <= frappe.datetime.get_today()) date = iso;
		}
		return { reference, strong, amount: am ? parseFloat(am[1].replace(/,/g, "")) : null, date };
	}

	shrink(file) {
		// phone photos are big: send a 1600px JPEG (a PDF goes as it is)
		return new Promise((resolve) => {
			const reader = new FileReader();
			reader.onload = () => {
				if (!file.type.startsWith("image/")) { resolve(reader.result); return; }
				const img = new Image();
				img.onload = () => {
					const k = Math.min(1, 1600 / Math.max(img.width, img.height));
					const c = document.createElement("canvas");
					c.width = Math.round(img.width * k); c.height = Math.round(img.height * k);
					c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
					resolve(c.toDataURL("image/jpeg", 0.8));
				};
				img.onerror = () => resolve(reader.result);
				img.src = reader.result;
			};
			reader.onerror = () => resolve(null);
			reader.readAsDataURL(file);
		});
	}

	// customer's credit (paid more / advance / return) on the payment screen: put it on this bill, or pay it back
	load_credit(h, due) {
		const owner = frappe.user.has_role("System Manager");
		frappe.call({ method: VS_API + "customer_credit", args: { customer: h.customer } }).then((r) => {
			const c = r.message || {};
			const $b = this.$root.find(".vs-credit-box");
			if (!$b.length || this.bill !== h) return;
			const free = flt(c.loose), back = flt(c.free), adv = flt(c.advance);
			if (free <= 0.99 && adv <= 0.99) { $b.empty(); return; }
			$b.html(`<div class="vs-card" style="border-left:4px solid var(--green-500)">
				${free > 0.99 ? `<div>💰 ${__("Customer ka credit")}: <b>${format_currency(free)}</b></div>
					<div class="vs-muted"><small>${__("Pehle zyada aaye paise / advance / return jo abhi kisi bill mein nahi lage")}</small></div>` : ""}
				${adv > 0.99 ? `<div>📁 ${__("Project advance")}: <b>${format_currency(adv)}</b> <small>(${(c.projects || []).map((x) => this.esc(x)).join(", ")})</small></div>` : ""}
				${due > 0.99 ? `<button class="btn btn-success btn-sm vs-cadj" style="width:100%;margin-top:6px">${__("Credit se adjust karein")}<br>
					<small>${__("Customer ka credit aur is bill ke project ka advance is bill mein lagega, naya paisa nahi")}</small></button>` : ""}
				${free > 0.99 && (due <= 0.99 || owner) ? `<div class="vs-btns" style="margin-top:6px">
					${owner ? `${back > 0.99 ? `<button class="btn btn-default btn-sm vs-cref" style="flex:1">${__("Wapis bhejein")}</button>` : ""}
						<button class="btn btn-default btn-sm vs-clink" style="flex:1">${__("Project/Bill se jorein")}</button>` : ""}
					${due <= 0.99 ? `<button class="btn btn-default btn-sm vs-ckeep" style="flex:1">${__("Credit hi rehne dein")}</button>` : ""}</div>` : ""}</div>`);
			$b.find(".vs-cadj").on("click", () => frappe.confirm(__("{0} ka credit bill {1} par lagayein?", [this.esc(h.customer_name), h.name]), () =>
				frappe.call({ method: VS_API + "adjust_credit", args: { invoice: h.name }, freeze: true }).then((x) => {
					const m = x.message;
					if (!m) return;
					frappe.show_alert({ message: __("Credit se {0} adjust ho gaye. Bill par baqi: {1}", [format_currency(m.adjusted), format_currency(m.outstanding)]), indicator: "green" }, 7);
					this.bill = Object.assign({}, h, { outstanding: m.outstanding });
					this.pay_state = null;
					this.render();
				})));
			$b.find(".vs-cref").on("click", () => this.refund_dialog(h.customer, back, () => this.render()));
			$b.find(".vs-clink").on("click", () => this.link_dialog(h.customer, () => { this.pay_state = null; this.render(); }));
			$b.find(".vs-ckeep").on("click", () => {
				frappe.show_alert({ message: __("Credit customer ke khate mein rahega, agle bill mein kaam aayega."), indicator: "blue" }, 5);
				this.reset(); this.render();
			});
		});
	}

	// owner: join a customer's loose money with one of his bills or open projects, so it stops showing as credit
	link_dialog(customer, after, fixed) {
		Promise.all([
			frappe.call({ method: VS_API + "customer_credit", args: { customer } }),
			frappe.call({ method: VS_API + "link_targets", args: { customer } }),
		]).then(([a, b]) => {
			const vs = ((a.message || {}).vouchers || []).filter((v) => v.kind === "credit");
			const t = b.message || {};
			if (!vs.length) { frappe.msgprint(__("Is customer ka koi khula credit nahi.")); return; }
			const targets = fixed ? [{ k: "Project|" + fixed.project, label: `${__("Project")}: ${fixed.project} · ${fixed.project_name || ""}` }]
				: [...(t.bills || []).map((x) => ({ k: "Sales Invoice|" + x.name,
					label: `${__("Bill")}: ${x.name} · ${frappe.datetime.str_to_user(x.posting_date)} · ${__("baqi")} ${format_currency(x.outstanding_amount)}` })),
				...(t.projects || []).map((x) => ({ k: "Project|" + x.name, label: `${__("Project")}: ${x.name} · ${x.project_name}` }))];
			if (!targets.length) { frappe.msgprint(__("Is customer ka koi khula bill ya project nahi.")); return; }
			const vlabel = (v) => `${v.vn} · ${v.date ? frappe.datetime.str_to_user(v.date) : ""} · ${format_currency(v.amount)}${v.ref ? " · " + v.ref : ""}`;
			const d = new frappe.ui.Dialog({
				title: __("Project/Bill se jorein"),
				fields: [
					{ fieldtype: "Select", fieldname: "v", label: __("Kaun sa paisa?"), options: vs.map(vlabel).join("\n"), default: vlabel(vs[0]), reqd: 1 },
					{ fieldtype: "Select", fieldname: "t", label: __("Kis ke saath jorna hai?"), options: targets.map((x) => x.label).join("\n"), default: targets[0].label, reqd: 1 },
					{ fieldtype: "HTML", fieldname: "h", options: `<div class="vs-muted"><small>${__("Bill chunein to paisa us bill par lag jayega. Project chunein to pehle us project ke baqi bill par lagega, bacha hua project ka advance ban jayega.")}</small></div>` },
				],
				primary_action_label: __("Jorein"),
				primary_action: (val) => {
					const v = vs.find((x) => vlabel(x) === val.v), tg = targets.find((x) => x.label === val.t);
					if (!v || !tg) return;
					const [tt, tn] = tg.k.split("|");
					frappe.call({ method: VS_API + "link_credit", freeze: true, args: { voucher_type: v.vt, voucher: v.vn, target_type: tt, target: tn } }).then((r) => {
						if (!r.message) return;
						d.hide();
						frappe.show_alert({ message: r.message.message, indicator: "green" }, 6);
						if (after) after(r.message.credit);
					});
				},
			});
			d.show();
		});
	}

	refund_dialog(customer, credit, after) {
		const d = new frappe.ui.Dialog({
			title: __("Credit wapis bhejein"),
			fields: [
				{ fieldtype: "HTML", fieldname: "h", options: `<div class="vs-muted">${__("Customer ka credit")}: <b>${format_currency(credit)}</b></div>` },
				{ fieldtype: "Currency", fieldname: "amount", label: __("Kitne wapis bhejne hain?"), default: credit, reqd: 1 },
				{ fieldtype: "Select", fieldname: "mode", label: __("Kaise?"), options: "Cash\nOnline", default: "Cash", reqd: 1 },
				{ fieldtype: "Data", fieldname: "reference", label: __("Reference / Transaction ID"), depends_on: "eval:doc.mode=='Online'" },
				{ fieldtype: "Date", fieldname: "date", label: __("Slip ki date"), default: frappe.datetime.get_today(), depends_on: "eval:doc.mode=='Online'" },
			],
			primary_action_label: __("Wapis bhejein"),
			primary_action: (v) => {
				if (flt(v.amount) <= 0 || flt(v.amount) > credit + 0.01) { frappe.msgprint(__("Amount credit ({0}) se zyada nahi ho sakta.", [format_currency(credit)])); return; }
				if (v.mode === "Online" && !(v.reference || "").trim()) { frappe.msgprint(__("Online payment ka Reference / Transaction ID likhna zaroori hai.")); return; }
				frappe.call({ method: VS_API + "refund_credit", freeze: true,
					args: { customer, mode: v.mode === "Online" ? "online" : "cash", amount: v.amount, reference: v.reference || null, posting_date: v.date || null } }).then((r) => {
					const m = r.message;
					if (!m) return;
					d.hide();
					frappe.msgprint({ title: __("Paise wapis bhej diye"), indicator: "green",
						message: `${this.esc(m.name)} &middot; ${format_currency(v.amount)}<br>${__("Baqi credit")}: ${format_currency(m.credit.net)}` });
					if (after) after(m.credit);
				});
			},
		});
		d.show();
	}

	share(invoice, how, doctype) {
		frappe.call({ method: VS_API + "share_bill", args: { invoice, doctype: doctype || "Sales Invoice" }, freeze: true }).then(async (r) => {
			const m = r.message;
			if (!m) return;
			const go = async () => {
				if (how === "print") { window.open(m.print, "_blank"); return; }
				if (how === "wa") {
					if (!m.wa) frappe.show_alert({ message: __("Customer ka phone number nahi mila, WhatsApp mein khud chunein."), indicator: "orange" }, 6);
					const wa = `https://wa.me/${m.wa || ""}?text=${encodeURIComponent(m.message)}`;
					if (!window.open(wa, "_blank")) window.location.href = wa;
					return;
				}
				try {
					const blob = await (await fetch(m.pdf)).blob();
					const file = new File([blob], `${invoice}.pdf`, { type: "application/pdf" });
					if (navigator.canShare && navigator.canShare({ files: [file] })) {
						// only the PDF goes out - no message text with it
						await navigator.share({ files: [file] });
						return;
					}
				} catch (err) {
					if (err && err.name === "AbortError") return;
				}
				if (!window.open(m.pdf, "_blank")) window.location.href = m.pdf;
			};
			if (m.draft) frappe.confirm(doctype === "Quotation" ? __("Ye quotation abhi Draft hai. Phir bhi bhejein?")
				: __("Ye bill abhi Draft hai (rate/amount final nahi). Phir bhi bhejein?"), go);
			else go();
		});
	}

	view_return() {
		const h = this.ret.bill;
		const rows = h.items.filter((x) => x.can_return && x.pieces - x.returned > 0.05);
		this.$root.html(`
			<div class="vs-bar"><button class="btn btn-default btn-sm vs-back">&larr; ${__("Wapis")}</button><b>${__("Maal wapis (Return)")}</b></div>
			<div class="vs-target vs-green-bg"><div><b>${this.cname(h.customer_name, h.customer_ur)}</b> <span>${this.esc(h.customer)}</span></div>
				<div>${this.esc(h.name)} &middot; ${frappe.datetime.str_to_user(h.date)} &middot; ${format_currency(h.total)}</div></div>
			<div class="vs-sub">${__("Har bundle ke saamne likhein kitne pieces wapis aaye")}</div>
			${rows.map((x) => `<div class="vs-card">
				<div>${x.bundle_no ? `<b>#${this.esc(x.bundle_no)}</b> ` : ""}${this.esc(x.wood)} <span class="vs-muted">${this.esc(x.bundle_id)}</span></div>
				<div class="vs-muted">${__("Bika")}: ${this.num(x.pieces)} pcs${x.returned ? ` &middot; ${__("pehle wapis")}: ${this.num(x.returned)}` : ""} &middot; ${__("Rate")} ${format_currency(x.rate)}/${this.esc(x.uom)}</div>
				<div class="vs-wrow"><span>${__("Wapis pieces")}:</span>
					<input class="form-control vs-rp" data-r="${this.esc(x.row)}" inputmode="decimal" placeholder="0" style="width:80px">
					<span class="vs-muted">${__("max")} ${this.num(x.pieces - x.returned)}</span></div>
			</div>`).join("")}
			<div class="vs-warn" style="margin-top:10px">${__("Rules: sirf veneer sale ka maal wapis hota hai (project ka nahi), aur sirf poore, bina kate pieces. Strips / cut pieces wapis nahi hote.")}</div>
			<label class="vs-dl" style="margin-top:8px"><input type="checkbox" class="vs-rok">
				<span>${__("Maine check kar liya: pieces poore hain, kate hue nahi, aur kharab nahi.")}</span></label>
			<button class="btn vs-big vs-blue vs-rgo">${__("Confirm: Return")}<small>${__("Pieces usi bundle mein wapis jayenge")}</small></button>`);
		this.$root.find(".vs-back").on("click", () => { this.view = "history"; this.render(); });
		this.$root.find(".vs-rgo").on("click", () => {
			const lines = [];
			this.$root.find(".vs-rp").each((_, el) => { const v = flt($(el).val()); if (v > 0) lines.push({ row: $(el).attr("data-r"), pieces: v }); });
			if (!lines.length) { frappe.msgprint(__("Kitne pieces wapis aaye, likhein.")); return; }
			if (!this.$root.find(".vs-rok").is(":checked")) { frappe.msgprint(__("Pehle check karke tick lagayein ke pieces poore aur bina kate hain.")); return; }
			const send = (refund) => frappe.call({ method: VS_API + "make_return",
				args: { invoice: h.name, lines: JSON.stringify(lines), refund: refund || "" }, freeze: true }).then((r) => {
				const m = r.message;
				if (!m) return;
				if (m.ask) {
					const d = new frappe.ui.Dialog({
						title: __("Customer ke paise ka kya karein?"),
						fields: [{ fieldtype: "HTML", fieldname: "h" }],
					});
					d.fields_dict.h.$wrapper.html(`<p>${__("Return ki raqam")}: <b>${format_currency(m.amount)}</b><br>
						${__("Is bill par baqi")}: <b>${format_currency(m.outstanding)}</b><br>
						${__("Customer ke paise jo wapis bante hain")}: <b>${format_currency(m.refund)}</b>
						<br><small class="vs-muted">${__("(bill ka baqi aur diya hua discount pehle kaat liya gaya)")}</small></p>
						<button class="btn btn-primary vs-cash" style="width:100%;margin-bottom:8px">${__("Cash wapis dein")}</button>
						<button class="btn btn-default vs-credit" style="width:100%">${__("Khate mein credit rakhein (agli khareedari mein katega)")}</button>`);
					d.$wrapper.find(".vs-cash").on("click", () => { d.hide(); send("cash"); });
					d.$wrapper.find(".vs-credit").on("click", () => { d.hide(); send("credit"); });
					d.show();
					return;
				}
				if (m.pending) {
					frappe.msgprint({ title: __("Return owner ko bhej diya"), indicator: "orange",
						message: `${this.esc(m.name)} &middot; ${format_currency(m.amount)}<br>${__("Owner pieces check karke confirm karenge, tab pieces bundle mein wapis aayenge.")}${m.mode === "cash" ? "<br>" + __("Jo cash wapis diya, wo aap ke cash hisaab se minus hoga.") : ""}` });
					this.view = "history";
					this.render();
					return;
				}
				const how = { bill: __("Bill ki raqam kam ho gayi."), credit: __("Customer ke khate mein credit rakh diya."),
					cash: m.payment ? __("Cash wapis: {0} ({1}).", [format_currency(m.refund), m.payment]) : __("Cash wapis ki entry Muaz Sahab karenge.") }[m.mode] || "";
				frappe.msgprint({ title: __("Return ho gaya"), indicator: "green",
					message: `${__("Credit Note")}: <a href="/app/sales-invoice/${encodeURIComponent(m.name)}">${this.esc(m.name)}</a> &middot; ${format_currency(m.amount)}<br>${how}${m.discount_back ? `<br>${__("Discount wapis liya")}: ${format_currency(m.discount_back)}` : ""}<br>${__("Pieces bundle mein wapis aa gaye.")}` });
				this.view = "history";
				this.render();
			});
			frappe.confirm(__("{0} bundle(s) ka maal wapis lena hai. Pakka?", [lines.length]), () => send(""));
		});
	}

	// ------------------------------------------------------------ edit a sale / quotation
	edit_sale(doctype, name) {
		frappe.call({ method: VS_API + "sale_edit_data", args: { doctype, name }, freeze: true }).then((r) => {
			const m = r.message;
			if (!m) return;
			this.mode = "sale";
			this.target = m.customer;
			this.edit = { doctype: m.doctype, name: m.name, docstatus: m.docstatus, quote: m.quote };
			this.lines = (m.lines || []).map((l) => {
				const pcs = flt(l.pieces);
				return { info: l.info, pieces: pcs, rate: flt(l.rate), strips: l.strips || null, csize: l.csize || null,
					sqft: this.sqft_of(l.info, pcs, flt(l.info.avail_pieces)) };
			}).concat((m.waste || []).map((w) => ({ waste: true, wood_item: w.wood_item, sizes: w.sizes || [], pieces: flt(w.pieces),
				sqft: flt(w.sqft, 3), rate: flt(w.rate), info: { item_name: w.wood_item, bundle_no: "Waste", bundle_id: "", L: "-", W: "-" } })));
			this.view = "scan";
			this.render();
		});
	}

	change_customer() {
		const d = new frappe.ui.Dialog({
			title: __("Customer badlein"),
			fields: [{ fieldtype: "Link", fieldname: "customer", options: "Customer", label: __("Customer"), reqd: 1 }],
			primary_action_label: __("Badlein"),
			primary_action: (v) => frappe.call({ method: VS_API + "customers", args: { txt: v.customer } }).then((r) => {
				const c = (r.message || []).find((x) => x.name === v.customer) || { name: v.customer, customer_name: v.customer };
				this.target = c;
				d.hide();
				this.render();
			}),
		});
		d.show();
	}

	line_bill(l) {
		// what one sale line is billed in: SQFT, the customer's Sq.Ft, or RFT for strips
		if (l.waste) return { qty: flt(l.sqft, 3), uom: "SQFT" };
		if (l.strips) return { qty: flt(l.strips.rft, 3), uom: "RFT" };
		const b = this.bill_sqft(l);
		return b ? { qty: b, uom: "Sq.Ft" } : { qty: flt(l.sqft, 3), uom: "SQFT" };
	}

	view_erates() {
		// owner: a submitted bill being changed - rates first, then the old bill is cancelled and the new one submitted
		const total = () => this.lines.reduce((a, l) => a + this.line_bill(l).qty * flt(l.rate), 0);
		this.$root.html(`
			<div class="vs-bar"><button class="btn btn-default btn-sm vs-back">&larr; ${__("Wapis")}</button><b>✏️ ${this.esc(this.edit.name)}: ${__("Rate")}</b></div>
			${this.target_html()}
			${this.lines.map((l, i) => { const b = this.line_bill(l); return `<div class="vs-card">
				<div>${l.waste ? `<b>${__("Waste")}</b> ` : `<b>#${this.esc(l.info.bundle_no || "-")}</b> `}${this.esc(l.info.item_name)}</div>
				<div class="vs-muted">${this.num(l.pieces)} pcs &middot; ${this.num(b.qty)} ${this.esc(b.uom)}</div>
				<div class="vs-wrow"><span>${__("Rate")} / ${this.esc(b.uom)}:</span>
					<input class="form-control vs-erate" data-i="${i}" inputmode="decimal" value="${flt(l.rate) || ""}" style="width:100px">
					<span class="vs-eamt" data-i="${i}">${format_currency(b.qty * flt(l.rate))}</span></div></div>`; }).join("")}
			<div class="vs-total">${__("Total")}: <span class="vs-etot">${format_currency(total())}</span></div>
			<button class="btn vs-big vs-blue vs-ego">${__("Save: naya bill")}<small>${__("Purana {0} cancel, naya bill submit; payment us par jur jayegi", [this.esc(this.edit.name)])}</small></button>`);
		this.$root.find(".vs-back").on("click", () => { this.view = "confirm"; this.render(); });
		this.$root.find(".vs-erate").on("input", (e) => {
			const i = cint($(e.currentTarget).attr("data-i")), l = this.lines[i];
			l.rate = flt($(e.currentTarget).val());
			this.$root.find(`.vs-eamt[data-i="${i}"]`).text(format_currency(this.line_bill(l).qty * flt(l.rate)));
			this.$root.find(".vs-etot").text(format_currency(total()));
		});
		this.$root.find(".vs-ego").on("click", () => {
			if (this.lines.some((l) => !(flt(l.rate) > 0))) { frappe.msgprint(__("Har line ka rate likhein.")); return; }
			const name = this.edit.name;
			frappe.confirm(__("Bill {0} cancel ho kar naya bill banega: {1}. Pakka?", [this.esc(name), format_currency(total())]), () => {
				const args = {
					invoice: name, customer: this.target.name,
					lines: JSON.stringify(this.lines.filter((l) => !l.waste).map((l) => ({ bundle_id: l.info.bundle_id, pieces: l.pieces, rate: flt(l.rate),
						strips: l.strips ? { sl: l.strips.sl, sw: l.strips.sw, sc: l.strips.sc } : null,
						bill_L: l.csize ? l.csize.L : null, bill_W: l.csize ? l.csize.W : null }))),
					waste: JSON.stringify(this.lines.filter((l) => l.waste).map((l) => ({ item_code: l.wood_item, sqft: l.sqft, rate: flt(l.rate),
						sizes: (l.sizes || []).map((z) => ({ L: z.L, W: z.W, pcs: z.pcs })) }))),
				};
				frappe.call({ method: VS_API + "edit_submitted_sale", args, freeze: true, freeze_message: __("Naya bill ban raha hai...") }).then((r) => {
					const m = r.message;
					if (!m) return;
					frappe.msgprint({ title: __("Bill badal gaya"), indicator: "green", message: `${__("Purana")}: ${this.esc(m.old)} (${__("cancel")})<br>
						${__("Naya")}: <b>${this.esc(m.name)}</b> &middot; ${format_currency(m.total)}<br>
						${m.moved ? `${__("Purani payment / discount naye bill par")}: ${format_currency(m.moved)}<br>` : ""}
						${m.left_over > 0.99 ? `<span class="vs-warn-txt">${__("Customer ke khate mein credit bacha")}: ${format_currency(m.left_over)}</span><br>` : ""}
						${__("Baqi")}: <b>${format_currency(m.outstanding)}</b>` });
					this.edit = null;
					this.lines = [];
					this.view = "history";
					this.render();
				});
			});
		});
	}

	// ------------------------------------------------------------ new project (Project + Sales Order + bill)
	start_newproj(back) {
		const go = () => {
			const D = this.np_data || {};
			this.np = { back: back || "pick", customer: null, title: "", lines: [this.np_line("work")], discount: "", note: "", note_touched: false,
				intake: 0, mat: [{ what: "", L: "", W: "", pcs: "1" }], mat_note: "" };
			if (!(D.work || []).length) { frappe.msgprint(__("Kaam ki koi item (BOM wali) nahi mili.")); return; }
			this.view = "newproj";
			this.render();
		};
		if (this.np_data) { go(); return; }
		frappe.call({ method: VS_API + "project_form", freeze: true }).then((r) => { this.np_data = r.message || {}; go(); });
	}

	fill_project(p, only_material) {
		// a project with only the customer's material: write its design / wood / rate (the sizes come in ready), or correct the material
		const back = this.view === "proj" ? "proj" : (this.view === "phist" ? "phist" : "pick");
		const go = () => {
			const rec = p.received || {}, m = (p.project_name || "").match(/^.*? - (.*) \(\d{1,2}\/\d{1,2}\/\d{4}\)$/);
			const l = this.np_line("work"), s = (v) => this.inch_text(v);
			l.customer_sheet = 1;
			l.sizes = (rec.rows || []).map((z) => ({ sL: s(z.L), sW: s(z.W), L: s(z.L), W: s(z.W), pcs: String(flt(z.pcs)) }));
			this.np = { back, fill: p.project, received: rec, intake: only_material ? 1 : 0, title: m ? m[1] : "",
				customer: { name: p.customer, customer_name: p.customer_name, customer_ur: p.customer_ur },
				mat: (rec.rows || []).map((z) => ({ what: z.what || "", L: s(z.L), W: s(z.W), pcs: String(flt(z.pcs)) })), mat_note: rec.note || "",
				lines: [l], discount: "", note: "", note_touched: false };
			this.view = "newproj";
			this.render();
		};
		if (this.np_data) go();
		else frappe.call({ method: VS_API + "project_form", freeze: true }).then((r) => { this.np_data = r.message || {}; go(); });
	}

	intake_html() {
		// 'only material came': sizes now, everything else later
		const np = this.np, inp = (z, k, f, ph, w, mode) => `<input class="form-control vs-im" data-k="${k}" data-f="${f}" ${mode ? `inputmode="${mode}"` : ""} placeholder="${ph}" value="${this.esc(z[f])}" style="${w ? `width:${w}px` : "flex:1;min-width:0"}">`;
		return `<div class="vs-sub">3. ${__("Customer kya de kar gaya")}</div>
			<div class="vs-card"><div class="vs-muted"><small>${__("Size inch mein: L x W x kitne piece. 40.5 = saadhe 40, 40-3 = 40 inch 3 sutar")}</small></div>
				${np.mat.map((z, k) => `<div style="border-bottom:1px solid var(--border-color);padding:8px 0">
					<div class="vs-wrow">${inp(z, k, "L", "L", 66, "decimal")}<span>x</span>${inp(z, k, "W", "W", 66, "decimal")}<span>x</span>${inp(z, k, "pcs", __("Pcs"), 58, "decimal")}
						${np.mat.length > 1 ? `<button class="btn btn-xs btn-default vs-imx" data-k="${k}" style="margin-left:auto">&times;</button>` : ""}</div>
					<div class="vs-wrow">${inp(z, k, "what", __("Kya hai (optional), jaise MDF 16mm, daraz"))}</div></div>`).join("")}
				<button class="btn btn-xs btn-default vs-imadd" style="margin-top:8px">+ ${__("Aur size")}</button>
				<div class="vs-muted vs-imtot" style="margin-top:8px"></div></div>
			<div class="vs-sub">4. ${__("Koi baat yaad rakhni ho (optional)")}</div>
			<textarea class="form-control vs-imnote" rows="2" placeholder="${__("Jaise design baad mein batayenge, Juma tak chahiye")}">${this.esc(np.mat_note)}</textarea>
			<button class="btn vs-big vs-blue vs-imgo">${np.fill ? __("Save") : __("Maal likh kar project banao")}<small>${__("Bill abhi nahi banega. Design, lakdi aur rate baad mein project se bharein.")}</small></button>`;
	}

	intake_bind() {
		const np = this.np;
		const tot = () => {
			const rows = np.mat.filter((z) => this.np_zsqft(z) > 0);
			this.$root.find(".vs-imtot").text(rows.length ? `${this.num(rows.reduce((a, z) => a + flt(z.pcs), 0))} ${__("piece")} · ${this.num(flt(rows.reduce((a, z) => a + this.np_zsqft(z), 0), 2))} sqft` : "");
		};
		tot();
		this.$root.find(".vs-im").on("input", (e) => { const $e = $(e.currentTarget); np.mat[cint($e.attr("data-k"))][$e.attr("data-f")] = $e.val(); tot(); });
		this.$root.find(".vs-imnote").on("input", (e) => { np.mat_note = $(e.currentTarget).val(); });
		this.$root.find(".vs-imadd").on("click", () => { np.mat.push({ what: (np.mat[np.mat.length - 1] || {}).what || "", L: "", W: "", pcs: "1" }); this.np_rerender(); });
		this.$root.find(".vs-imx").on("click", (e) => { np.mat.splice(cint($(e.currentTarget).attr("data-k")), 1); this.np_rerender(); });
		this.$root.find(".vs-imgo").on("click", () => {
			const rows = np.mat.filter((z) => z.what || z.L || z.W), bad = [];
			if (!np.customer) bad.push(__("Customer chunein."));
			if (!rows.length) bad.push(__("Kam az kam ek size likhein."));
			if (rows.some((z) => !this.np_zsqft(z))) bad.push(__("Har line mein L, W aur kitne piece likhein."));
			if (bad.length) { frappe.msgprint({ title: __("Ye theek karein"), indicator: "red", message: bad.join("<br>") }); return; }
			const data = { customer: np.customer.name, title: np.title, rows, note: np.mat_note };
			frappe.call({ method: VS_API + "save_intake", args: { data: JSON.stringify(data), project: np.fill || "" }, freeze: true }).then((r) => {
				if (!r.message) return;
				frappe.show_alert({ message: __("Maal likh liya: {0}", [r.message.project]), indicator: "green" }, 6);
				this.np = null;
				this.open_project(r.message.project);
			});
		});
	}

	edit_project(project) {
		// the project's order opens in the same form; saving changes the order and makes its bill again
		const back = this.view === "proj" ? "proj" : (this.view === "phist" ? "phist" : "pick");
		const load = () => frappe.call({ method: VS_API + "project_edit_data", args: { project }, freeze: true }).then((r) => {
			const m = r.message;
			if (!m) return;
			this.np = { back, edit: m.project, project_name: m.project_name, customer: m.customer, title: m.title || "",
				lines: m.lines || [], discount: flt(m.discount) ? String(m.discount) : "", note: m.note || "", note_touched: !!m.note,
				bills: m.bills || [] };
			this.view = "newproj";
			this.render();
		});
		if (this.np_data) load();
		else frappe.call({ method: VS_API + "project_form", freeze: true }).then((r) => { this.np_data = r.message || {}; load(); });
	}

	np_line(kind) {
		const D = this.np_data || {};
		if (kind === "sheet") return { kind, mm: "18", company: D.sheet_company || "ZRK", qty: "1", rate: "" };
		if (kind === "veneer") return { kind, waste: 0, item_code: "", wood: "", sizes: [{ L: "", W: "", pcs: "" }], rate: "" };
		const work = D.work || [];
		const def = (work.find((w) => w.name === "Face Making + Pressing") || work[0] || {}).name || "";
		return { kind: "work", item_code: def, wood: "", customer_sheet: 0, sizes: [{ L: "", W: "", pcs: "1", sL: "", sW: "" }], rate: "" };
	}

	np_zsqft(z) {
		return flt((this.parse_inch(z.L) * this.parse_inch(z.W) * flt(z.pcs)) / 144, 3);
	}

	np_sqft(l) {
		if (cint(l.sqft_mode)) return flt(l.sqft, 3);
		return flt((l.sizes || []).reduce((a, z) => a + this.np_zsqft(z), 0), 3);
	}

	np_pcs(l) {
		return (l.sizes || []).filter((z) => this.np_zsqft(z) > 0).reduce((a, z) => a + flt(z.pcs), 0);
	}

	np_perpc(l) {
		return l.kind === "work" && cint(l.per_piece);
	}

	np_qty(l) {
		if (l.kind === "sheet" || l.kind === "other") return flt(l.qty, 3);
		if (this.np_perpc(l)) return flt(l.pqty, 3) || this.np_pcs(l);  // billed per piece / set
		return this.np_sqft(l);
	}

	np_unit(l) {
		return l.kind === "sheet" ? __("sheet") : this.np_perpc(l) ? __("piece") : "sqft";
	}

	np_amount(l) {
		return flt(this.np_qty(l) * flt(l.rate), 2);
	}

	np_total() {
		return flt(this.np.lines.reduce((a, l) => a + this.np_amount(l), 0), 2);
	}

	wood_dialog(list, onpick) {
		// list: [{value, en, ur}] - tap a wood; search works in Urdu and in English
		const d = new frappe.ui.Dialog({ title: __("Lakdi chunein"), fields: [{ fieldtype: "HTML", fieldname: "h" }] });
		const $h = d.fields_dict.h.$wrapper;
		$h.html(`<input type="search" class="form-control vs-wsrch" placeholder="${__("Talaash karein (Urdu ya English)")}" style="margin-bottom:8px">
			<div class="vs-wlist" style="max-height:55vh;overflow-y:auto"></div>`);
		const draw = (q) => {
			q = (q || "").trim().toLowerCase();
			const rows = list.filter((w) => !q || (w.en || "").toLowerCase().includes(q) || (w.ur || "").includes(q));
			$h.find(".vs-wlist").html(rows.map((w) => `<button class="btn btn-default vs-wpick" data-v="${this.esc(w.value)}"
				style="display:flex;justify-content:space-between;align-items:center;gap:8px;width:100%;margin-bottom:6px;white-space:normal">
				<span dir="rtl" style="font-size:17px">${this.esc(w.ur || w.en)}</span><small style="opacity:.75">${this.esc(w.en)}</small></button>`).join("")
				|| `<div class="vs-muted">${__("Kuch nahi mila")}</div>`);
		};
		draw("");
		$h.on("input", ".vs-wsrch", (e) => draw(e.target.value));
		$h.on("click", ".vs-wpick", (e) => { d.hide(); onpick($(e.currentTarget).attr("data-v")); });
		d.show();
	}

	wood_ur_text(txt) {
		// "Walnut Burl + Sapelli" -> its Urdu reading (for Urdu users, under the English the bill will show)
		const m = {};
		((this.np_data || {}).wood_names || []).forEach((w) => { if (w.ur) m[w.en.toLowerCase()] = w.ur; });
		return (txt || "").split(/\s*\+\s*/).map((p) => m[p.trim().toLowerCase()] || p.trim()).filter(Boolean).join(" + ");
	}

	np_wood(l) {
		if (l.kind === "other") return (l.text || [])[0] || l.item_code || "";
		if (l.kind === "sheet") return `${l.company || ""} ${l.mm}mm MDF Sheet`.trim();
		if (l.kind === "veneer" && !cint(l.waste)) {
			const w = ((this.np_data || {}).woods || []).find((x) => x.name === l.item_code);
			return ((w && w.item_name) || l.item_code || "").replace(/\s*\(Old\)\s*$/, "");
		}
		return (l.wood || "").trim();
	}

	design_levels() {
		return [["Asaan", __("Asaan"), "var(--green-600)"], ["Darmiyana", __("Darmiyana"), "var(--orange-600)"], ["Mushkil", __("Mushkil"), "var(--red-600)"]];
	}

	np_design_html(l, i) {
		// how hard the design is + its picture: only for staff, to rate later work; never on the customer's bill
		const pic = l.design_new || (l.design_clear ? "" : l.design_pic);
		return `<div class="vs-wrow" style="flex-wrap:wrap"><span class="vs-npzl">${__("Design")}</span>
				${this.design_levels().map(([v, t]) => `<button class="btn btn-xs ${l.design_level === v ? "btn-primary" : "btn-default"} vs-npdl" data-i="${i}" data-v="${v}">${t}</button>`).join("")}
				<label class="btn btn-xs btn-default" style="margin:0">📷 ${pic ? __("Tasveer badlein") : __("Design ki tasveer")}<input type="file" accept="image/*" class="vs-npdp" data-i="${i}" style="display:none"></label></div>
			${pic ? `<div style="margin-top:6px;display:flex;gap:8px;align-items:flex-start"><img src="${this.esc(pic)}" style="max-width:140px;max-height:110px;border-radius:6px">
				<button class="btn btn-xs btn-default vs-npdx" data-i="${i}">&times;</button></div>` : ""}`;
	}

	design_edit(x, done) {
		// an old bill line: write its design level / add its picture
		const d = new frappe.ui.Dialog({ title: __("Design: {0}", [this.esc(x.customer_name)]), fields: [{ fieldtype: "HTML", fieldname: "h" }],
			primary_action_label: __("Save"), primary_action: async () => {
				const file = ($h.find("input[type=file]")[0].files || [])[0];
				const image = file ? await this.shrink(file) : null;
				frappe.call({ method: VS_API + "set_design", args: { row: x.row, level, image }, freeze: true }).then((r) => { if (r.message) { d.hide(); done(); } });
			} });
		const $h = d.fields_dict.h.$wrapper;
		let level = x.level || "";
		const draw = () => $h.find(".vs-dl").html(this.design_levels().map(([v, t]) => `<button class="btn btn-sm ${level === v ? "btn-primary" : "btn-default"}" data-v="${v}">${t}</button>`).join(" "));
		$h.html(`<div>${this.esc(x.wood)} &middot; ${frappe.datetime.str_to_user(x.date)}</div><div class="vs-dl" style="margin:10px 0"></div>
			<label>📷 ${__("Design ki tasveer")}</label><input type="file" accept="image/*" class="form-control">`);
		draw();
		$h.on("click", ".vs-dl button", (e) => { const v = $(e.currentTarget).attr("data-v"); level = level === v ? "" : v; draw(); });
		d.show();
	}

	rate_dialog(i) {
		// past rates for this line's veneer and kind of work: this customer first, then others; a tap puts the rate in the line
		const np = this.np, l = np.lines[i], c = np.customer || {}, is_work = l.kind === "work";
		const wood = l.kind === "veneer" && !cint(l.waste) ? (l.item_code ? this.np_wood(l) : "") : (l.wood || "").trim();
		if (!wood && !c.name) { frappe.msgprint(__("Pehle customer chunein ya lakdi likhein.")); return; }
		// every past rate is per sqft; on a per-piece line it is turned into the price of one piece of this line's size
		const per_pc = this.np_perpc(l) ? this.np_sqft(l) / (this.np_qty(l) || 1) : 0;
		const use_rate = (x) => x.unit !== "sqft" ? 0 : !this.np_perpc(l) ? x.rate : Math.round((x.rate * per_pc) / 10) * 10;
		const uname = (u) => u === "piece" ? __("piece") : u === "rft" ? "rft" : "sqft";
		const works = ["Face Making + Laser + Pressing", "Face Making + Pressing", "Face Making"];
		if (is_work && !works.includes(l.item_code)) works.unshift(l.item_code);
		let work = is_work ? l.item_code : "", all = [];
		const d = new frappe.ui.Dialog({ title: __("Purane rate"), fields: [{ fieldtype: "HTML", fieldname: "h" }] });
		const $h = d.fields_dict.h.$wrapper, muted = "color:var(--text-muted)";
		const row = (x, who) => {
			const k = all.push(x) - 1, lv = this.design_levels().find((v) => v[0] === x.level);
			return `<div style="border:1px solid var(--border-color);border-radius:8px;padding:8px 10px;margin-bottom:6px">
				<div style="display:flex;justify-content:space-between;gap:8px;align-items:baseline">
					<span>${who ? `<b>${this.esc(x.customer_name)}</b> &middot; ` : ""}${frappe.datetime.str_to_user(x.date)}</span>
					<b style="font-size:16px;white-space:nowrap">Rs ${this.np_money(x.rate)}<small> / ${uname(x.unit)}</small></b></div>
				<div>${this.esc(x.wood)}${!who && wood && x.exact ? ` <small style="color:var(--green-600)">✓ ${__("yehi veneer")}</small>` : ""}</div>
				<small style="${muted}">${this.esc(x.item)}${x.no_type ? ` (${__("kaam ki qisam likhi nahi")})` : ""} &middot; ${x.piece_rate
					? `${this.num(x.sqft)} sqft &middot; ${__("bill par")}: ${this.num(x.qty)} ${__("piece")} @ ${this.np_money(x.piece_rate)}` : `${this.num(x.qty)} ${uname(x.unit)}`}${x.sizes.length
					? ` &middot; ${x.sizes.map((z) => this.esc(z)).join(", ")}${x.more ? ` +${x.more}` : ""}` : ""}${x.net_rate
					? `<br>${__("Discount ke baad")}: Rs ${this.np_money(x.net_rate)}` : ""}</small>
				${x.image ? `<div><img class="vs-rhimg" src="${this.esc(x.image)}" style="height:90px;max-width:100%;border-radius:6px;margin-top:6px;cursor:zoom-in"></div>` : ""}
				<div style="display:flex;gap:6px;align-items:center;margin-top:6px">
					${lv ? `<b style="color:${lv[2]}">${lv[1]}</b>` : ""}
					<button class="btn btn-xs btn-default vs-rhdes" data-k="${k}">✎ ${x.level || x.image ? __("Design") : __("Design likhein")}</button>
					${use_rate(x) ? `<button class="btn btn-xs btn-default vs-rhuse" data-k="${k}" style="margin-left:auto">${__("Ye rate lagao")}${per_pc ? ` (${this.np_money(use_rate(x))} / ${__("piece")})` : ""}</button>` : ""}</div></div>`;
		};
		const part = (title, rows, who) => rows.length ? `<div style="font-weight:600;margin:10px 0 6px">${title}</div>${rows.map((x) => row(x, who)).join("")}` : "";
		const load = () => frappe.call({ method: VS_API + "rate_history", freeze: true, args: { customer: c.name || "", wood,
			kind: is_work ? "work" : cint(l.waste) ? "waste" : "veneer", project: np.edit || "", work, level: l.design_level || "" } }).then((r) => {
			const m = r.message;
			if (!m) return;
			all = [];
			const own = c.name ? (part(`${this.esc(c.customer_name || c.name)}: ${m.own_match || !wood ? __("pichle rate") : __("ye veneer pehle nahi liya, doosre kaam ke rate")}`, m.own)
				|| `<div style="${muted};margin-top:8px">${__("Is customer ka aisa purana kaam nahi mila.")}</div>`) : "";
			const others = wood ? (part(__("Yehi veneer, doosre customers"), m.same, 1) + part(__("Milta julta veneer"), m.similar, 1)
				|| `<div style="${muted};margin-top:8px">${__("Doosre customers mein ye veneer nahi mila.")}</div>`)
				: `<div style="${muted};margin-top:8px">${__("Lakdi likhein to doosre customers ke rate bhi aayenge.")}</div>`;
			const chips = is_work ? `<div style="display:flex;flex-wrap:wrap;gap:6px;margin:8px 0">${works.concat("").map((w) =>
				`<button class="btn btn-xs ${w === work ? "btn-primary" : "btn-default"} vs-rhw" data-w="${this.esc(w)}">${w ? this.esc(w.replace("Face Making", "Face")) : __("Sab")}</button>`).join("")}</div>` : "";
			$h.html(`<div style="max-height:70vh;overflow-y:auto">${wood ? `<div>🪵 <b>${this.esc(wood)}</b>${l.design_level ? ` &middot; ${__(l.design_level)}` : ""}</div>` : ""}${chips}${own}${others}</div>`);
			d.show();
		});
		$h.on("click", ".vs-rhw", (e) => { work = $(e.currentTarget).attr("data-w"); load(); });
		$h.on("click", ".vs-rhimg", (e) => { const s = e.currentTarget.style; s.height = s.height === "auto" ? "90px" : "auto"; });
		$h.on("click", ".vs-rhdes", (e) => this.design_edit(all[cint($(e.currentTarget).attr("data-k"))], load));
		$h.on("click", ".vs-rhuse", (e) => {
			d.hide();
			this.$root.find(`.vs-np-l[data-i="${i}"][data-f="rate"]`).val(use_rate(all[cint($(e.currentTarget).attr("data-k"))])).trigger("input");
		});
		load();
	}

	np_money(v) {
		return flt(v, 2).toLocaleString("en-US", { maximumFractionDigits: 2 });
	}

	np_note() {
		// the Note (terms) for the order and the bill: only the house's standard lines. Item details are not
		// repeated here (the bill's own lines show them); anything extra is typed into the Note box by hand.
		if (!this.np.lines.some((l) => this.np_qty(l))) return "";
		return ["Goods must be inspected at the factory before taking delivery.",
			"We are not responsible for any damage after goods leave our premises."].join("\n");
	}

	np_line_html(l, i) {
		const D = this.np_data || {};
		const old = !!l.so_item; // a row of the order being edited: its item stays the same
		const head = (icon, label) => `<div class="vs-nphead"><b>${icon} ${label}</b>${l.locked ? "<span>🔒</span>"
			: `<button class="btn btn-xs btn-danger vs-npdel" data-i="${i}">&times;</button>`}</div>
			${l.locked ? `<div class="vs-muted"><small>🔒 ${__("Deliver / kaam ho chuka: line hat nahi sakti")}</small></div>` : ""}`;
		const rate = (unit) => `<div class="vs-wrow"><span>${__("Rate")} / ${unit}:</span>
			<input class="form-control vs-np-l" data-i="${i}" data-f="rate" inputmode="decimal" value="${this.esc(l.rate)}" style="width:100px">
			<span class="vs-npq" data-i="${i}"></span><b class="vs-npa" data-i="${i}" style="margin-left:auto"></b></div>
			${D.manager && (l.kind === "work" || l.kind === "veneer") ? `<button class="btn btn-xs btn-default vs-nprh" data-i="${i}" style="margin-top:4px">📊 ${__("Purane rate dekhein")}</button>` : ""}`;
		const zin = (z, k, f, ph, w) => `<input class="form-control vs-np-z" data-i="${i}" data-z="${k}" data-f="${f}" inputmode="decimal" placeholder="${ph}" value="${this.esc(z[f])}" style="width:${w || 60}px">`;
		const sizes = (cs) => cint(l.sqft_mode) ? `<div class="vs-muted"><small>${(l.text || []).slice(1).map((t) => this.esc(t)).join("<br>") || __("Purani line")}</small></div>
			<div class="vs-wrow"><span class="vs-npzl">SQFT</span>
				<input class="form-control vs-np-l" data-i="${i}" data-f="sqft" inputmode="decimal" value="${this.esc(l.sqft)}" style="width:90px">
				<button class="btn btn-xs btn-default vs-npsz" data-i="${i}">${__("Size likhein")}</button></div>`
			: `<div class="vs-muted"><small>${cs ? __("Pehle customer ki sheet ka size, phir design ka size (charge design par lagega). 40.5 = saadhe 40, 40-3 = 40 inch 3 sutar")
				: __("Size inch mein: L x W x pieces. 40.5 = saadhe 40, 40-3 = 40 inch 3 sutar")}</small></div>
			${(l.sizes || []).map((z, k) => `<div class="vs-npz">
				${cs ? `<div class="vs-wrow"><span class="vs-npzl">${__("Sheet")}</span>${zin(z, k, "sL", "L")}<span>x</span>${zin(z, k, "sW", "W")}</div>` : ""}
				<div class="vs-wrow"><span class="vs-npzl">${cs ? __("Design") : __("Size")}</span>${zin(z, k, "L", "L")}<span>x</span>${zin(z, k, "W", "W")}<span>x</span>${zin(z, k, "pcs", __("Pcs"), 52)}
					<span class="vs-wsq vs-npzs" data-i="${i}" data-z="${k}"></span>
					${(l.sizes || []).length > 1 ? `<button class="btn btn-xs btn-default vs-npzdel" data-i="${i}" data-z="${k}">&times;</button>` : ""}</div></div>`).join("")}
			<button class="btn btn-xs btn-default vs-npzadd" data-i="${i}">+ ${__("Aur size")}</button>`;
		if (l.kind === "other") {
			return `<div class="vs-card vs-npl">${head("📄", this.esc(l.item_code))}
				<div class="vs-muted"><small>${(l.text || []).map((t) => this.esc(t)).join("<br>")}</small></div>
				<div class="vs-wrow"><span class="vs-npzl">${__("Qty")}</span>
					<input class="form-control vs-np-l" data-i="${i}" data-f="qty" inputmode="decimal" value="${this.esc(l.qty)}" style="width:90px"></div>
				${rate(__("qty"))}</div>`;
		}
		if (l.kind === "sheet") {
			return `<div class="vs-card vs-npl">${head("🟫", __("Sheet (hum denge)"))}
				<div class="vs-wrow"><span class="vs-npzl">${__("Motai")}</span>
					<input class="form-control vs-np-l" data-i="${i}" data-f="mm" list="vs-mmlist" inputmode="decimal" value="${this.esc(l.mm)}" style="width:70px" ${old ? "disabled" : ""}><span>mm</span>
					<span class="vs-npzl" style="margin-left:8px">${__("Company")}</span>
					<input class="form-control vs-np-l" data-i="${i}" data-f="company" value="${this.esc(l.company)}" style="width:90px"></div>
				<div class="vs-wrow"><span class="vs-npzl">${__("Kitni sheets")}</span>
					<input class="form-control vs-np-l" data-i="${i}" data-f="qty" inputmode="decimal" value="${this.esc(l.qty)}" style="width:70px"></div>
				${rate(__("sheet"))}</div>`;
		}
		if (l.kind === "veneer") {
			const waste = cint(l.waste);
			return `<div class="vs-card vs-npl">${head("🪵", __("Veneer dena (customer ko)"))}
				<label class="vs-npchk"><input type="checkbox" class="vs-np-lc" data-i="${i}" data-f="waste" ${waste ? "checked" : ""} ${old ? "disabled" : ""}> ${__("Waste se dena hai")}</label>
				${waste ? `<div style="display:flex;gap:6px"><input class="form-control vs-np-l" data-i="${i}" data-f="wood" value="${this.esc(l.wood)}" placeholder="${__("Lakdi (bill par yehi naam aayega)")}">
					<button class="btn btn-default btn-sm vs-npwp" data-i="${i}" style="white-space:nowrap">🪵 ${__("Lakdi chunein")}</button></div>${this.UR ? `<div class="vs-muted vs-npwur" data-i="${i}" dir="rtl">${this.esc(this.wood_ur_text(l.wood))}</div>` : ""}
					<div class="vs-muted"><small>${__("Waste stock")}: ${this.num(D.waste)} sqft</small></div>`
				: `<div style="display:flex;gap:6px"><select class="form-control vs-np-l" data-i="${i}" data-f="item_code" ${old ? "disabled" : ""}><option value="">${__("Lakdi chunein")}</option>
					${(D.woods || []).map((w) => `<option value="${this.esc(w.name)}" ${w.name === l.item_code ? "selected" : ""}>${this.esc(this.UR && w.ur ? w.ur + " — " + w.item_name : w.item_name)}</option>`).join("")}</select>
					${old ? "" : `<button class="btn btn-default btn-sm vs-npwi" data-i="${i}" style="white-space:nowrap">🪵 ${__("Lakdi chunein")}</button>`}</div>
					<div class="vs-muted"><small>${__("Project banne ke baad card par 'Veneer do (scan)' se bundles chunein.")}</small></div>`}
				${sizes(false)}
				${rate("sqft")}</div>`;
		}
		const cs = cint(l.customer_sheet);
		return `<div class="vs-card vs-npl">${head("🛠", __("Kaam"))}
			<select class="form-control vs-np-l" data-i="${i}" data-f="item_code" ${old ? "disabled" : ""}>
				${(D.work || []).map((w) => `<option value="${this.esc(w.name)}" ${w.name === l.item_code ? "selected" : ""}>${this.esc(w.item_name || w.name)}</option>`).join("")}</select>
			<div style="display:flex;gap:6px;margin-top:6px"><input class="form-control vs-np-l" data-i="${i}" data-f="wood" value="${this.esc(l.wood)}" placeholder="${__("Lakdi (jaise Walnut Burl + Sapelli)")}">
				<button class="btn btn-default btn-sm vs-npwp" data-i="${i}" style="white-space:nowrap">🪵 ${__("Lakdi chunein")}</button></div>${this.UR ? `<div class="vs-muted vs-npwur" data-i="${i}" dir="rtl">${this.esc(this.wood_ur_text(l.wood))}</div>` : ""}
			<label class="vs-npchk"><input type="checkbox" class="vs-np-lc" data-i="${i}" data-f="customer_sheet" ${cs ? "checked" : ""}> ${__("Customer apni sheet laya hai")}</label>
			<label class="vs-npchk"><input type="checkbox" class="vs-np-lc" data-i="${i}" data-f="per_piece" ${cint(l.per_piece) ? "checked" : ""}> ${__("Rate per piece (No's)")}</label>
			${sizes(cs)}
			${cint(l.per_piece) ? `<div class="vs-wrow"><span class="vs-npzl">${__("Bill par kitne piece / set")}</span>
				<input class="form-control vs-np-l vs-nppq" data-i="${i}" data-f="pqty" inputmode="decimal" value="${this.esc(l.pqty || "")}" placeholder="${this.num(this.np_pcs(l))}" style="width:80px"></div>
				<div class="vs-muted"><small>${__("Khali chhorein to sizes ke saare piece gine jayenge. Bill par sizes bina sqft ke aayenge.")}</small></div>` : ""}
			${this.np_design_html(l, i)}
			${rate(cint(l.per_piece) ? __("piece") : "sqft")}</div>`;
	}

	np_calc() {
		const np = this.np;
		np.lines.forEach((l, i) => {
			const q = this.np_qty(l);
			this.$root.find(`.vs-npq[data-i="${i}"]`).text(q ? `${this.num(q)} ${this.np_unit(l)}${this.np_perpc(l) && this.np_sqft(l) ? ` (${this.num(this.np_sqft(l))} sqft)` : ""}` : "");
			if (this.np_perpc(l)) this.$root.find(`.vs-nppq[data-i="${i}"]`).attr("placeholder", this.num(this.np_pcs(l)));
			this.$root.find(`.vs-npa[data-i="${i}"]`).text(q && flt(l.rate) ? format_currency(this.np_amount(l)) : "");
			(l.sizes || []).forEach((z, k) => this.$root.find(`.vs-npzs[data-i="${i}"][data-z="${k}"]`).text(this.np_zsqft(z) ? this.num(this.np_zsqft(z)) : ""));
		});
		const tot = this.np_total(), disc = flt(np.discount);
		this.$root.find(".vs-nptot").html(`<div class="vs-total">${__("Total")}: ${format_currency(tot)}</div>
			${disc ? `<div class="vs-total">${__("Discount")}: - ${format_currency(disc)}</div><div class="vs-total">${__("Bill")}: ${format_currency(tot - disc)}</div>` : ""}`);
		if (!np.note_touched) this.$root.find(".vs-npnote").val(this.np_note());
	}

	np_rerender() {
		// keep the place on the page while the form changes shape
		const y = window.scrollY;
		this.$root.empty();
		this.view_newproj();
		window.scrollTo(0, y);
	}

	view_newproj() {
		const np = this.np, c = np.customer;
		this.$root.html(`
			<div class="vs-bar"><button class="btn btn-default btn-sm vs-back">&larr; ${__("Wapis")}</button><b>${np.edit ? `✏️ ${__("Project Edit")}: ${this.esc(np.edit)}` : np.fill ? `${np.intake ? "✏️" : "📝"} ${this.esc(np.fill)}` : __("Naya Project")}</b></div>
			${np.edit || np.fill ? "" : `<div style="display:flex;gap:6px;margin-bottom:8px">
				<button class="btn btn-sm ${np.intake ? "btn-default" : "btn-primary"} vs-npmode" data-v="0" style="flex:1">🛠 ${__("Poora project")}</button>
				<button class="btn btn-sm ${np.intake ? "btn-primary" : "btn-default"} vs-npmode" data-v="1" style="flex:1">📥 ${__("Sirf maal aya hai")}</button></div>`}
			${np.fill && !np.intake ? this.received_html(np.received) : ""}
			${np.edit ? `<div class="vs-muted" style="margin-bottom:6px">${(np.bills || []).some((b) => b.docstatus === 1)
				? __("Save par purana bill cancel ho kar naya banega; is ki payment / discount naye bill par jur jayenge.")
				: __("Save par order aur draft bill badal jayenge.")}</div>` : ""}
			<datalist id="vs-mmlist">${((this.np_data || {}).sheets || []).map((m) => `<option value="${this.esc(m)}">`).join("")}</datalist>
			<div class="vs-card">
				<div class="vs-sub" style="margin-top:0">1. ${__("Customer")}</div>
				${c ? `<div><b>${this.cname(c.customer_name, c.customer_ur)}</b> <span class="vs-muted">${this.esc(c.name)}</span> ${c.phones ? this.phone_btn(c, 0) : ""}
						${np.edit || np.fill ? "" : `<button class="btn btn-xs btn-default vs-npcchg">${__("Badlein")}</button>`}</div>`
					: `<input type="search" class="form-control vs-npcs" placeholder="${__("Customer ka naam ya phone")}">
						<div class="vs-npclist"></div>
						<button class="btn btn-default btn-sm vs-npnewc" style="margin-top:6px">+ ${__("Naya Customer")}</button>`}
				<div class="vs-sub">2. ${__("Kaam ka naam (optional)")}</div>
				<input class="form-control vs-np-in" data-f="title" value="${this.esc(np.title)}" placeholder="${__("Jaise Office Wall, Bed Back")}">
			</div>
			${np.intake ? this.intake_html() : `<div class="vs-sub">3. ${__("Kya kya hai")}</div>
			${np.lines.map((l, i) => this.np_line_html(l, i)).join("")}
			<div class="vs-btns" style="margin-bottom:10px">
				<button class="btn btn-default btn-sm vs-npadd" data-k="work">+ ${__("Kaam")}</button>
				<button class="btn btn-default btn-sm vs-npadd" data-k="sheet">+ ${__("Sheet")}</button>
				<button class="btn btn-default btn-sm vs-npadd" data-k="veneer">+ ${__("Veneer dena")}</button></div>
			<div class="vs-card">
				<div class="vs-wrow"><span style="flex:1">🏷️ ${__("Discount (Rs)")}</span>
					<input class="form-control vs-np-in" data-f="discount" inputmode="decimal" value="${this.esc(np.discount)}" style="width:120px"></div>
				<div class="vs-nptot"></div>
			</div>
			<div class="vs-sub">4. ${__("Note (order aur bill par jayega)")}</div>
			<textarea class="form-control vs-npnote" rows="6"></textarea>
			<div class="vs-muted"><small>${__("Note khud banta hai, aap badal sakte hain.")} <a class="vs-npnote-re" style="cursor:pointer">${__("Dobara banao")}</a></small></div>
			<button class="btn vs-big vs-blue vs-npgo">${np.edit ? __("Save (Edit)") : __("Project banao")}<small>${np.edit
				? (this.is_manager() ? __("Order badlega, bill dobara banega (submit)") : __("Order badlega, bill draft rahega"))
				: this.is_manager() ? __("Project, Sales Order aur Bill (submit) banenge")
				: __("Project, Sales Order aur Draft Bill banenge; owner submit karenge")}</small></button>`}`);
		if (np.intake) this.intake_bind();
		else {
			this.$root.find(".vs-npnote").val(np.note_touched ? np.note : this.np_note());
			this.np_calc();
		}
		this.$root.find(".vs-npmode").on("click", (e) => { np.intake = cint($(e.currentTarget).attr("data-v")); this.np_rerender(); });
		this.$root.find(".vs-back").on("click", () => {
			const go = () => {
				this.mode = "project";
				if ((np.edit || np.fill) && np.back === "proj") { this.open_project(np.edit || np.fill); return; }
				this.view = np.back === "phist" ? "phist" : "pick";
				this.render();
			};
			if (np.edit || np.fill) frappe.confirm(__("Edit chhor dein? Kuch nahi badlega."), go);
			else if (np.customer || this.np_total()) frappe.confirm(__("Form mein likha sab hat jayega. Wapis jayein?"), go);
			else go();
		});
		// customer
		const $cs = this.$root.find(".vs-npcs");
		let t = null;
		const load = (txt) => frappe.call({ method: VS_API + "customers", args: { txt } }).then((r) => {
			const rows = r.message || [];
			const $l = this.$root.find(".vs-npclist");
			$l.html(rows.slice(0, 8).map((x, k) => `<div class="vs-card vs-tap vs-npcrow" data-k="${k}" style="padding:8px 10px;margin:6px 0 0">
				<b>${this.cname(x.customer_name, x.customer_ur)}</b> ${this.cust_id(x)} ${this.phone_btn(x, k)}</div>`).join("")
				|| `<div class="vs-muted">${__("Kuch nahi mila.")}</div>`);
			$l.find(".vs-cph").on("click", (e) => { e.stopPropagation(); this.phone_dialog(rows[cint($(e.currentTarget).attr("data-k"))], () => load($cs.val())); });
			$l.find(".vs-npcrow").on("click", (e) => { np.customer = rows[cint($(e.currentTarget).attr("data-k"))]; this.np_rerender(); });
		});
		$cs.on("input", () => { clearTimeout(t); t = setTimeout(() => load($cs.val()), 300); });
		this.$root.find(".vs-npcchg").on("click", () => { np.customer = null; this.np_rerender(); });
		this.$root.find(".vs-cph").on("click", () => this.phone_dialog(np.customer, () => this.np_rerender()));
		this.$root.find(".vs-npnewc").on("click", () => this.new_customer((cust) => { np.customer = cust; this.np_rerender(); }));
		// fields
		this.$root.find(".vs-np-in").on("input", (e) => { np[$(e.currentTarget).attr("data-f")] = $(e.currentTarget).val(); this.np_calc(); });
		this.$root.find(".vs-np-l").on("input change", (e) => {
			const $e = $(e.currentTarget), l = np.lines[cint($e.attr("data-i"))];
			l[$e.attr("data-f")] = $e.val();
			if ($e.attr("data-f") === "wood") this.$root.find(`.vs-npwur[data-i="${$e.attr("data-i")}"]`).text(this.wood_ur_text(l.wood));
			this.np_calc();
		});
		this.$root.find(".vs-npwp").on("click", (e) => {
			const i = $(e.currentTarget).attr("data-i");
			this.wood_dialog(((this.np_data || {}).wood_names || []).map((w) => ({ value: w.en, en: w.en, ur: w.ur })), (v) => {
				const $in = this.$root.find(`.vs-np-l[data-i="${i}"][data-f="wood"]`), cur = ($in.val() || "").trim();
				$in.val(cur ? `${cur} + ${v}` : v).trigger("input");
			});
		});
		this.$root.find(".vs-npwi").on("click", (e) => {
			const i = $(e.currentTarget).attr("data-i");
			this.wood_dialog(((this.np_data || {}).woods || []).map((w) => ({ value: w.name, en: w.item_name, ur: w.ur })),
				(v) => this.$root.find(`select.vs-np-l[data-i="${i}"][data-f="item_code"]`).val(v).trigger("change"));
		});
		this.$root.find(".vs-np-lc").on("change", (e) => {
			const $e = $(e.currentTarget), l = np.lines[cint($e.attr("data-i"))];
			l[$e.attr("data-f")] = $e.is(":checked") ? 1 : 0;
			this.np_rerender();
		});
		this.$root.find(".vs-np-z").on("input", (e) => {
			const $e = $(e.currentTarget), i = cint($e.attr("data-i")), k = cint($e.attr("data-z")), f = $e.attr("data-f");
			const l = np.lines[i], z = l.sizes[k];
			z[f] = $e.val();
			if (f === "L" || f === "W") z.touched = 1;
			// customer's sheet: the design starts as the sheet's size until it is written
			if ((f === "sL" || f === "sW") && !z.touched) {
				const d = f === "sL" ? "L" : "W";
				z[d] = z[f];
				this.$root.find(`.vs-np-z[data-i="${i}"][data-z="${k}"][data-f="${d}"]`).val(z[d]);
			}
			this.np_calc();
		});
		this.$root.find(".vs-npzadd").on("click", (e) => {
			const l = np.lines[cint($(e.currentTarget).attr("data-i"))];
			l.sizes.push({ L: "", W: "", pcs: l.kind === "work" ? "1" : "", sL: "", sW: "" });
			this.np_rerender();
		});
		this.$root.find(".vs-npzdel").on("click", (e) => {
			np.lines[cint($(e.currentTarget).attr("data-i"))].sizes.splice(cint($(e.currentTarget).attr("data-z")), 1);
			this.np_rerender();
		});
		this.$root.find(".vs-npdl").on("click", (e) => {
			const l = np.lines[cint($(e.currentTarget).attr("data-i"))], v = $(e.currentTarget).attr("data-v");
			l.design_level = l.design_level === v ? "" : v;
			this.np_rerender();
		});
		this.$root.find(".vs-npdp").on("change", (e) => {
			const l = np.lines[cint($(e.currentTarget).attr("data-i"))], file = (e.currentTarget.files || [])[0];
			if (file) this.shrink(file).then((img) => { if (img) { l.design_new = img; l.design_clear = 0; this.np_rerender(); } });
		});
		this.$root.find(".vs-npdx").on("click", (e) => {
			const l = np.lines[cint($(e.currentTarget).attr("data-i"))];
			if (l.design_new) l.design_new = ""; else l.design_clear = 1;
			this.np_rerender();
		});
		this.$root.find(".vs-nprh").on("click", (e) => this.rate_dialog(cint($(e.currentTarget).attr("data-i"))));
		this.$root.find(".vs-npadd").on("click", (e) => { np.lines.push(this.np_line($(e.currentTarget).attr("data-k"))); this.np_rerender(); });
		this.$root.find(".vs-npdel").on("click", (e) => {
			const i = cint($(e.currentTarget).attr("data-i"));
			const go = () => { np.lines.splice(i, 1); this.np_rerender(); };
			if (np.lines[i].has_scan) frappe.confirm(__("Is line par scan hua maal / Work Order hai. Line hatane par woh bhi hat jayega (kaam shuru ho chuka ho to save par error aayega). Hatayein?"), go);
			else go();
		});
		this.$root.find(".vs-npsz").on("click", (e) => {
			const l = np.lines[cint($(e.currentTarget).attr("data-i"))];
			l.sqft_mode = 0;
			l.sizes = [{ L: "", W: "", pcs: l.kind === "work" ? "1" : "", sL: "", sW: "" }];
			this.np_rerender();
		});
		this.$root.find(".vs-npnote").on("input", (e) => { np.note_touched = true; np.note = $(e.currentTarget).val(); });
		this.$root.find(".vs-npnote-re").on("click", () => { np.note_touched = false; np.note = ""; this.$root.find(".vs-npnote").val(this.np_note()); });
		this.$root.find(".vs-npgo").on("click", () => this.np_submit());
	}

	np_submit() {
		const np = this.np;
		const bad = [];
		if (!np.customer) bad.push(__("Customer chunein."));
		if (!np.lines.length) bad.push(__("Kam az kam ek kaam / sheet / veneer likhein."));
		np.lines.forEach((l) => {
			const w = this.np_wood(l) || __("Line");
			if (l.kind === "work" && !(l.wood || "").trim()) bad.push(__("Har kaam ki lakdi likhein."));
			if (l.kind === "veneer" && !cint(l.waste) && !l.item_code) bad.push(__("Veneer ki lakdi chunein."));
			if (l.kind === "veneer" && cint(l.waste) && !(l.wood || "").trim()) bad.push(__("Waste wale veneer ki lakdi likhein."));
			if (l.kind === "sheet" && !flt(l.mm)) bad.push(__("Sheet ki motai (mm) likhein."));
			if (!this.np_qty(l)) bad.push(__("{0}: size / qty likhein.", [this.esc(w)]));
			if (this.np_perpc(l) && !this.np_sqft(l)) bad.push(__("{0}: sizes likhein (bill par aayenge).", [this.esc(w)]));
			if (!(flt(l.rate) > 0)) bad.push(__("{0}: rate likhein.", [this.esc(w)]));
		});
		const tot = this.np_total(), disc = flt(np.discount);
		if (disc < 0 || (disc && disc >= tot)) bad.push(__("Discount total se kam hona chahiye."));
		const note = np.note_touched ? np.note : this.np_note();
		if (!(note || "").trim()) bad.push(__("Note likhna zaroori hai."));
		if (bad.length) { frappe.msgprint({ title: __("Ye theek karein"), indicator: "red", message: [...new Set(bad)].join("<br>") }); return; }
		const summary = np.lines.map((l) => `${this.esc(this.np_wood(l))} &middot; ${this.num(this.np_qty(l))} ${this.np_unit(l)} @ ${format_currency(l.rate)} = <b>${format_currency(this.np_amount(l))}</b>`).join("<br>");
		const head = `<b>${this.esc(np.customer.customer_name)}</b>${np.title ? ` &middot; ${this.esc(np.title)}` : ""}<br>${summary}
			${disc ? `<br>${__("Discount")}: - ${format_currency(disc)}` : ""}<br><b>${__("Bill")}: ${format_currency(tot - disc)}</b>`;
		const data = { customer: np.customer.name, title: np.title, discount: disc, note,
			lines: np.lines.map((l) => Object.assign({}, l, { sizes: (l.sizes || []).filter((z) => this.np_zsqft(z) > 0) })) };
		const save = (with_advance) => {
			const call = np.edit
				? { method: VS_API + "update_project", args: { project: np.edit, data: JSON.stringify(data) }, freeze: true, freeze_message: __("Project badal raha hai...") }
				: { method: VS_API + "create_project", args: { data: JSON.stringify(data), project: np.fill || "" }, freeze: true, freeze_message: __("Project ban raha hai...") };
			frappe.call(call).then((r) => {
				if (!r.message) return;
				this.np_result = r.message;
				this.np = null;
				if (with_advance) { this.np_pay(); return; }  // straight on to the advance
				this.view = "npdone";
				this.render();
			});
		};
		if (np.edit) {
			frappe.confirm(`${head}<br><br>${(np.bills || []).some((b) => b.docstatus === 1) ? __("Purana bill cancel ho kar naya banega. Pakka?") : __("Order aur draft bill badal jayenge. Pakka?")}`, () => save(false));
			return;
		}
		// a new project always asks about the advance first: yes -> project, then the advance screen;
		// no -> one more check "without advance?" before the project is made
		const d = new frappe.ui.Dialog({ title: __("Project banana hai"), fields: [{ fieldtype: "HTML", fieldname: "h" }] });
		d.fields_dict.h.$wrapper.html(`${head}
			<div style="margin-top:6px"><small>${this.is_manager() ? __("Project, Sales Order aur Bill (submit) banenge.") : __("Project, Sales Order aur Draft Bill banenge.")}</small></div>
			<div style="font-weight:600;font-size:15px;margin:14px 0 8px">${__("Is project ka advance aaya hai?")}</div>
			<div style="display:flex;gap:8px">
				<button class="btn btn-success vs-adv-y" style="flex:1">💰 ${__("Haan, advance aaya")}</button>
				<button class="btn btn-default vs-adv-n" style="flex:1">${__("Nahi aaya")}</button></div>`);
		d.$wrapper.find(".vs-adv-y").on("click", () => { d.hide(); save(true); });
		d.$wrapper.find(".vs-adv-n").on("click", () => { d.hide(); frappe.confirm(`<b>${__("Bina advance ke project bana dun?")}</b>`, () => save(false)); });
		d.show();
	}

	np_pay() {
		// the advance for the project just made: into its bill when submitted, else on its Sales Order
		const r = this.np_result;
		this.bill = r.submitted
			? { kind: "bill", name: r.invoice, customer: r.customer, customer_name: r.customer_name, outstanding: r.total, total: r.total, pending_amount: 0 }
			: { kind: "advance", name: r.sales_order, customer: r.customer, customer_name: r.customer_name, outstanding: r.total, pending_amount: 0 };
		this.pay_back = { npdone: true };
		this.pay_state = null;
		this.pay_mode = null;
		this.view = "pay";
		this.render();
	}

	view_npdone() {
		const r = this.np_result;
		this.$root.html(`
			<div class="vs-done">&#10003;</div>
			<div class="vs-title">${r.edited ? __("Project badal gaya") : __("Project ban gaya")}</div>
			${r.edited && (r.old_bills || []).length ? `<div class="vs-center vs-muted"><small>${__("Purana bill")}: ${r.old_bills.map((n) => this.esc(n)).join(", ")} &rarr; ${__("naya")}: ${this.esc(r.invoice)}</small></div>` : ""}
			<div class="vs-center"><b>${this.esc(r.customer_name)}</b><br>${this.esc(r.project_name)}</div>
			<div class="vs-center vs-muted">${__("Bill")}: <b>${format_currency(r.total)}</b>${r.discount ? ` (${__("Discount")} ${format_currency(r.discount)})` : ""}
				&middot; ${r.submitted ? __("Submit ho gaya") : __("Draft: owner submit karenge")}</div>
			${r.edited ? "" : r.advance
				? `<div class="vs-center" style="color:var(--green-600)">💰 ${__("Advance")}: <b>${format_currency(r.advance.amount)}</b> (${r.advance.mode === "online" ? __("Online") : __("Cash")})
					&middot; ${r.advance.status === "pending" ? __("owner ke confirm karne par darj hoga") : this.esc(r.advance.name)}</div>`
				: `<div class="vs-center vs-muted">${__("Advance: nahi aaya")}</div>
					<button class="btn btn-success vs-npadv" style="width:100%;margin-bottom:8px">💰 ${__("Advance daalein")}</button>`}
			<div class="vs-center">
				<a class="btn btn-default" href="/app/project/${encodeURIComponent(r.project)}">${this.esc(r.project)}</a>
				<a class="btn btn-default" href="/app/sales-order/${encodeURIComponent(r.sales_order)}">${this.esc(r.sales_order)}</a>
				<a class="btn btn-default" href="/app/sales-invoice/${encodeURIComponent(r.invoice)}">${this.esc(r.invoice)}</a></div>
			${r.submitted ? `<div class="vs-btns"><button class="btn btn-success vs-npshare" data-h="wa" style="flex:1">WhatsApp</button>
				<button class="btn btn-default vs-npshare" data-h="pdf" style="flex:1">PDF Share</button></div>` : ""}
			<button class="btn vs-big vs-blue vs-npopen">${__("Project kholein")}<small>${__("Maal add, veneer scan, delivery yahan se")}</small></button>
			<button class="btn vs-big vs-light vs-new">${__("Wapis shuru par")}</button>`);
		this.$root.find(".vs-npshare").on("click", (e) => this.share(r.invoice, $(e.currentTarget).attr("data-h")));
		this.$root.find(".vs-npopen").on("click", () => this.open_project(r.project));
		this.$root.find(".vs-npadv").on("click", () => this.np_pay());
		this.$root.find(".vs-new").on("click", () => { this.reset(); this.render(); });
	}

	// ------------------------------------------------------------ new customer
	new_customer(on_pick) {
		const pick = on_pick || ((c) => this.choose_customer(c));
		const d = new frappe.ui.Dialog({
			title: __("Naya Customer"),
			fields: [
				{ fieldtype: "Data", fieldname: "customer_name", label: __("Naam"), reqd: 1 },
				{ fieldtype: "Data", fieldname: "phone", label: __("Phone"), reqd: 1, description: __("Jaise 03001234567. Yehi Customer ID banega.") },
			],
			primary_action_label: __("Banayein"),
			primary_action: (v) => {
				const ph = this.phone_clean(v.phone);
				if (!ph) { frappe.msgprint(this.phone_hint(v.phone) || __("Number likhein, jaise 03001234567")); return; }
				this.phone_confirm(v.customer_name, [ph], () => frappe.call({ method: VS_API + "create_customer", args: v, freeze: true }).then((r) => {
					const m = r.message || {};
					if (m.exists) {
						const c = m.customer;
						frappe.msgprint({
							title: __("Customer pehle se mojood hai"),
							indicator: "red",
							message: `${__("Is number ka customer pehle se hai")}: <b>${this.esc(c.customer_name)}</b> (${this.esc(c.name)})
								<br><br><button class="btn btn-primary btn-sm vs-use-existing">${__("Isi ko chunein")}</button>`,
						});
						setTimeout(() => $(".vs-use-existing").on("click", () => {
							frappe.hide_msgprint();
							d.hide();
							pick(c);
						}), 200);
						return;
					}
					d.hide();
					frappe.show_alert({ message: __("Customer ban gaya: {0}", [m.customer.name]), indicator: "green" }, 5);
					pick(m.customer);
				}));
			},
		});
		d.show();
		d.fields_dict.phone.$input.attr("inputmode", "tel");
		const $hint = $('<div style="margin-top:4px"></div>').insertAfter(d.fields_dict.phone.$input);
		d.fields_dict.phone.$input.on("input", (e) => $hint.html(this.phone_hint(e.target.value)));
	}

	choose_customer(c) {
		this.target = c;
		this.lines = [];
		this.view = "scan";
		this.render();
	}

	// ------------------------------------------------------------ complete job (+ waste)
	inch_text(v) {
		// a saved size as the text a form shows: 14.5 -> "14.5"
		return String(flt(v, 4));
	}

	parse_inch(v) {
		if (typeof v === "number") return v;
		const t = String(v == null ? "" : v).trim();
		// a point is a plain decimal (1.5 = one and a half inch); sutar only with a dash: 40-3 = 40 3/8
		const m = t.match(/^(\d+)-([0-7])$/);
		if (m) return flt(m[1]) + flt(m[2]) / 8;
		return flt(t);
	}

	view_complete() {
		const t = this.target;
		const l = t.line;
		const bundles = l.bundles || [];
		const used = bundles.reduce((a, b) => a + flt(b.sqft), 0);
		this.waste = this.waste || {};
		const rows = (key) => (this.waste[key] || []).map((w, k) => `<div class="vs-wrow" data-b="${key}" data-k="${k}">
				<input class="form-control vs-wl" inputmode="decimal" placeholder="L" value="${this.esc(w.L || "")}">
				<span>x</span><input class="form-control vs-ww" inputmode="decimal" placeholder="W" value="${this.esc(w.W || "")}">
				<span>x</span><input class="form-control vs-wp" inputmode="numeric" placeholder="${__("Pcs")}" value="${this.esc(w.pieces || "")}">
				<span class="vs-wsq">${this.num(this.waste_sqft(w))}</span>
				<button class="btn btn-xs btn-danger vs-wdel">&times;</button></div>`).join("");
		this.$root.html(`
			<div class="vs-bar"><button class="btn btn-default btn-sm vs-back">&larr; ${__("Wapis")}</button><b>${__("Kaam Mukammal")}</b></div>
			${this.target_html()}
			<div class="vs-sub">${l.all ? __("Har kaam ka Work Order khud banega aur veneer, waste samet, SQFT ke hisaab se bant jayega.") : __("Work Order") + ": " + this.esc(l.complete_wo)}</div>
			<div class="vs-muted">${__("Har bundle ke neeche bacha hua waste likhein (size inch mein: 40.5 = saadhe 40, 40-3 = 40 inch 3 sutar). Waste na ho to khali chhor dein.")}</div>
			${bundles.map((b) => `<div class="vs-card">
				<div><b>${b.bundle_id ? "#" + this.esc(b.bundle_no || "-") : __("Waste se")}</b> ${this.esc(b.bundle_id || b.size || "")} &middot; ${this.esc(b.item_code)}</div>
				<div class="vs-muted">${__("Laga")}: ${b.bundle_id ? this.num(b.pieces) + " pcs &middot; " : ""}${this.num(b.sqft)} sqft</div>
				<div class="vs-wlist">${rows(b.bundle_id || "waste")}</div>
				<button class="btn btn-default btn-xs vs-wadd" data-b="${this.esc(b.bundle_id || "waste")}" data-i="${this.esc(b.item_code)}">+ ${__("Waste")}</button>
			</div>`).join("") || `<div class="vs-warn">${__("Is Work Order mein koi bundle nahi.")}</div>`}
			<div class="vs-total">${__("Bundles")}: ${this.num(used)} sqft &middot; ${__("Waste")}: <span class="vs-wtot">${this.num(this.total_waste())}</span> sqft</div>
			<button class="btn vs-big vs-green vs-finish">${__("Confirm: Kaam Mukammal")}<small>${__("Work Order Submit, Start aur Finish ho jayega")}</small></button>`);
		this.$root.find(".vs-back").on("click", () => { this.view = "pick"; this.mode = "project"; this.render(); });
		this.$root.find(".vs-wadd").on("click", (e) => {
			const key = $(e.currentTarget).attr("data-b");
			(this.waste[key] = this.waste[key] || []).push({ item_code: $(e.currentTarget).attr("data-i"), bundle_id: key });
			this.render();
		});
		this.$root.find(".vs-wdel").on("click", (e) => {
			const $r = $(e.currentTarget).closest(".vs-wrow");
			this.waste[$r.attr("data-b")].splice(cint($r.attr("data-k")), 1);
			this.render();
		});
		this.$root.find(".vs-wrow input").on("input", (e) => {
			const $r = $(e.currentTarget).closest(".vs-wrow");
			const w = this.waste[$r.attr("data-b")][cint($r.attr("data-k"))];
			w.L = $r.find(".vs-wl").val(); w.W = $r.find(".vs-ww").val(); w.pieces = $r.find(".vs-wp").val();
			$r.find(".vs-wsq").text(this.num(this.waste_sqft(w)));
			this.$root.find(".vs-wtot").text(this.num(this.total_waste()));
		});
		this.$root.find(".vs-finish").on("click", () => {
			const waste = [].concat(...Object.values(this.waste)).filter((w) => this.waste_sqft(w) > 0);
			const msg = (l.all ? `<b>${__("Poore project ke {0} kaam", [t.all.length])}</b> ${__("mukammal honge")}: ${__("veneer")} ${this.num(used)} sqft ${__("SQFT ke hisaab se bantega")}.`
				: `${__("Work Order")} <b>${this.esc(l.complete_wo)}</b> ${__("mukammal ho jayega")}.`) + `<br>
				${__("Waste wapis stock mein")}: <b>${this.num(this.total_waste())} sqft</b>`;
			frappe.confirm(msg, () => {
				if (l.all) {
					const clean = waste.map((w) => Object.assign({}, w, { bundle_id: w.bundle_id === "waste" ? null : w.bundle_id }));
					frappe.call({ method: VS_API + "complete_project_job", args: { project: t.project, waste: JSON.stringify(clean) },
						freeze: true, freeze_message: __("Kaam mukammal ho raha hai...") }).then((r) => {
						if (!r.message) return;
						const wos = r.message.work_orders || [];
						this.result = Object.assign({ doctype: "Work Order", name: wos[0], others: wos.slice(1), others_doctype: "work-order", kind: "complete" }, r.message);
						this.view = "done";
						this.render();
					});
					return;
				}
				frappe.call({ method: VS_API + "complete_job", args: { work_order: l.complete_wo, waste: JSON.stringify(waste) },
					freeze: true, freeze_message: __("Kaam mukammal ho raha hai...") }).then((r) => {
					if (!r.message) return;
					this.result = Object.assign({ doctype: "Work Order", name: r.message.work_order, kind: "complete" }, r.message);
					this.view = "done";
					this.render();
				});
			});
		});
	}

	waste_sqft(w) {
		return flt((this.parse_inch(w.L) * this.parse_inch(w.W) * flt(w.pieces)) / 144, 3);
	}

	total_waste() {
		return [].concat(...Object.values(this.waste || {})).reduce((a, w) => a + this.waste_sqft(w), 0);
	}

	// ------------------------------------------------------------ deliver
	view_deliver() {
		const t = this.target;
		const lines = (t.lines || []).filter((l) => flt(l.pending) > 0 && !l.left_ok);
		const blocked = (l) => l.veneer === "bundle" && !flt(l.attached_sqft);
		this.$root.html(`
			<div class="vs-bar"><button class="btn btn-default btn-sm vs-back">&larr; ${__("Wapis")}</button><b>${__("Deliver")}</b></div>
			<div class="vs-target vs-blue-bg"><div><b>${this.esc(t.customer_name)}</b> <span>${this.esc(t.customer)}</span></div>
				<div>${this.esc(t.project)} &middot; ${this.esc(t.project_name)}</div></div>
			${t.money && t.money.due > 0.99 ? `<div class="vs-warn">${__("Is project par abhi {0} baqi hain.", [format_currency(t.money.due)])}</div>` : ""}
			${t.delivery_gate === "approved" ? `<div class="vs-muted">✓ ${__("Owner ne is delivery ki ijazat di hai.")}</div>` : ""}
			<div class="vs-sub">${__("Kaun si cheezein deliver karni hain?")}</div>
			${lines.map((l, i) => `<label class="vs-card vs-dl">
				<input type="checkbox" class="vs-dchk" data-i="${i}" ${blocked(l) ? "disabled" : "checked"}>
				<span><b>${l.text.map((x) => this.esc(x)).join("<br>") || this.esc(l.item_code)}</b><br>
				<small class="vs-muted">${this.esc(l.item_code)} &middot; ${this.num(l.pending)} ${this.esc(l.uom)} &middot; ${this.esc(l.so)}</small>
				${l.veneer === "bundle" ? (blocked(l) ? `<br><span class="vs-warn-txt">${__("Pehle 'Veneer do (scan)' se bundles chunein")}</span>`
					: `<br><small>${__("Scan hua veneer")}: ${this.num(l.attached_sqft)} sqft</small>`) : ""}
				${l.veneer === "waste" ? `<br><small>${__("Waste se (Veneer Department)")}</small>` : ""}
				${(l.work_orders || []).some((w) => w.status !== "Completed") && l.can_scan !== undefined && l.complete_wo
					? `<br><span class="vs-warn-txt">${__("Is ka kaam abhi mukammal nahi hua")}</span>` : ""}</span></label>`).join("")
				|| `<div class="vs-muted">${__("Deliver karne ke liye kuch nahi bacha.")}</div>`}
			${lines.length ? `<button class="btn vs-big vs-blue vs-dgo">${__("Confirm: Deliver")}<small>${__("Delivery Note ban kar submit hogi")}</small></button>` : ""}`);
		this.$root.find(".vs-back").on("click", () => { this.view = this.proj && this.proj.project === t.project ? "proj" : "pick"; this.mode = "project"; this.render(); });
		this.$root.find(".vs-dgo").on("click", () => {
			const chosen = [];
			this.$root.find(".vs-dchk:checked").each((_, el) => chosen.push(lines[cint($(el).attr("data-i"))]));
			if (!chosen.length) { frappe.msgprint(__("Kam az kam ek cheez chunein.")); return; }
			frappe.confirm(__("{0} cheezein deliver hongi. Pakka?", [chosen.length]), async () => {
				const r = await frappe.call({ method: VS_API + "deliver_project", args: { project: t.project, so_items: JSON.stringify(chosen.map((l) => l.so_item)) },
					freeze: true, freeze_message: __("Delivery Note ban rahi hai...") });
				if (!r || !r.message) return;
				this.result = Object.assign({ kind: "deliver" }, r.message);
				this.view = "done";
				this.render();
			});
		});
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
			.vs-btns { display: flex; gap: 8px; flex-wrap: wrap; }
			.vs-hline { font-size: 13px; margin-top: 3px; }
			.vs-pend { border-color: #f0ad4e; }
			.vs-steps { display: flex; flex-wrap: wrap; gap: 4px; margin: 6px 0; }
			.vs-step { font-size: 12px; padding: 2px 8px; border-radius: 12px; background: #f0f2f5; color: #6c7680; border: 1px solid transparent; }
			.vs-st-done { background: #e4f5e9; color: #1f7a3d; }
			.vs-st-part { background: #fff4d6; color: #8a6100; }
			.vs-st-warn { background: #fde8e8; color: #b42318; }
			.vs-next { border-color: #2f80ed; font-weight: 700; color: #1d4ed8; }
			.vs-money { font-size: 13px; margin: 4px 0; }
			.vs-chips { display: flex; flex-wrap: wrap; gap: 6px; margin: 8px 0; }
			.vs-card-done { opacity: .85; }
			.vs-pool { background: #f4f8ff; border-radius: 8px; }
			.vs-ocrbox { background: var(--subtle-fg, #f4f5f6); border: 1px dashed #8d99a6; border-radius: 8px; padding: 8px 10px; margin-top: 6px; font-size: 13px; }
			.vs-card-ret { border-left: 5px solid #e03636; }
			.vs-retpill { font-weight: 700; }
			.vs-retline { color: #c0392b; font-size: 13px; font-weight: 600; margin: 3px 0; }
			.vs-prow { border-top: 1px dashed var(--border-color); margin-top: 6px; padding-top: 6px; }
			.vs-newcust { width: 100%; margin-bottom: 8px; font-weight: 600; }
			.vs-wrow { display: flex; align-items: center; gap: 4px; margin: 6px 0; }
			.vs-wrow input { width: 64px; height: 34px; padding: 4px 6px; font-size: 15px; }
			.vs-wsq { min-width: 54px; text-align: right; font-weight: 600; }
			.vs-dl { display: flex; gap: 10px; align-items: flex-start; cursor: pointer; }
			.vs-dl input { margin-top: 4px; transform: scale(1.3); }
			.vs-bill { color: #8a4b00; }
			.vs-en { font-weight: 400; font-size: 0.8em; }
			.vs-pc { --vs-tone: #64748b; --vs-tint: rgba(100,116,139,.10); border: 1px solid var(--border-color); border-left: 7px solid var(--vs-tone);
				border-radius: 12px; margin: 0 0 22px; background: var(--card-bg); box-shadow: 0 2px 8px rgba(0,0,0,.10); overflow: hidden; }
			.vs-pc-head { background: var(--vs-tint); padding: 10px 12px 9px; border-bottom: 2px solid var(--vs-tone); }
			.vs-pc-top { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; }
			.vs-pc-name { font-size: 19px; font-weight: 800; line-height: 1.25; color: var(--heading-color, var(--text-color)); word-break: break-word; }
			.vs-pc-badge { flex-shrink: 0; background: var(--vs-tone); color: #fff; font-size: 12px; font-weight: 700; padding: 3px 10px;
				border-radius: 999px; white-space: nowrap; margin-top: 2px; }
			.vs-pc-sub { font-size: 13px; color: var(--text-muted); margin-top: 4px; }
			.vs-pc-no { font-weight: 700; color: var(--text-color); background: var(--card-bg); border: 1px solid var(--border-color);
				border-radius: 6px; padding: 0 6px; font-size: 12px; }
			.vs-pc-body { padding: 8px 12px 10px; }
			.vs-pc-lbl { font-size: 12px; font-weight: 700; color: var(--text-muted); text-transform: uppercase; letter-spacing: .04em; margin: 10px 0 2px; }
			.vs-pc .vs-line { border-top: none; background: var(--subtle-fg); border-left: 3px solid var(--vs-tone); border-radius: 8px; padding: 8px 10px; margin-top: 8px; }
			.vs-pc .vs-line-used { background: var(--card-bg); }
			.vs-pc .vs-pool { background: var(--vs-tint); }
			.vs-pc-foot { padding: 10px 12px; border-top: 1px solid var(--border-color); background: var(--subtle-fg); }
			.vs-pc-end { font-size: 11px; color: var(--text-muted); text-align: center; padding: 3px 8px; background: var(--vs-tint); border-top: 1px solid var(--border-color); }
			.vs-pc-tap { cursor: pointer; } .vs-pc-tap:active { filter: brightness(.97); }
			.vs-pc-open { text-align: right; font-size: 13px; font-weight: 700; color: var(--vs-tone); margin-top: 2px; }
			.vs-tone-new { --vs-tone: #2f6fdb; --vs-tint: rgba(47,111,219,.10); }
			.vs-tone-work { --vs-tone: #d97706; --vs-tint: rgba(217,119,6,.11); }
			.vs-tone-warn { --vs-tone: #dc2626; --vs-tint: rgba(220,38,38,.10); }
			.vs-tone-deliv { --vs-tone: #7c3aed; --vs-tint: rgba(124,58,237,.10); }
			.vs-tone-bill { --vs-tone: #0891b2; --vs-tint: rgba(8,145,178,.10); }
			.vs-tone-due { --vs-tone: #be123c; --vs-tint: rgba(190,18,60,.09); }
			.vs-tone-close { --vs-tone: #0f766e; --vs-tint: rgba(15,118,110,.10); }
			.vs-tone-done { --vs-tone: #16a34a; --vs-tint: rgba(22,163,74,.10); }
			.vs-tone-done .vs-pc-body { opacity: .85; }
			.vs-newproj { width: 100%; margin-bottom: 8px; font-weight: 700; }
			.vs-pbill { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 4px; padding: 6px 0; border-top: 1px dashed var(--border-color); }
			.vs-npl { border-left: 4px solid #1f5fbf; }
			.vs-nphead { display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; }
			.vs-npchk { display: flex; align-items: center; gap: 6px; margin: 8px 0 4px; font-weight: 600; }
			.vs-npz { border-top: 1px dashed var(--border-color); padding-top: 4px; margin-top: 4px; }
			.vs-npzl { min-width: 54px; font-size: 13px; color: var(--text-muted); }
			.vs-npnote { font-size: 14px; }
		</style>`).appendTo("head");
	}
}
