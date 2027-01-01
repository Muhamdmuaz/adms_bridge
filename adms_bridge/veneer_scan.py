"""Veneer Scan (v0.40): scan a veneer bundle's sticker and send pieces to a project's Work Order or to a sale.

The "Veneer Scan" desk page (/app/veneer-scan) calls the methods below.

- A bundle is a Batch (its name is the bundle ID printed on the sticker, also as a QR code).
- Pieces already put on a draft (or not yet started) Work Order, or on a draft Sales Invoice that updates
  stock, count as reserved: they are not offered again.
- Project: the pieces go into that Sales Order line's draft Work Order ("Veneer Bundles Used" table and the
  Required Items), which is created from the Sales Order when it does not exist yet. A submitted Work Order
  is never changed from here.
- Sale: a draft Sales Invoice is made for the customer with one row per bundle; the rate is left for the owner.
- Veneer given with a project (a Sales Order line whose item is a bundle veneer): the scanned pieces go on a
  draft Delivery Note for that line (reserved like the rest) and leave stock when the line is delivered.
  A line of Waste-Veneer is delivered from the Veneer Department's waste stock.
- New project: Project + Sales Order (submitted) + bill in one go. The owner's and a manager's bill is submitted
  at once; anyone else's stays a draft for the owner.
"""
import base64
import html
import io
import json
import re

import frappe
from frappe import _
from frappe.utils import cint, flt, nowdate, strip_html

ALLOWED_ROLES = ("System Manager", "Stock User", "Stock Manager", "Manufacturing User", "Manufacturing Manager")
VENEER_CC = "Veneer Department - UTPL"
# staff trusted with project money: they see what each project is owed and submit project bills (e.g. Yaqoob)
MANAGER_ROLE = "Veneer Scan Manager"
FG_WAREHOUSE = "Finished Goods - UTPL"
VENEER_WAREHOUSE = "Veneer Department - UTPL"


# ---------------------------------------------------------------- helpers

def _check_role():
	if not set(frappe.get_roles()).intersection(ALLOWED_ROLES):
		frappe.throw(_("Not permitted"), frappe.PermissionError)


def _bundle_id(code):
	"""The bundle ID from whatever was scanned or typed (plain ID, or text/URL containing it)."""
	code = (code or "").strip()
	if frappe.db.exists("Batch", code):
		return code
	m = re.search(r"\d{6,}", code)
	return m.group(0) if m else code


def _wip_warehouses():
	out = set()
	meta = frappe.get_meta("Manufacturing Settings")
	for field in ("default_wip_warehouse", "wip_warehouse"):
		if meta.has_field(field):
			w = frappe.db.get_single_value("Manufacturing Settings", field)
			if w:
				out.add(w)
	for name in frappe.get_all("Warehouse", filters={"name": ["like", "%Work In Progress%"]}, pluck="name"):
		out.add(name)
	return out


def _stock_by_warehouse(batch):
	rows = frappe.db.sql(
		"""select sbe.warehouse, sum(sbe.qty)
		from `tabSerial and Batch Entry` sbe
		join `tabSerial and Batch Bundle` sbb on sbb.name = sbe.parent and sbb.docstatus = 1 and sbb.is_cancelled = 0
		where sbe.batch_no = %s
		group by sbe.warehouse having sum(sbe.qty) > 0.0005""",
		(batch,),
	)
	wip = _wip_warehouses()
	return {r[0]: flt(r[1], 3) for r in rows if r[0] not in wip}


def reserved_for(batch, exclude=None):
	"""SQFT of this bundle already put on documents that have not taken it out of stock yet."""
	out = []
	for r in frappe.db.sql(
		"""select w.name, sum(b.sqft) from `tabWork Order Bundle` b
		join `tabWork Order` w on w.name = b.parent
		where b.parenttype = 'Work Order' and b.bundle_id = %s
			and (w.docstatus = 0 or (w.docstatus = 1 and w.status = 'Not Started'))
		group by w.name""",
		(batch,),
	):
		if r[0] != exclude:
			out.append({"doctype": "Work Order", "name": r[0], "sqft": flt(r[1], 3)})
	for r in frappe.db.sql(
		"""select s.name, sum(i.stock_qty) from `tabSales Invoice Item` i
		join `tabSales Invoice` s on s.name = i.parent
		where i.batch_no = %s and s.docstatus = 0 and s.update_stock = 1 and s.is_return = 0
		group by s.name""",
		(batch,),
	):
		if r[0] != exclude:
			out.append({"doctype": "Sales Invoice", "name": r[0], "sqft": flt(r[1], 3)})
	# veneer put on a project line to be given to the customer: a draft Delivery Note holds it
	for r in frappe.db.sql(
		"""select d.name, sum(i.stock_qty) from `tabDelivery Note Item` i
		join `tabDelivery Note` d on d.name = i.parent
		where i.batch_no = %s and d.docstatus = 0 and d.is_return = 0
		group by d.name""",
		(batch,),
	):
		if r[0] != exclude:
			out.append({"doctype": "Delivery Note", "name": r[0], "sqft": flt(r[1], 3)})
	return out


def _bundle_info(code, exclude=None):
	bid = _bundle_id(code)
	b = frappe.db.get_value(
		"Batch",
		bid,
		["name", "item", "disabled", "custom_bundle_no", "custom_length_in", "custom_width_in",
			"custom_pieces", "custom_piece_sqft", "manufacturing_date", "custom_bill_length_in", "custom_bill_width_in"],
		as_dict=True,
	)
	if not b:
		frappe.throw(_("Bundle {0} ERP mein nahi mila.").format(frappe.bold(code)))
	# woods ticked "Scan mein customer size likhein" (Shesham): the size on the bill is written at sale time
	ifields = ["item_name", "stock_uom", "has_batch_no"] + (
		["custom_scan_customer_size"] if frappe.get_meta("Item").has_field("custom_scan_customer_size") else [])
	item = frappe.db.get_value("Item", b.item, ifields, as_dict=True) or {}
	stock = _stock_by_warehouse(b.name)
	stock_sqft = flt(sum(stock.values()), 3)
	reserved = reserved_for(b.name, exclude)
	reserved_sqft = flt(sum(r["sqft"] for r in reserved), 3)
	avail = max(flt(stock_sqft - reserved_sqft, 3), 0)
	psq = flt(b.custom_piece_sqft)
	# main warehouse: Veneer Department first, then the one holding most
	warehouse = None
	if stock:
		warehouse = sorted(stock.items(), key=lambda kv: (kv[0] != "Veneer Department - UTPL", -kv[1]))[0][0]
	# customer size: what the bill shows for this bundle; blank = the real size
	BL = flt(b.custom_bill_length_in, 3) or flt(b.custom_length_in, 3)
	BW = flt(b.custom_bill_width_in, 3) or flt(b.custom_width_in, 3)
	has_bill = bool(flt(b.custom_bill_length_in) or flt(b.custom_bill_width_in)) and (
		BL != flt(b.custom_length_in, 3) or BW != flt(b.custom_width_in, 3))
	return frappe._dict(
		bundle_id=b.name,
		item_code=b.item,
		item_name=item.get("item_name") or b.item,
		stock_uom=item.get("stock_uom") or "SQFT",
		bundle_no=b.custom_bundle_no or "",
		L=flt(b.custom_length_in, 3),
		W=flt(b.custom_width_in, 3),
		psq=psq,
		BL=BL if has_bill else 0,
		BW=BW if has_bill else 0,
		bpsq=flt(BL * BW / 144, 4) if has_bill else 0,
		ask_size=cint(item.get("custom_scan_customer_size")),
		total_pieces=flt(b.custom_pieces),
		stock_sqft=stock_sqft,
		reserved=reserved,
		reserved_sqft=reserved_sqft,
		avail_sqft=avail,
		avail_pieces=flt(avail / psq, 1) if psq else 0,
		warehouse=warehouse,
		stock=stock,
		disabled=cint(b.disabled),
		date=str(b.manufacturing_date or ""),
	)


def _sqft_for(info, pieces):
	pieces = flt(pieces)
	if pieces <= 0:
		return 0
	if pieces >= flt(info.avail_pieces) - 0.05:
		return flt(info.avail_sqft, 3)
	return flt(pieces * flt(info.psq), 3)


def _lines_text(desc):
	"""Description HTML -> list of text lines."""
	desc = re.sub(r"(?i)<\s*(br|/p|/div|/li)\s*/?>", "\n", desc or "")
	# &amp; etc. would show up as text on the page (it escapes again), so turn entities back into characters
	return [t.strip() for t in html.unescape(strip_html(desc)).splitlines() if t.strip()]


# ---------------------------------------------------------------- API used by the page

@frappe.whitelist()
def get_bundle(code):
	_check_role()
	info = _bundle_info(code)
	if info.disabled:
		frappe.throw(_("Bundle {0} disabled hai.").format(info.bundle_id))
	return info


@frappe.whitelist()
def find_bundles(code):
	"""What was scanned or typed: a bundle ID (QR / batch number) gives that one bundle; a bundle number written
	on the bundle (e.g. 7, #7, T-1) gives every bundle carrying that number that still has stock."""
	_check_role()
	code = (code or "").strip()
	bid = _bundle_id(code)
	if frappe.db.exists("Batch", bid) and (len(bid) >= 6 or bid == code):
		info = _bundle_info(bid)
		if info.disabled:
			frappe.throw(_("Bundle {0} disabled hai.").format(info.bundle_id))
		return {"rows": [info], "empty": 0}
	no = code.lstrip("#").strip()
	if not no:
		return {"rows": [], "empty": 0}
	names = frappe.db.sql(
		"""select name from `tabBatch` where disabled = 0 and ifnull(custom_bundle_no, '') != '' and item not like 'ZZ%%'
			and (lower(custom_bundle_no) = lower(%s) or lower(custom_bundle_no) like lower(%s))
		order by item, custom_bundle_no""", (no, "%-" + no), pluck=True)
	rows, gone = [], []
	for n in names:
		info = _bundle_info(n)
		if info.stock_sqft > 0.001:
			rows.append(info)
		else:
			gone.append(info)
	rows.sort(key=lambda x: (x.item_name, x.bundle_no, x.bundle_id))
	# finished bundles of the same number are shown too (newest first), with the bill / work they went to, so a
	# bundle wrongly booked elsewhere is noticed instead of another bundle of that number being picked
	gone.sort(key=lambda x: str(x.date or ""), reverse=True)
	gone = [frappe._dict(bundle_id=g.bundle_id, bundle_no=g.bundle_no, item_name=g.item_name, L=g.L, W=g.W, date=g.date,
		total_pieces=g.total_pieces, gone_to=_bundle_gone_to(g.bundle_id)) for g in gone[:6]]
	return {"rows": rows, "empty": len(gone), "gone": gone}


def _bundle_gone_to(bundle_id):
	"""The last document that took stock out of a bundle, e.g. 'ACC-SINV-2026-00378 (Zain Abbas)'."""
	last = frappe.db.sql("""select b.voucher_type, b.voucher_no from `tabSerial and Batch Entry` e
		join `tabSerial and Batch Bundle` b on b.name = e.parent
		where e.batch_no = %s and e.qty < 0 and b.docstatus = 1 and ifnull(b.is_cancelled, 0) = 0
			and b.voucher_type in ('Sales Invoice', 'Delivery Note', 'Stock Entry')
		order by b.creation desc limit 1""", (bundle_id,), as_dict=True)
	if not last:
		return ""
	v = last[0]
	who = ""
	if v.voucher_type in ("Sales Invoice", "Delivery Note"):
		who = frappe.db.get_value(v.voucher_type, v.voucher_no, "customer_name") or ""
	elif v.voucher_type == "Stock Entry":
		who = frappe.db.get_value("Stock Entry", v.voucher_no, "project") or ""
	return "{0}{1}".format(v.voucher_no, " ({0})".format(who) if who else "")


# ---------------------------------------------------------------- projects: steps, history, money (owner only)

DELIVERY_TAG = "[Veneer Scan] Delivery ijazat"
STEPS = (("maal", "Maal"), ("kaam", "Kaam"), ("delivery", "Delivery"), ("bill", "Bill"), ("paise", "Paise"), ("complete", "Complete"))


def _project_sos(project):
	return frappe.get_all(
		"Sales Order",
		filters={"project": project, "docstatus": 1, "status": ["not in", ["Closed", "Cancelled"]]},
		fields=["name", "customer", "customer_name", "transaction_date", "per_delivered", "per_billed", "status",
			"grand_total", "rounded_total"],
		order_by="transaction_date asc",
	)


def _project_money(project, sos=None):
	"""What the project is worth and what has come in. Money comes three ways: against the bill, as an advance
	against the Sales Order, or as an advance tagged with the project only. Discount entries on the bill count
	as settled."""
	sos = _project_sos(project) if sos is None else sos
	so_names = [s.name for s in sos]
	sis = frappe.get_all("Sales Invoice", filters={"project": project, "docstatus": 1},
		fields=["name", "is_return", "grand_total", "rounded_total"])
	si_names = [s.name for s in sis]
	order_total = sum(flt(s.rounded_total or s.grand_total) for s in sos)
	billed = sum(flt(s.rounded_total or s.grand_total) for s in sis if not s.is_return)
	fully_billed = bool(sos) and all(flt(s.per_billed) >= 99.99 for s in sos)
	value = billed if fully_billed else max(order_total, billed)
	received = 0
	refs = so_names + si_names
	if refs:
		received += flt(frappe.db.sql(
			"""select sum(r.allocated_amount) from `tabPayment Entry Reference` r join `tabPayment Entry` p on p.name = r.parent
			where p.docstatus = 1 and r.reference_doctype in ('Sales Order', 'Sales Invoice') and r.reference_name in %(refs)s""",
			{"refs": refs})[0][0])
	received += flt(frappe.db.sql(
		"""select sum(unallocated_amount) from `tabPayment Entry`
		where docstatus = 1 and payment_type = 'Receive' and project = %s""", (project,))[0][0])
	if si_names:
		received += flt(frappe.db.sql(
			"""select sum(a.credit_in_account_currency - a.debit_in_account_currency) from `tabJournal Entry Account` a
			join `tabJournal Entry` j on j.name = a.parent
			where j.docstatus = 1 and a.party_type = 'Customer' and a.reference_type = 'Sales Invoice'
				and a.reference_name in %(s)s""", {"s": si_names})[0][0])
	due = flt(value - received, 2)
	return {"total": flt(value, 2), "received": flt(received, 2), "due": due if abs(due) > 0.99 else 0,
		"fully_billed": fully_billed}


def _project_due(project):
	return max(_project_money(project)["due"], 0)


def _delivery_gate(project, due):
	"""For staff: may they deliver now? ok (nothing due) / need (ask the owner) / requested / approved."""
	if due <= 0.99:
		return "ok"
	t = frappe.get_all("ToDo", filters={"reference_type": "Project", "reference_name": project,
		"description": ["like", DELIVERY_TAG + "%"], "status": ["in", ["Open", "Closed"]]},
		fields=["name", "status", "description"], order_by="creation desc", limit_page_length=1)
	if t:
		if t[0].status == "Open":
			return "requested"
		if "[APPROVED" in (t[0].description or "") and "[USED" not in (t[0].description or ""):
			return "approved"
	return "need"


def _is_manager():
	"""The owner, or staff given the Veneer Scan Manager role: they see project money and submit project bills."""
	roles = frappe.get_roles()
	return "System Manager" in roles or MANAGER_ROLE in roles


def _veneer_kind(item_code):
	"""A Sales Order line that gives veneer itself to the customer: 'bundle' (a veneer kept per bundle, picked by
	scanning) or 'waste' (Waste-Veneer, from the Veneer Department). Anything else: None."""
	if item_code == WASTE_ITEM:
		return "waste"
	if frappe.get_cached_value("Item", item_code, "has_batch_no") and not frappe.get_cached_value("Item", item_code, "default_bom"):
		return "bundle"
	return None


def _left_tolerance(item_code, qty):
	"""Veneer given by whole pieces never comes out to the exact SQFT of its line: a small remainder counts as delivered."""
	return max(0.25, 0.02 * flt(qty)) if _veneer_kind(item_code) else 0.001


def _so_open_lines(so_name):
	"""Stock lines of a Sales Order still to be delivered (veneer lines allow a small remainder)."""
	out = []
	for it in frappe.get_all("Sales Order Item", filters={"parent": so_name, "parenttype": "Sales Order"},
			fields=["name", "item_code", "qty", "delivered_qty"]):
		if not frappe.get_cached_value("Item", it.item_code, "is_stock_item"):
			continue
		if flt(it.qty) - flt(it.delivered_qty) > _left_tolerance(it.item_code, it.qty):
			out.append(it)
	return out


def _so_delivered(so):
	return flt(so.per_delivered) >= 99.99 or not _so_open_lines(so.name)


def _veneer_draft_dn(so_item):
	"""The draft Delivery Note holding the veneer scanned for this Sales Order line, if any."""
	r = frappe.db.sql("""select i.parent from `tabDelivery Note Item` i join `tabDelivery Note` d on d.name = i.parent
		where i.so_detail = %s and d.docstatus = 0 and d.is_return = 0 order by d.creation limit 1""", (so_item,))
	return r[0][0] if r else None


def _veneer_attached(so_item):
	"""Bundles scanned for a veneer line, still waiting for delivery (rows of its draft Delivery Note)."""
	rows = frappe.db.sql("""select i.batch_no as bundle_id, i.item_code, sum(i.stock_qty) as sqft,
			sum(ifnull(i.custom_pieces, 0)) as pieces
		from `tabDelivery Note Item` i join `tabDelivery Note` d on d.name = i.parent
		where i.so_detail = %s and d.docstatus = 0 and d.is_return = 0 and ifnull(i.batch_no, '') != ''
		group by i.batch_no, i.item_code order by min(i.idx)""", (so_item,), as_dict=True)
	for r in rows:
		r.bundle_no = frappe.db.get_value("Batch", r.bundle_id, "custom_bundle_no") or ""
		r.sqft, r.pieces = flt(r.sqft, 3), flt(r.pieces, 1)
	return rows


def _received(project):
	"""What the customer left for a project that has no order yet: {rows: [{what, L, W, pcs}], note, by}. None if nothing."""
	if not frappe.get_meta("Project").has_field("custom_received"):
		return None
	txt = frappe.db.get_value("Project", project, "custom_received")
	return frappe._dict(json.loads(txt)) if txt else None


def _intake_card(p, owner):
	"""A project made only from the material the customer left: design, wood and rate are still to be written."""
	rec = _received(p.name)
	if not rec or frappe.db.exists("Sales Order", {"project": p.name, "docstatus": ["<", 2]}):
		return None
	manager = owner or _is_manager()
	d = frappe.db.get_value("Project", p.name, ["expected_start_date", "creation"], as_dict=True)
	return {"project": p.name, "project_name": p.project_name, "status": p.status, "customer": p.customer,
		"customer_name": frappe.get_cached_value("Customer", p.customer, "customer_name") if p.customer else "",
		"customer_ur": _cust_ur(p.customer), "date": str(d.expected_start_date or d.creation.date()),
		"received": rec, "steps": [], "next": None, "warnings": [], "sales_orders": [], "lines": [], "unbilled": [],
		"can_deliver": False, "can_close": False, "can_edit": False, "can_undo": False, "manager": manager,
		"can_fill": p.status == "Open", "can_drop": p.status == "Open" and manager}


def _project_card(p, owner, detail=True):
	sos = _project_sos(p.name)
	if not sos:
		return _intake_card(p, owner)
	manager = owner or _is_manager()
	lines, warnings = [], []
	for s in sos:
		for it in frappe.get_all(
			"Sales Order Item",
			filters={"parent": s.name, "parenttype": "Sales Order"},
			fields=["name", "item_code", "description", "qty", "uom", "bom_no", "delivered_qty", "stock_qty", "conversion_factor"],
			order_by="idx asc",
		):
			bom = it.bom_no or frappe.db.get_value("Item", it.item_code, "default_bom")
			wos = frappe.get_all("Work Order", filters={"sales_order_item": it.name, "docstatus": ["<", 2]},
				fields=["name", "docstatus", "status", "produced_qty"], order_by="creation asc")
			bundles = []
			for w in wos:
				bundles += frappe.get_all("Work Order Bundle", filters={"parent": w.name, "parenttype": "Work Order"},
					fields=["name", "item_code", "bundle_id", "bundle_no", "size", "pieces", "sqft"], order_by="idx asc")
			produced = sum(flt(w.produced_qty) for w in wos if w.docstatus == 1)
			delivered = flt(it.delivered_qty)
			text = _lines_text(it.description)
			if bom and delivered > produced + 0.01:
				warnings.append(_("{0}: {1} {2} deliver hua, lekin kaam (Work Order) sirf {3} ka darj hai").format(
					(text[0] if text else it.item_code), frappe.format(delivered), it.uom, frappe.format(produced)))
			pending = max(flt(it.qty) - delivered, 0)
			veneer = None if bom else _veneer_kind(it.item_code)
			attached = _veneer_attached(it.name) if veneer == "bundle" else []
			att_sqft = flt(sum(a.sqft for a in attached), 3)
			cf = flt(it.conversion_factor) or 1
			lines.append({
				"so": s.name, "so_item": it.name, "item_code": it.item_code, "text": text,
				"qty": flt(it.qty, 3), "uom": it.uom, "has_bom": bool(bom),
				"can_scan": bool(bom) and s.status != "Completed" and not any(w.docstatus == 1 for w in wos),
				"complete_wo": next((w.name for w in wos if (w.docstatus == 0 and bundles)
					or (w.docstatus == 1 and w.status in ("Not Started", "In Process"))), None),
				"pending": pending,
				"left_ok": pending <= _left_tolerance(it.item_code, it.qty),
				"produced": flt(produced, 3), "delivered": flt(delivered, 3),
				"work_done": (not bom) or produced >= flt(it.qty) - 0.01,
				"work_orders": [{"name": w.name, "docstatus": w.docstatus, "status": w.status} for w in wos],
				"bundles": bundles,
				# veneer given to the customer: bundles scanned onto the line (draft Delivery Note) / from waste stock
				"veneer": veneer,
				"attached": attached,
				"attached_sqft": att_sqft,
				"need_sqft": flt(pending * cf, 3),
				"can_attach": veneer == "bundle" and p.status != "Completed" and s.status not in ("Completed", "Closed")
					and pending > _left_tolerance(it.item_code, it.qty),
			})
	money = _project_money(p.name, sos)
	scan = [l for l in lines if l["has_bom"]]
	vlines = [l for l in lines if l["veneer"] == "bundle"]
	delivered = all(_so_delivered(s) for s in sos)
	some_delivered = any(flt(s.per_delivered) > 0 for s in sos)
	veneer_ready = all(l["left_ok"] or l["attached_sqft"] >= l["need_sqft"] - _left_tolerance(l["item_code"], l["qty"]) for l in vlines)
	state = {
		"maal": "done" if ((not scan or any(l["bundles"] or l["work_orders"] for l in scan)) and veneer_ready) else "todo",
		"kaam": "done" if all(l["work_done"] for l in scan) else ("warn" if warnings else "todo"),
		"delivery": "done" if delivered else ("part" if some_delivered else "todo"),
		"bill": "done" if money["fully_billed"] else "todo",
		"paise": "done" if money["due"] <= 0.99 else "todo",
		"complete": "done" if p.status == "Completed" else "todo",
	}
	steps = [{"key": k, "label": _(lbl), "state": state[k]} for k, lbl in STEPS if manager or k != "paise"]
	nxt = next((s["key"] for s in steps if s["state"] != "done"), None)
	card = {
		"project": p.name, "project_name": p.project_name, "status": p.status,
		"customer": sos[0].customer, "customer_name": sos[0].customer_name, "customer_ur": _cust_ur(sos[0].customer),
		"date": str(sos[0].transaction_date),
		"sales_orders": [s.name for s in sos], "steps": steps, "next": nxt, "warnings": warnings,
		"can_deliver": p.status != "Completed" and not delivered,
		"can_close": p.status != "Completed" and delivered and not any(l["complete_wo"] for l in lines),
		"unbilled": [s.name for s in sos if flt(s.per_billed) < 99.99],
		"delivery_gate": "ok" if owner else _delivery_gate(p.name, money["due"]),
		"manager": manager,
		"can_edit": p.status == "Open" and len(sos) == 1 and (manager or not frappe.db.exists("Sales Invoice",
			{"project": p.name, "docstatus": 1, "is_return": 0})),
	}
	if manager:
		card["money"] = money
		card["draft_bills"] = frappe.get_all("Sales Invoice", filters={"project": p.name, "docstatus": 0, "is_return": 0},
			fields=["name", "rounded_total", "grand_total"])
		# the project's bills, to send / print from the card
		card["bills"] = [{"name": b.name, "docstatus": b.docstatus, "total": flt(b.rounded_total or b.grand_total),
			"outstanding": flt(b.outstanding_amount)} for b in frappe.get_all("Sales Invoice",
			filters={"project": p.name, "docstatus": ["<", 2], "is_return": 0},
			fields=["name", "docstatus", "rounded_total", "grand_total", "outstanding_amount"], order_by="posting_date asc, creation asc")]
	if owner:
		# the customer's loose money (an advance or extra payment not tied to any project / bill): can be joined here
		card["credit"] = _customer_credit(sos[0].customer)["loose"] if p.status != "Completed" else 0
	card["can_undo"] = owner and (p.status == "Completed" or some_delivered or any(w["docstatus"] == 1 for l in lines for w in l["work_orders"]))
	if detail:
		card["lines"] = lines
	return card


@frappe.whitelist()
def open_projects(txt=None):
	_check_role()
	txt = (txt or "").strip().lower()
	owner = _is_owner()
	out = []
	for p in frappe.get_all("Project", filters={"status": "Open"}, fields=["name", "project_name", "status", "customer", "creation"],
			order_by="creation desc", limit_page_length=300):
		if txt and not _project_matches(p, txt):
			continue
		card = _project_card(p, owner)
		if card:
			out.append(card)
		if len(out) >= 40:
			break
	return out


def _cust_ur(customer):
	"""The customer's Urdu name (kept in Alias), for Urdu users' search and display."""
	return (frappe.get_cached_value("Customer", customer, "alias") or "") if customer else ""


def _project_matches(p, txt):
	hay = " ".join([p.name, p.project_name or "", p.customer or "", _cust_ur(p.customer)] + [
		f"{s.customer} {s.customer_name} {_cust_ur(s.customer)}" for s in frappe.get_all("Sales Order",
			filters={"project": p.name, "docstatus": 1}, fields=["customer", "customer_name"])]).lower()
	return txt in hay


@frappe.whitelist()
def get_project(project):
	_check_role()
	p = frappe.db.get_value("Project", project, ["name", "project_name", "status", "customer"], as_dict=True)
	if not p:
		frappe.throw(_("Project {0} nahi mila.").format(project))
	return _project_card(p, _is_owner())


@frappe.whitelist()
def projects_history(txt=None, show="all", start=0):
	"""All projects that have a Sales Order (or material left by the customer), newest first, 25 at a time. show: all / open / delivery / complete / due."""
	_check_role()
	owner = _is_owner()
	txt = (txt or "").strip().lower()
	if show == "due" and not _is_manager():
		show = "all"
	filters = {}
	if show in ("open", "delivery", "due"):
		filters["status"] = "Open"
	elif show == "complete":
		filters["status"] = "Completed"
	projects = frappe.get_all("Project", filters=filters, fields=["name", "project_name", "status", "customer", "creation"],
		order_by="creation desc", limit_page_length=0)
	out, i, start = [], cint(start), cint(start)
	for i in range(start, len(projects)):
		p = projects[i]
		if txt and not _project_matches(p, txt):
			continue
		card = _project_card(p, owner, detail=False)
		if not card:
			continue
		if show == "delivery" and not card["can_deliver"]:
			continue
		if show == "due" and (not card.get("money") or card["money"]["due"] <= 0.99):
			continue
		out.append(card)
		if len(out) >= 25:
			return {"rows": out, "next": i + 1}
	return {"rows": out, "next": None}


@frappe.whitelist()
def request_delivery(project):
	"""Staff: money is still due on the project, ask the owner to allow one delivery."""
	_check_role()
	due = _project_due(project)
	gate = _delivery_gate(project, due)
	if gate in ("ok", "approved", "requested"):
		return {"gate": gate}
	pname = frappe.db.get_value("Project", project, "project_name") or project
	cust = (_project_sos(project) or [frappe._dict(customer_name="")])[0].customer_name
	owners = [u for u in frappe.get_all("Has Role", filters={"role": "System Manager", "parenttype": "User"}, pluck="parent")
		if u not in ("Administrator", "Guest") and frappe.db.get_value("User", u, "enabled")]
	todo = frappe.get_doc({"doctype": "ToDo", "status": "Open", "priority": "High", "date": nowdate(),
		"allocated_to": owners[0] if owners else "Administrator", "assigned_by": frappe.session.user,
		"reference_type": "Project", "reference_name": project,
		"description": "{0}: {1} ({2}) - {3} deliver karna chahte hain, paise baqi hain".format(
			DELIVERY_TAG, cust, pname, _user_label(frappe.session.user))})
	todo.insert(ignore_permissions=True)
	_notify_owners(_("Delivery ki ijazat: {0} ({1}) - {2} poochh rahe hain").format(cust, project, _user_label(frappe.session.user)),
		"Project", project)
	return {"gate": "requested", "todo": todo.name}


def _delivery_todo(name):
	t = frappe.get_doc("ToDo", name)
	if not (t.description or "").startswith(DELIVERY_TAG) or t.reference_type != "Project":
		frappe.throw(_("Ye delivery ki ijazat wali entry nahi."))
	return t


@frappe.whitelist()
def answer_delivery(todo, allow):
	"""Owner: allow (or refuse) one delivery while money is due."""
	_check_role()
	if not _is_owner():
		frappe.throw(_("Sirf owner ijazat de sakta hai."), frappe.PermissionError)
	t = _delivery_todo(todo)
	allow = cint(allow)
	t.status = "Closed" if allow else "Cancelled"
	t.description = (t.description or "") + (" [APPROVED by {0} {1}]" if allow else " [REFUSED by {0} {1}]").format(
		_user_label(frappe.session.user), frappe.utils.now_datetime().strftime("%d-%m %H:%M"))
	t.save(ignore_permissions=True)
	_notify_user(t.assigned_by, (_("Owner ne delivery ki ijazat de di: {0}") if allow else _("Owner ne delivery ki ijazat nahi di: {0}")).format(
		t.reference_name), "Project", t.reference_name)
	return {"ok": True}


def _fix_dn_warehouses(dn):
	"""Waste-Veneer leaves from the Veneer Department; a plain stock item (a sheet) comes from wherever enough of it
	is lying when the order's warehouse does not have it. Things made by a Work Order stay in Finished Goods."""
	moved = False
	wip = _wip_warehouses()
	for d in dn.items:
		if d.item_code == WASTE_ITEM:
			if d.warehouse != WASTE_WAREHOUSE:
				d.warehouse, moved = WASTE_WAREHOUSE, True
			continue
		if (not frappe.get_cached_value("Item", d.item_code, "is_stock_item") or frappe.get_cached_value("Item", d.item_code, "has_batch_no")
				or frappe.get_cached_value("Item", d.item_code, "default_bom")):
			continue
		need = flt(d.qty) * (flt(d.conversion_factor) or 1)
		if flt(frappe.db.get_value("Bin", {"item_code": d.item_code, "warehouse": d.warehouse}, "actual_qty")) >= need - 0.0005:
			continue
		bins = [b for b in frappe.get_all("Bin", filters={"item_code": d.item_code, "actual_qty": [">=", need - 0.0005]},
			fields=["warehouse", "actual_qty"], order_by="actual_qty desc") if b.warehouse not in wip]
		if bins:
			d.warehouse, moved = bins[0].warehouse, True
	if moved and dn.meta.has_field("set_warehouse"):
		dn.set_warehouse = None


@frappe.whitelist()
def deliver_project(project, so_items):
	"""Delivery Notes (one per Sales Order) for the chosen Sales Order lines of a project. Staff can deliver while
	money is due only with the owner's permission, which is used up by this delivery."""
	_check_role()
	from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

	chosen = set(json.loads(so_items) if isinstance(so_items, str) else (so_items or []))
	if not chosen:
		frappe.throw(_("Kam az kam ek cheez chunein."))
	owner = _is_owner()
	due = _project_due(project)
	gate = "ok" if owner else _delivery_gate(project, due)
	if gate != "ok" and gate != "approved":
		frappe.throw(_("Is project ke paise baqi hain. Deliver karne ke liye owner ki ijazat chahiye."), title=_("Ijazat chahiye"))
	made = []
	sos = [s.name for s in _project_sos(project)]
	# veneer given to the customer: the bundles scanned onto the line wait on a draft Delivery Note - submit it
	vdone = set()
	for r in frappe.get_all("Sales Order Item", filters={"name": ["in", list(chosen)], "parent": ["in", sos or [""]]},
			fields=["name", "item_code", "description"]):
		if _veneer_kind(r.item_code) != "bundle":
			continue
		dn_name = _veneer_draft_dn(r.name)
		if not dn_name:
			frappe.throw(_("{0}: pehle 'Veneer do (scan)' se is line ke bundles chunein.").format(
				(_lines_text(r.description) or [r.item_code])[0]), title=_("Veneer scan nahi hua"))
		vdone.add(r.name)
		if dn_name in made:
			continue
		dn = frappe.get_doc("Delivery Note", dn_name)
		dn.posting_date = nowdate()
		dn.set_posting_time = 1
		dn.save()
		dn.submit()
		made.append(dn.name)
	rest = chosen - vdone
	for so in sos:
		if not rest:
			break
		dn = make_delivery_note(so)
		dn.set("items", [d for d in dn.items if d.so_detail in rest])
		if not dn.items:
			continue
		_fix_dn_warehouses(dn)
		dn.insert()
		dn.submit()
		made.append(dn.name)
	if not made:
		frappe.throw(_("Deliver karne ke liye koi line nahi bachi."))
	if gate == "approved":
		t = frappe.get_all("ToDo", filters={"reference_type": "Project", "reference_name": project, "status": "Closed",
			"description": ["like", DELIVERY_TAG + "%[APPROVED%"]}, pluck="name", order_by="creation desc", limit_page_length=1)
		if t:
			frappe.db.set_value("ToDo", t[0], "description",
				(frappe.db.get_value("ToDo", t[0], "description") or "") + " [USED {0}]".format(", ".join(made)))
	if owner and due > 0.99:
		pass  # the owner was shown what is due before confirming
	elif gate == "approved":
		_notify_owners(_("{0} ne ijazat se deliver kiya: {1} ({2})").format(_user_label(frappe.session.user), project,
			", ".join(made)), "Project", project)
	return {"doctype": "Delivery Note", "name": made[0], "others": made[1:]}


@frappe.whitelist()
def submit_project_bill(invoice):
	"""Owner / manager: submit a project's draft bill as it is (full amount)."""
	_check_role()
	if not _is_manager():
		frappe.throw(_("Project ka bill sirf owner submit kar sakta hai."), frappe.PermissionError)
	si = frappe.get_doc("Sales Invoice", invoice)
	if si.docstatus != 0 or not si.project:
		frappe.throw(_("Ye project ka draft bill nahi."))
	si.set_posting_time = 1
	si.flags.ignore_permissions = True
	si.submit()
	if not _is_owner():
		_notify_owners(_("{0} ne project ka bill submit kiya: {1} ({2}), Rs {3}").format(
			_user_label(frappe.session.user), si.name, si.customer_name,
			frappe.utils.fmt_money(si.rounded_total or si.grand_total, precision=0)), "Sales Invoice", si.name)
	return {"name": si.name, "total": flt(si.rounded_total or si.grand_total), "outstanding": flt(si.outstanding_amount)}


@frappe.whitelist()
def customers(txt=None):
	_check_role()
	txt = (txt or "").strip()
	or_filters = None
	if txt:
		or_filters = [["name", "like", f"%{txt}%"], ["customer_name", "like", f"%{txt}%"], ["mobile_no", "like", f"%{txt}%"],
			["alias", "like", f"%{txt}%"]]
		d = re.sub(r"\D", "", txt)
		if len(d) >= 4:
			# any other number of his, however it was typed (0300..., +92 300...)
			d = re.sub(r"^(0092|92|0)(?=3)", "", d)
			hit = frappe.db.sql_list("""select distinct l.link_name from `tabDynamic Link` l
				join `tabContact Phone` p on p.parent = l.parent and p.parenttype = 'Contact'
				where l.link_doctype = 'Customer' and l.parenttype = 'Contact' and regexp_replace(p.phone, '[^0-9]', '') like %s limit 50""",
				("%" + d + "%",))
			if hit:
				or_filters.append(["name", "in", hit])
	rows = frappe.get_list(
		"Customer",
		filters={"disabled": 0},
		or_filters=or_filters,
		fields=["name", "customer_name", "mobile_no", "alias as customer_ur"],
		order_by="modified desc",
		limit_page_length=25,
	)
	if rows:
		# money of theirs we still hold (paid more / advance / return): shown next to the name
		# (also when he owes more than that on another bill: it is still there to be put on a bill)
		held = set(frappe.db.sql_list("""select party from `tabPayment Ledger Entry`
			where party_type = 'Customer' and delinked = 0 and account_type = 'Receivable' and party in %(p)s
			group by party, against_voucher_type, against_voucher_no having sum(amount) < -0.99""", {"p": [r.name for r in rows]}))
		saved = _contact_phones([r.name for r in rows])
		for r in rows:
			r["credit"] = r["advance"] = 0
			r["phones"] = _phones(r.name, r.mobile_no, saved.get(r.name))
			r["refundable"] = 0
			if r.name in held:
				c = _customer_credit(r.name)
				r["credit"], r["advance"], r["refundable"] = c["loose"], c["advance"], c["free"]
	return rows


def _strips(ln):
	"""Clapper strips on a line: {sl, sw, sc, rft} (length/width in inch, their notation allowed), or None."""
	st = ln.get("strips")
	if not st:
		return None
	sl, sw, sc = _parse_inch(st.get("sl")), _parse_inch(st.get("sw")), flt(st.get("sc"))
	if sl <= 0 or sw <= 0 or sc <= 0:
		frappe.throw(_("Strips ki lambai, chaurai aur ginti teeno likhein."))
	return frappe._dict(sl=sl, sw=sw, sc=sc, rft=flt(sc * sl / 12, 3))


def _clean_lines(lines, exclude=None):
	"""Check every line against what is left in its bundle and work out SQFT on the server. Lines of the same
	bundle are kept apart (one may be strips) but their pieces are checked together."""
	if isinstance(lines, str):
		lines = json.loads(lines)
	rows = []
	for ln in lines or []:
		pcs = flt(ln.get("pieces"))
		if pcs <= 0:
			continue
		rows.append(frappe._dict(bundle_id=_bundle_id(ln.get("bundle_id")), pieces=pcs, strips=_strips(ln),
			cL=_parse_inch(ln.get("bill_L")), cW=_parse_inch(ln.get("bill_W")), rate=flt(ln.get("rate"))))
	if not rows:
		frappe.throw(_("Koi bundle ya pieces nahi diye."))
	infos, bad = {}, []
	for r in rows:
		if r.bundle_id not in infos:
			infos[r.bundle_id] = _bundle_info(r.bundle_id, exclude)
	for bid, info in infos.items():
		total = sum(r.pieces for r in rows if r.bundle_id == bid)
		if info.disabled:
			bad.append(_("Bundle {0} disabled hai.").format(bid))
		elif total > flt(info.avail_pieces) + 0.05:
			bad.append(_("Bundle {0}: {1} pieces likhe, sirf {2} bache hain.").format(
				info.bundle_no or bid, frappe.format(total), frappe.format(info.avail_pieces)))
	if bad:
		frappe.throw("<br>".join(bad))
	out = []
	for bid, info in infos.items():
		mine = [r for r in rows if r.bundle_id == bid]
		total = sum(r.pieces for r in mine)
		total_sqft = _sqft_for(info, total)
		given = 0
		for k, r in enumerate(mine):
			line = frappe._dict(info)
			line.pieces = r.pieces
			line.strips = r.strips
			line.rate = r.rate  # kept when an existing bill is edited
			# the last line of a bundle takes the remainder so the bundle's total comes out exact
			line.sqft = flt(total_sqft - given, 3) if k == len(mine) - 1 else flt(r.pieces * flt(info.psq), 3)
			given += line.sqft
			# the customer is billed by the bundle's customer size (stock still gives out the real SQFT)
			line.bill_sqft = flt(r.pieces * flt(info.BL) * flt(info.BW) / 144, 3) if flt(info.bpsq) else 0
			if cint(info.ask_size):
				# woods like Shesham: the bill size is what was written at sale time (the page fills in the bundle's
				# customer size to start with); nothing written, or the real size, means a plain SQFT row
				line.bill_sqft = 0
				if r.cL > 0 and r.cW > 0 and not r.strips and (flt(r.cL, 3) != flt(info.L, 3) or flt(r.cW, 3) != flt(info.W, 3)):
					line.BL, line.BW = flt(r.cL, 3), flt(r.cW, 3)
					line.bill_sqft = flt(r.pieces * line.BL * line.BW / 144, 3)
			out.append(line)
	return out


def _wood(item_name):
	return re.sub(r"\s*\(Old\)\s*$", "", item_name or "")


@frappe.whitelist()
def save(purpose, lines, customer=None, so_item=None, waste=None, quote=None, edit_doctype=None, edit_name=None):
	"""purpose 'project' (with so_item = Sales Order Item name) or 'sale' (with customer). A project can also take
	veneer from the waste stock: waste = [{sqft, wood}]. A sale can sell waste too: waste = [{item_code (the wood),
	sizes: [{L, W, pcs}], sqft}] - the bill shows only the wood, never that it came from waste."""
	_check_role()
	if purpose == "sale":
		return _save_sale(customer, lines, waste, quote=cint(quote), edit_doctype=edit_doctype, edit_name=edit_name)
	if purpose == "project":
		return _save_project(so_item, lines, waste)
	frappe.throw(_("Purpose galat hai."))


def _waste_sale_rows(waste):
	"""Waste veneer sold to a customer: which wood it is (a veneer item, for the bill) and its sizes."""
	if isinstance(waste, str):
		waste = json.loads(waste or "[]")
	rows = []
	for w in waste or []:
		item = (w.get("item_code") or "").strip()
		if not item or not frappe.db.exists("Item", item):
			frappe.throw(_("Waste ki lakdi chunein."))
		sizes = []
		for z in w.get("sizes") or []:
			L, W, pcs = flt(z.get("L"), 3), flt(z.get("W"), 3), flt(z.get("pcs"), 3)
			if L > 0 and W > 0 and pcs > 0:
				sizes.append(frappe._dict(L=L, W=W, pcs=pcs, sqft=flt(L * W * pcs / 144, 3)))
		sq = flt(sum(z.sqft for z in sizes), 3) if sizes else flt(w.get("sqft"), 3)
		if sq <= 0:
			continue
		name = frappe.db.get_value("Item", item, "item_name") or item
		rows.append(frappe._dict(item=item, item_name=_wood(name), sizes=sizes, sqft=sq, pieces=flt(sum(z.pcs for z in sizes), 3),
			rate=flt(w.get("rate"))))
	need = flt(sum(r.sqft for r in rows), 3)
	if rows and need > _waste_available() + 0.01:
		frappe.throw(_("Waste stock mein sirf {0} sqft hai (jo kisi aur kaam ke liye nahi rakha). {1} sqft likha.").format(
			frappe.format(_waste_available()), frappe.format(need)))
	return rows


def _sale_rows(picks, wrows):
	"""Bill rows for scanned bundle lines and waste lines (rates carried over when an old bill is edited)."""
	rows = []
	for p in picks:
		wood = frappe.utils.escape_html(_wood(p.item_name))
		row = {
			"item_code": p.item_code,
			"qty": p.sqft,
			"uom": p.stock_uom,
			"conversion_factor": 1,
			"warehouse": p.warehouse,
			"use_serial_batch_fields": 1,
			"batch_no": p.bundle_id,
			"custom_pieces": p.pieces,
			"description": '<div class="ql-editor read-mode"><p>{0}</p><p>{1:g} x {2:g} x {3:g} = {4:g}</p></div>'.format(
				wood, p.L, p.W, p.pieces, p.sqft
			),
		}
		if p.bill_sqft and not p.strips:
			# customer size: the bill shows it in Sq.Ft, stock gives out the real SQFT (conversion factor)
			row.update({
				"qty": p.bill_sqft,
				"uom": BILL_UOM,
				"conversion_factor": flt(p.sqft / p.bill_sqft, 9),
				"description": '<div class="ql-editor read-mode"><p>{0}</p><p>{1:g} x {2:g} x {3:g} = {4:g}</p></div>'.format(
					wood, p.BL, p.BW, p.pieces, p.bill_sqft
				),
			})
		if p.strips:
			# billed per running foot; stock still gives out the full pieces that were cut
			st = p.strips
			row.update({
				"qty": st.rft,
				"uom": "RFT",
				"conversion_factor": flt(p.sqft / st.rft, 9),
				"description": '<div class="ql-editor read-mode"><p>{0} Strips</p><p>{1:g} x {2:g} x {3:g} = {4:g} RFT</p></div>'.format(
					wood, st.sl, st.sw, st.sc, st.rft
				),
			})
		if flt(p.rate) > 0:
			row["rate"] = flt(p.rate)
		if frappe.db.exists("Cost Center", VENEER_CC):
			row["cost_center"] = VENEER_CC
		rows.append(row)
	for w in wrows:
		# stock comes out of Waste-Veneer; the bill shows only the wood and its sizes (item_name = the wood)
		wood = frappe.utils.escape_html(w.item_name)
		sizes = "".join("<p>{0:g} x {1:g} x {2:g} = {3:g}</p>".format(z.L, z.W, z.pcs, z.sqft) for z in w.sizes)
		row = {
			"item_code": WASTE_ITEM,
			"item_name": w.item_name,
			"qty": w.sqft,
			"uom": frappe.db.get_value("Item", WASTE_ITEM, "stock_uom") or "SQFT",
			"conversion_factor": 1,
			"warehouse": WASTE_WAREHOUSE,
			"custom_pieces": w.pieces or None,
			"description": '<div class="ql-editor read-mode"><p>{0}</p>{1}</div>'.format(wood, sizes),
		}
		if flt(w.rate) > 0:
			row["rate"] = flt(w.rate)
		if frappe.db.exists("Cost Center", VENEER_CC):
			row["cost_center"] = VENEER_CC
		rows.append(row)
	return rows


def _sale_picks(lines, waste, exclude=None):
	wrows = _waste_sale_rows(waste)
	has_lines = any(flt(ln.get("pieces")) > 0 for ln in (json.loads(lines) if isinstance(lines, str) else (lines or [])))
	if not has_lines and not wrows:
		frappe.throw(_("Koi bundle ya waste nahi diya."))
	picks = _clean_lines(lines, exclude) if has_lines else []
	return picks, wrows


def _save_sale(customer, lines, waste=None, quote=0, edit_doctype=None, edit_name=None):
	if not customer or not frappe.db.exists("Customer", customer):
		frappe.throw(_("Customer chunein."))
	if edit_name:
		return _edit_draft_sale(edit_doctype, edit_name, customer, lines, waste)
	picks, wrows = _sale_picks(lines, waste)
	company = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company")
	si = frappe.new_doc("Sales Invoice")
	si.customer = customer
	si.company = company
	si.posting_date = nowdate()
	si.due_date = nowdate()
	si.update_stock = 1
	si.set_warehouse = picks[0].warehouse if picks else WASTE_WAREHOUSE
	if frappe.db.exists("Cost Center", VENEER_CC):
		si.cost_center = VENEER_CC
	for row in _sale_rows(picks, wrows):
		si.append("items", row)
	if quote:
		return _sale_to_quotation(si, picks)
	si.insert()
	return {"doctype": "Sales Invoice", "name": si.name,
		"lines": [(p.bundle_id, p.pieces, p.sqft, (p.strips or {}).get("rft"), p.bill_sqft or None) for p in picks]
			+ [("waste", w.pieces, w.sqft, None, None) for w in wrows]}


QUOTE_DAYS = 15


def _sale_to_quotation(si, picks, q=None):
	"""Same rows as the bill would have, as a Quotation: nothing leaves stock and no bundle is booked. With q (a draft
	quotation being edited) its rows are replaced."""
	if q is None:
		q = frappe.new_doc("Quotation")
		q.quotation_to = "Customer"
		q.company = si.company
		q.transaction_date = nowdate()
		q.valid_till = frappe.utils.add_days(nowdate(), QUOTE_DAYS)
	q.party_name = si.customer
	q.set("items", [])
	qmeta = frappe.get_meta("Quotation Item")
	bundle_of = {}
	for r in si.items:
		row = {k: r.get(k) for k in ("item_code", "item_name", "qty", "uom", "conversion_factor", "description", "rate")}
		if not flt(row.get("rate")):
			row.pop("rate", None)
		# the bundle and pieces stay on the quotation row so it can be edited later
		if qmeta.has_field("custom_bundle_id"):
			row["custom_bundle_id"] = r.batch_no
		if qmeta.has_field("custom_pieces"):
			row["custom_pieces"] = r.get("custom_pieces")
		q.append("items", row)
		bundle_of[len(q.items) - 1] = r.batch_no
	q.flags.ignore_permissions = True
	q.save()
	owner = _is_owner()
	items = []
	for i, r in enumerate(q.items):
		b = bundle_of.get(i)
		items.append({
			"row": r.name,
			"wood": _wood(r.item_name or r.item_code),
			"bundle_no": frappe.db.get_value("Batch", b, "custom_bundle_no") if b else None,
			"pieces": flt(si.items[i].get("custom_pieces")),
			"qty": flt(r.qty, 3),
			"uom": r.uom,
			"rate": flt(r.rate),
			"cost": flt(_batch_cost(b) * (flt(r.conversion_factor) or 1), 2) if (owner and b) else 0,
		})
	return {"doctype": "Quotation", "name": q.name, "quote": 1, "customer": q.party_name, "customer_name": q.customer_name,
		"customer_ur": _cust_ur(q.party_name), "items": items, "can_delete": 1, "can_edit": 1}


# ---------------------------------------------------------------- edit a veneer sale / quotation

def _sale_for_edit(doctype, name):
	"""A veneer sale or quotation that may be edited by the person asking: a draft by its maker or the owner; a
	submitted bill only by the owner, and only while nothing was returned from it."""
	if doctype not in ("Sales Invoice", "Quotation"):
		frappe.throw(_("Ye cheez yahan se badal nahi sakti."))
	doc = frappe.get_doc(doctype, name)
	if doc.docstatus == 2:
		frappe.throw(_("{0} cancel ho chuka hai.").format(name))
	if doctype == "Sales Invoice":
		if doc.is_return or _is_project_sale(doc):
			frappe.throw(_("Project ya return ka bill yahan se edit nahi hota."))
		if doc.docstatus == 1:
			if not _is_owner():
				frappe.throw(_("Submit hua bill sirf owner badal sakta hai."), frappe.PermissionError)
			if frappe.db.exists("Sales Invoice", {"is_return": 1, "return_against": name, "docstatus": ["<", 2]}):
				frappe.throw(_("Is bill se maal wapis (return) ho chuka hai; isay edit nahi kar sakte."))
	elif doc.docstatus != 0:
		frappe.throw(_("Sirf Draft quotation badal sakti hai."))
	if doc.docstatus == 0 and not _is_owner() and doc.owner != frappe.session.user:
		frappe.throw(_("Ye draft {0} ne banaya tha. Sirf woh ya owner isay badal sakta hai.").format(_user_label(doc.owner)),
			frappe.PermissionError)
	return doc


_SIZE_LINE = re.compile(r"^\s*([\d.]+)\s*x\s*([\d.]+)\s*x\s*([\d.]+)\s*=\s*([\d.]+)")
PIECE_UOM = "No's"  # per-piece kaam lines are billed in this unit
_SIZE_LINE_NOSQFT = re.compile(r"^\s*([\d.]+)\s*x\s*([\d.]+)\s*x\s*([\d.]+)\s*$")  # per-piece line


@frappe.whitelist()
def sale_edit_data(doctype, name):
	"""The lines of a veneer bill / quotation in the form the scan page works with, to edit them."""
	_check_role()
	doc = _sale_for_edit(doctype, name)
	submitted = doc.docstatus == 1
	lines, waste = [], []
	for r in doc.items:
		bid = r.get("batch_no") or r.get("custom_bundle_id")
		txt = _lines_text(r.description)
		if bid and frappe.db.exists("Batch", bid):
			info = _bundle_info(bid, exclude=None if submitted else doc.name)
			if submitted:
				# cancelling the bill gives its pieces back to the bundle
				info.avail_sqft = flt(info.avail_sqft + flt(r.stock_qty), 3)
				info.stock_sqft = flt(info.stock_sqft + flt(r.stock_qty), 3)
				info.avail_pieces = flt(info.avail_sqft / info.psq, 1) if info.psq else 0
			ln = {"info": info, "pieces": flt(r.get("custom_pieces")) or _row_pieces(r), "rate": flt(r.rate), "strips": None, "csize": None}
			m = _SIZE_LINE.match(txt[1]) if len(txt) > 1 else None
			if (r.uom or "").upper() == "RFT" and m:
				ln["strips"] = {"sl": _inch_text(m.group(1)), "sw": _inch_text(m.group(2)), "sc": cint(flt(m.group(3))), "rft": flt(m.group(4), 3)}
			elif r.uom == BILL_UOM and cint(info.ask_size) and m:
				ln["csize"] = {"L": _inch_text(m.group(1)), "W": _inch_text(m.group(2)), "BL": flt(m.group(1)), "BW": flt(m.group(2))}
			lines.append(ln)
		elif r.item_code == WASTE_ITEM:
			wood = r.item_name or (txt[0] if txt else "")
			item = frappe.db.get_value("Item", {"item_name": wood, "has_batch_no": 1}, "name") or (wood if frappe.db.exists("Item", wood) else None)
			sizes = []
			for t in txt[1:]:
				m = _SIZE_LINE.match(t)
				if m:
					sizes.append({"Ls": _inch_text(m.group(1)), "Ws": _inch_text(m.group(2)), "L": flt(m.group(1)), "W": flt(m.group(2)), "pcs": flt(m.group(3))})
			waste.append({"wood_item": item or wood, "sizes": sizes, "sqft": flt(r.stock_qty or r.qty, 3),
				"pieces": flt(sum(z["pcs"] for z in sizes), 3), "rate": flt(r.rate)})
		else:
			frappe.throw(_("Is {0} mein '{1}' ki line scan se nahi bani (bundle nahi). Isay desk se badlein.").format(name, r.item_code))
	cust = doc.customer if doctype == "Sales Invoice" else doc.party_name
	return {"doctype": doctype, "name": name, "docstatus": doc.docstatus, "quote": 1 if doctype == "Quotation" else 0,
		"customer": {"name": cust, "customer_name": doc.customer_name, "customer_ur": _cust_ur(cust)},
		"lines": lines, "waste": waste}


def _edit_draft_sale(doctype, name, customer, lines, waste):
	"""A draft bill / quotation gets its rows replaced by the edited lines (same number)."""
	doc = _sale_for_edit(doctype, name)
	if doc.docstatus != 0:
		frappe.throw(_("Submit hua bill is tarah nahi badalta."))
	picks, wrows = _sale_picks(lines, waste, exclude=name if doctype == "Sales Invoice" else None)
	si = frappe.new_doc("Sales Invoice")
	si.customer = customer
	si.company = doc.company
	for row in _sale_rows(picks, wrows):
		si.append("items", row)
	if doctype == "Quotation":
		return _sale_to_quotation(si, picks, q=doc)
	doc.customer = customer
	doc.set_warehouse = picks[0].warehouse if picks else WASTE_WAREHOUSE
	doc.set("items", [])
	for row in _sale_rows(picks, wrows):
		doc.append("items", row)
	doc.flags.ignore_permissions = True
	doc.save()
	return {"doctype": "Sales Invoice", "name": doc.name, "edited": 1}


def _bill_links(si_name):
	"""Payments and discount entries now sitting on a bill (they come off it when it is cancelled)."""
	return frappe.db.sql("""select voucher_type, voucher_no, -sum(amount) as amt from `tabPayment Ledger Entry`
		where against_voucher_type = 'Sales Invoice' and against_voucher_no = %s and voucher_no != %s and delinked = 0
			and voucher_type in ('Payment Entry', 'Journal Entry')
		group by voucher_type, voucher_no having -sum(amount) > 0.009""", (si_name, si_name), as_dict=True)


def _relink(si, links):
	"""Put the payments / discounts of the cancelled bill back on its new bill."""
	names = [x.voucher_no for x in links]
	if not names or si.docstatus != 1:
		return 0
	return _reconcile(si.customer, si.company, si.debit_to, si.name, only=names)


@frappe.whitelist()
def edit_submitted_sale(invoice, customer, lines, waste=None):
	"""Owner: a submitted veneer bill is changed - it is cancelled and a new one (same date, number -1) is made from
	the edited lines with their rates and submitted; payments and discounts on the old bill go on the new one."""
	_check_role()
	old = _sale_for_edit("Sales Invoice", invoice)
	if old.docstatus != 1:
		frappe.throw(_("Ye bill submit nahi hua; isay seedha badlein."))
	if not customer or not frappe.db.exists("Customer", customer):
		frappe.throw(_("Customer chunein."))
	links = _bill_links(old.name)
	old.flags.ignore_permissions = True
	old.cancel()
	picks, wrows = _sale_picks(lines, waste)
	rows = _sale_rows(picks, wrows)
	if any(not flt(r.get("rate")) for r in rows):
		frappe.throw(_("Har line ka rate likhein."))
	si = frappe.new_doc("Sales Invoice")
	si.update({"customer": customer, "company": old.company, "posting_date": old.posting_date, "posting_time": old.posting_time,
		"set_posting_time": 1, "due_date": old.posting_date, "update_stock": 1, "amended_from": old.name,
		"set_warehouse": picks[0].warehouse if picks else WASTE_WAREHOUSE})
	if frappe.db.exists("Cost Center", VENEER_CC):
		si.cost_center = VENEER_CC
	for row in rows:
		row["price_list_rate"] = 0
		si.append("items", row)
	si.flags.ignore_permissions = True
	si.insert()
	si.submit()
	moved = _relink(si, links) if customer == old.customer else 0
	si.reload()
	return {"doctype": "Sales Invoice", "name": si.name, "old": old.name, "total": flt(si.rounded_total or si.grand_total),
		"outstanding": flt(si.outstanding_amount), "moved": moved,
		"left_over": flt(sum(flt(x.amt) for x in links) - moved, 2) if links else 0}


@frappe.whitelist()
def submit_quote(quotation, rates):
	"""Set the rates of a quotation made in Veneer Scan and submit it (no stock moves)."""
	_check_role()
	if isinstance(rates, str):
		rates = json.loads(rates or "{}")
	q = frappe.get_doc("Quotation", quotation)
	if q.docstatus != 0:
		frappe.throw(_("Ye quotation pehle hi final ho chuki hai."))
	for r in q.items:
		if r.name in rates:
			r.rate = flt(rates[r.name])
			r.price_list_rate = 0
			r.discount_percentage = 0
			r.discount_amount = 0
		if flt(r.rate) <= 0:
			frappe.throw(_("Har line ka rate likhein ({0}).").format(r.item_code))
	q.flags.ignore_permissions = True
	q.save()
	q.submit()
	if not _is_owner():
		_notify_owners(_("{0} ne quotation banayi: {1} ({2}), Rs {3}").format(
			_user_label(frappe.session.user), q.name, q.customer_name,
			frappe.utils.fmt_money(q.rounded_total or q.grand_total, precision=0)), "Quotation", q.name)
	return {"name": q.name, "total": flt(q.rounded_total or q.grand_total)}


def _waste_available():
	"""Waste-Veneer in the Veneer Department not yet taken by an open Work Order."""
	stock = flt(frappe.db.get_value("Bin", {"item_code": WASTE_ITEM, "warehouse": WASTE_WAREHOUSE}, "actual_qty"))
	held = flt(frappe.db.sql(
		"""select sum(b.sqft) from `tabWork Order Bundle` b join `tabWork Order` w on w.name = b.parent and b.parenttype = 'Work Order'
		where b.item_code = %s and (w.docstatus = 0 or (w.docstatus = 1 and w.status = 'Not Started'))""", (WASTE_ITEM,))[0][0])
	return flt(stock - held, 3)


def _waste_rows(waste):
	if isinstance(waste, str):
		waste = json.loads(waste or "[]")
	rows = []
	for w in waste or []:
		sq = flt(w.get("sqft"), 3)
		if sq > 0:
			rows.append(frappe._dict(sqft=sq, wood=(w.get("wood") or "").strip()[:60]))
	need = sum(r.sqft for r in rows)
	if rows and need > _waste_available() + 0.01:
		frappe.throw(_("Waste stock mein sirf {0} sqft hai (jo kisi aur kaam ke liye nahi rakha). {1} sqft likha.").format(
			frappe.format(_waste_available()), frappe.format(need)))
	return rows


def _set_required(wo):
	"""Required items of a veneer Work Order = what its bundle rows hold (the service BOM lists the service itself
	as raw material: that placeholder row is dropped)."""
	totals, first_wh = {}, {}
	for b in wo.custom_bundles:
		totals[b.item_code] = flt(totals.get(b.item_code, 0) + flt(b.sqft), 3)
		first_wh.setdefault(b.item_code, b.warehouse)
	def keep(r):
		if r.item_code == wo.production_item:
			return False
		# veneer rows come only from the bundle rows; anything else on the BOM stays as it is
		veneer = r.item_code == WASTE_ITEM or frappe.get_cached_value("Item", r.item_code, "has_batch_no")
		return r.item_code in totals or not veneer
	wo.set("required_items", [r for r in wo.required_items if keep(r)])
	for item_code, qty in totals.items():
		r = next((x for x in wo.required_items if x.item_code == item_code), None)
		if r:
			r.required_qty = qty
			r.source_warehouse = first_wh.get(item_code) or r.source_warehouse
		else:
			it = frappe.db.get_value("Item", item_code, ["item_name", "stock_uom", "description"], as_dict=True)
			wo.append("required_items", {"item_code": item_code, "item_name": it.item_name, "description": it.description,
				"stock_uom": it.stock_uom, "required_qty": qty, "source_warehouse": first_wh.get(item_code),
				"include_item_in_manufacturing": 1})


def _save_project(so_item, lines, waste=None):
	so_name = frappe.db.get_value("Sales Order Item", so_item, "parent") if so_item else None
	if not so_name:
		frappe.throw(_("Project ki line chunein."))
	kind = _veneer_kind(frappe.db.get_value("Sales Order Item", so_item, "item_code"))
	if kind == "bundle":
		return _save_veneer_line(so_item, lines)
	if kind == "waste":
		frappe.throw(_("Ye line waste veneer ki hai: delivery par Veneer Department ke waste se niklegi, scan ki zaroorat nahi."))
	so = frappe.get_doc("Sales Order", so_name)
	if so.docstatus != 1 or so.status in ("Closed", "Completed"):
		frappe.throw(_("Sales Order {0} open nahi hai.").format(so.name))

	wo_name = frappe.db.get_value("Work Order", {"sales_order_item": so_item, "docstatus": 0}, "name")
	if not wo_name:
		done = frappe.db.get_value("Work Order", {"sales_order_item": so_item, "docstatus": 1}, "name")
		if done:
			frappe.throw(
				_("Is line ka Work Order {0} submit ho chuka hai. Scan se us mein bundle nahi jor sakte.").format(done)
			)
	# pieces already on this Work Order stay counted as reserved: new pieces come on top of them
	raw = json.loads(lines) if isinstance(lines, str) else (lines or [])
	wrows = _waste_rows(waste)
	picks = _clean_lines(raw) if raw or not wrows else []

	if not wo_name:
		from erpnext.selling.doctype.sales_order.sales_order import get_work_order_items, make_work_orders

		items = [i for i in get_work_order_items(so.name) if i.get("sales_order_item") == so_item]
		if not items:
			frappe.throw(_("Is line ka Work Order nahi ban sakta (BOM nahi, ya qty pehle hi poori ho chuki)."))
		names = make_work_orders(json.dumps({"items": items}), so.name, so.company, so.project)
		wo_name = names[0]

	wo = frappe.get_doc("Work Order", wo_name)
	# the service BOMs list the service itself as raw material: drop that placeholder row
	wo.set("required_items", [r for r in wo.required_items if r.item_code != wo.production_item])
	for p in picks:
		note = " | strips {0:g} x {1:g} x {2:g}".format(p.strips.sl, p.strips.sw, p.strips.sc) if p.strips else ""
		row = next((b for b in wo.custom_bundles if b.bundle_id == p.bundle_id), None)
		if row:
			row.pieces = flt(row.pieces) + p.pieces
			row.sqft = flt(flt(row.sqft) + p.sqft, 3)
			if note:
				row.size = ((row.size or "") + note)[:140]
		else:
			wo.append(
				"custom_bundles",
				{
					"item_code": p.item_code,
					"bundle_id": p.bundle_id,
					"bundle_no": p.bundle_no,
					"size": ("{0:g} x {1:g}".format(p.L, p.W) + note)[:140],
					"pieces": p.pieces,
					"sqft": p.sqft,
					"warehouse": p.warehouse,
				},
			)
	for w in wrows:
		wo.append("custom_bundles", {"item_code": WASTE_ITEM, "bundle_id": None, "bundle_no": "Waste",
			"size": (w.wood or "Waste")[:140], "pieces": 0, "sqft": w.sqft, "warehouse": WASTE_WAREHOUSE})
	_set_required(wo)
	wo.save()
	return {
		"doctype": "Work Order",
		"name": wo.name,
		"project": so.project,
		"lines": [(p.bundle_id, p.pieces, p.sqft) for p in picks],
		"waste_sqft": sum(w.sqft for w in wrows),
	}


def _save_veneer_line(so_item, lines):
	"""Veneer the customer gets as it is (a project line whose item is a bundle veneer): the scanned pieces go on a
	draft Delivery Note for that line - reserved from now on, out of stock when the line is delivered."""
	from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

	it = frappe.db.get_value("Sales Order Item", so_item,
		["name", "parent", "item_code", "item_name", "qty", "delivered_qty", "conversion_factor", "rate", "uom", "stock_uom"], as_dict=True)
	so = frappe.get_doc("Sales Order", it.parent)
	if so.docstatus != 1 or so.status in ("Closed", "Completed", "On Hold"):
		frappe.throw(_("Sales Order {0} open nahi hai.").format(so.name))
	picks = _clean_lines(lines)
	wrong = [p for p in picks if p.item_code != it.item_code]
	if wrong:
		frappe.throw(_("Is line ki lakdi {0} hai; bundle #{1} {2} ka hai.").format(
			frappe.bold(_wood(it.item_name or it.item_code)), wrong[0].bundle_no or wrong[0].bundle_id, frappe.bold(_wood(wrong[0].item_name))))
	if any(p.strips for p in picks):
		frappe.throw(_("Customer ko jane wale veneer mein strips nahi likh sakte; poore pieces likhein."))
	cf = flt(it.conversion_factor) or 1
	need = flt((flt(it.qty) - flt(it.delivered_qty)) * cf, 3)
	have = flt(sum(a.sqft for a in _veneer_attached(so_item)), 3)
	add = flt(sum(p.sqft for p in picks), 3)
	allow = flt(frappe.db.get_single_value("Stock Settings", "over_delivery_receipt_allowance"))
	limit = flt(need * (1 + allow / 100), 3)
	if have + add > limit + 0.001:
		frappe.throw(_("Is line par {0} sqft dena hai (zyada se zyada {1}). Pehle {2} sqft lag chuka, ab {3} sqft likha.").format(
			frappe.format(need), frappe.format(limit), frappe.format(have), frappe.format(add)), title=_("Veneer zyada hai"))
	dn_name = _veneer_draft_dn(so_item)
	if dn_name:
		dn = frappe.get_doc("Delivery Note", dn_name)
		base = next((d for d in dn.items if d.so_detail == so_item), None)
	else:
		dn = make_delivery_note(so.name)
		base = next((d for d in dn.items if d.so_detail == so_item), None)
		if not base:
			frappe.throw(_("Is line mein deliver karne ko kuch nahi bacha."))
		dn.set("items", [])
	skip = {"name", "idx", "parent", "parentfield", "parenttype", "doctype", "docstatus", "creation", "modified", "owner",
		"modified_by", "batch_no", "serial_no", "serial_and_batch_bundle", "custom_pieces", "qty", "stock_qty",
		"conversion_factor", "uom", "warehouse", "description", "amount", "base_amount", "net_amount", "base_net_amount"}
	tmpl = {k: v for k, v in base.as_dict().items() if k not in skip and not k.startswith("__")}
	for p in picks:
		desc = '<div class="ql-editor read-mode"><p>{0}</p><p>{1:g} x {2:g} x {3:g} = {4:g}</p></div>'.format(
			frappe.utils.escape_html(_wood(p.item_name)), p.L, p.W, p.pieces, p.sqft)
		row = next((d for d in dn.items if d.batch_no == p.bundle_id and d.so_detail == so_item), None)
		if row:
			row.qty = flt(flt(row.qty) + p.sqft, 3)
			row.custom_pieces = flt(row.custom_pieces) + p.pieces
			continue
		dn.append("items", dict(tmpl, **{
			"qty": p.sqft, "uom": it.stock_uom or p.stock_uom, "stock_uom": it.stock_uom or p.stock_uom, "conversion_factor": 1,
			"rate": flt(flt(it.rate) / cf, 4), "warehouse": p.warehouse, "use_serial_batch_fields": 1, "batch_no": p.bundle_id,
			"custom_pieces": p.pieces, "description": desc, "so_detail": so_item, "against_sales_order": so.name,
		}))
	if dn.meta.has_field("set_warehouse"):
		dn.set_warehouse = None
	dn.flags.ignore_permissions = True
	dn.save()
	return {
		"doctype": "Delivery Note",
		"name": dn.name,
		"project": so.project,
		"veneer": 1,
		"lines": [(p.bundle_id, p.pieces, p.sqft) for p in picks],
		"attached_sqft": flt(have + add, 3),
		"need_sqft": need,
	}


# ---------------------------------------------------------------- new customer (sale)

def _normalize_phone(phone):
	d = re.sub(r"\D", "", phone or "")
	if d.startswith("0092"):
		d = d[4:]
	if d.startswith("92") and len(d) == 12:
		d = "0" + d[2:]
	if len(d) == 10 and d.startswith("3"):
		d = "0" + d
	if not re.fullmatch(r"03\d{9}", d):
		frappe.throw(_("Phone number sahi likhein, jaise 03001234567."))
	return d


@frappe.whitelist()
def create_customer(customer_name, phone):
	"""New customer whose ID is the phone number. If that number is already a customer, it is returned
	with exists=True (nothing is created)."""
	_check_role()
	customer_name = (customer_name or "").strip()
	if not customer_name:
		frappe.throw(_("Customer ka naam likhein."))
	ph = _normalize_phone(phone)
	existing = _customer_by_phone(ph)  # also his second / third number: one person, one account
	if existing:
		return {"exists": True, "customer": existing}
	doc = frappe.new_doc("Customer")
	doc.customer_name = customer_name
	doc.customer_type = "Individual"
	doc.mobile_no = ph
	for field, setting in (("customer_group", "customer_group"), ("territory", "territory")):
		default = frappe.db.get_single_value("Selling Settings", setting)
		if default:
			doc.set(field, default)
	doc.insert(set_name=ph)
	return {"exists": False, "customer": {"name": doc.name, "customer_name": doc.customer_name, "mobile_no": ph}}


def _phone_of(customer, mobile):
	"""The number to use for a customer: the one written on him, else his ID when that is a phone number."""
	for v in (mobile, customer):
		try:
			return _normalize_phone(v)
		except Exception:
			frappe.clear_messages()
	return ""


def _customer_by_phone(ph, exclude=None):
	"""The customer who has this number: as his ID, his main number, or any other number saved on his contact."""
	last = ph[-10:]
	digits = "right(regexp_replace(ifnull({0}, ''), '[^0-9]', ''), 10) = %(last)s"
	r = frappe.db.sql("""select c.name, c.customer_name, c.mobile_no from `tabCustomer` c
		where c.name != %(no)s and (c.name = %(ph)s or """ + digits.format("c.mobile_no") + """
			or c.name in (select l.link_name from `tabDynamic Link` l join `tabContact Phone` p on p.parent = l.parent and p.parenttype = 'Contact'
				where l.link_doctype = 'Customer' and l.parenttype = 'Contact' and """ + digits.format("p.phone") + """))
		order by c.disabled, c.name = %(ph)s desc limit 1""", {"no": exclude or "", "ph": ph, "last": last}, as_dict=True)
	return r[0] if r else None


def _contact_phones(customers):
	"""{customer: [numbers saved on his contacts]}"""
	out = {}
	if customers:
		for r in frappe.db.sql("""select l.link_name as customer, p.phone from `tabDynamic Link` l
				join `tabContact Phone` p on p.parent = l.parent and p.parenttype = 'Contact'
				where l.link_doctype = 'Customer' and l.parenttype = 'Contact' and l.link_name in %(c)s
				order by p.is_primary_mobile_no desc, p.idx""", {"c": list(customers)}, as_dict=True):
			out.setdefault(r.customer, []).append(r.phone)
	return out


def _phones(customer, mobile, saved):
	"""All numbers of a customer, the main one first. A phone number that is his ID always counts."""
	out = []
	for v in [mobile] + list(saved or []) + [customer]:
		ph = _phone_of("", v)
		if ph and ph not in out:
			out.append(ph)
	return out


@frappe.whitelist()
def save_customer_phones(customer, phones):
	"""Save all numbers of a customer, the main one (bills go to it on WhatsApp) first. The main number is also his ID:
	the record is renamed to it, and ERPNext moves every bill, payment and project along. The old number stays saved.
	Anyone here can add a number; taking one off or changing the main one is for the owner / manager. A number that
	another customer already has is not saved: that customer is returned, so a double entry is noticed."""
	_check_role()
	old = frappe.db.get_value("Customer", customer, ["name", "customer_name", "mobile_no", "customer_primary_contact"], as_dict=True)
	if not old:
		frappe.throw(_("Customer nahi mila."))
	new = []
	for v in json.loads(phones) if isinstance(phones, str) and phones.strip().startswith("[") else (phones or []):
		ph = _normalize_phone(v)
		if ph not in new:
			new.append(ph)
	if not new:
		frappe.throw(_("Kam az kam ek number likhein."))
	had = _phones(customer, old.mobile_no, _contact_phones([customer]).get(customer))
	if had and not _is_manager() and (set(had) - set(new) or new[0] != had[0]):
		frappe.throw(_("Purana number sirf owner ya manager badal ya hata sakta hai. Aap naya number add kar sakte hain."), frappe.PermissionError)
	for ph in new:
		hit = _customer_by_phone(ph, exclude=customer) if ph not in had else None
		if hit:
			return {"taken": {"name": hit.name, "customer_name": hit.customer_name, "phone": ph}}
	contact = old.customer_primary_contact
	if not contact or not frappe.db.exists("Contact", contact):
		contact = frappe.db.get_value("Dynamic Link", {"parenttype": "Contact", "link_doctype": "Customer", "link_name": customer}, "parent")
	if contact:
		c = frappe.get_doc("Contact", contact)
	else:
		c = frappe.new_doc("Contact")
		c.first_name = old.customer_name
		c.is_primary_contact = 1
		c.append("links", {"link_doctype": "Customer", "link_name": customer})
	other = [r.phone for r in c.phone_nos if not _phone_of("", r.phone)]  # a landline or foreign number stays
	c.set("phone_nos", [])
	for k, ph in enumerate(new + other):
		c.append("phone_nos", {"phone": ph, "is_primary_mobile_no": 1 if k == 0 else 0})
	c.flags.ignore_permissions = True
	c.save()
	frappe.db.set_value("Customer", customer, {"mobile_no": new[0], "customer_primary_contact": c.name})
	frappe.clear_document_cache("Customer", customer)
	if had != new:
		frappe.get_doc("Customer", customer).add_comment("Info", "[Veneer Scan] {0}: {1} -> {2}".format(_("Phone numbers"),
			", ".join(had) or "-", ", ".join(new)))
	name = customer
	if customer != new[0]:
		if frappe.db.exists("Customer", new[0]):
			# only when both records had this number before: never merge two accounts
			frappe.msgprint(_("Number save ho gaye, lekin ID nahi badli: {0} pehle se ek aur customer ki ID hai.").format(new[0]))
		else:
			from frappe.model.rename_doc import rename_doc

			name = rename_doc("Customer", customer, new[0], force=True, ignore_permissions=True, show_alert=False)
	return {"name": name, "old": customer, "phones": _phones(name, new[0], new)}


# ---------------------------------------------------------------- new project from scan (Project + Sales Order + bill)

SHEET_COMPANY = "ZRK"
PROJECT_DAYS = 7


@frappe.whitelist()
def project_form():
	"""What the 'Naya Project' form offers: the kinds of work (SQFT items made by a BOM), sheet sizes, bundle woods."""
	_check_role()
	work = frappe.get_all("Item", filters={"disabled": 0, "default_bom": ["is", "set"], "stock_uom": "SQFT"},
		fields=["name", "item_name"], order_by="item_name asc")
	sheets = []
	for n in frappe.get_all("Item", filters={"disabled": 0, "name": ["like", "Sheet %mm"]}, pluck="name"):
		m = re.fullmatch(r"Sheet (\d+(?:\.\d+)?)mm", n)
		if m:
			sheets.append(m.group(1))
	sheets.sort(key=flt)
	w = _wood_lists()
	return {"work": work, "sheets": sheets, "woods": w["items"], "wood_names": w["names"], "waste": _waste_available(),
		"manager": _is_manager(), "owner": _is_owner(), "sheet_company": SHEET_COMPANY}


@frappe.whitelist()
def rate_history(customer=None, wood=None, kind="work", project=None, work=None, level=None):
	"""Past rates for the project form: what submitted bills charged this customer, and others, for the same woods.
	kind: 'work' (face making / pressing), 'veneer' (veneer sold) or 'waste' (waste veneer sold). work: the kind of work to
	compare with ('Face Making + Pressing'; empty = all). level: design level shown first. Owner / manager only."""
	from adms_bridge import rate_history as rh

	_check_role()
	if not _is_manager():
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	design = ", '' as level, '' as image"
	if frappe.get_meta("Sales Invoice Item").has_field("custom_design_level"):
		design = """, coalesce(nullif(soi.custom_design_level, ''), sii.custom_design_level) as level,
			coalesce(nullif(soi.custom_design_image, ''), sii.custom_design_image) as image"""
	rows = frappe.db.sql("""select sii.name as row_name, si.customer, si.customer_name, si.posting_date as date, si.name as invoice, si.project,
			sii.item_code, sii.item_name as item, sii.description as text, sii.qty, sii.uom, sii.conversion_factor, sii.rate, sii.net_rate,
			i.has_batch_no, i.item_group""" + design + """
		from `tabSales Invoice Item` sii
			join `tabSales Invoice` si on si.name = sii.parent
			left join `tabItem` i on i.name = sii.item_code
			left join `tabSales Order Item` soi on soi.name = sii.so_detail
		where si.docstatus = 1 and si.is_return = 0 and sii.rate > 0 and (%s = '' or ifnull(si.project, '') != %s)
		order by si.posting_date desc, si.creation desc, sii.idx asc""", (project or "", project or ""), as_dict=True)

	def line_kind(r):
		if r.item_code == WASTE_ITEM:
			return "waste"
		if r.has_batch_no or r.item_group == "Raw Material":
			return "veneer"
		if (r.item_code or "").startswith("Sheet ") or not r.item_code:
			return "other"
		return "work"

	names = frappe.get_all("Item", filters={"has_batch_no": 1, "name": ["not like", "ZZ%"]}, pluck="item_name")
	return rh.build([r for r in rows if line_kind(r) == kind], customer, wood, rh.vocabulary(names),
		work=work if kind == "work" else None, level=level)


def _wood_base(name):
	"""'Sapelli 0.6mm' -> 'Sapelli', 'Bamboo (AF) 0.6mm' -> 'Bamboo': the wood's own name, as written on bills."""
	n = re.sub(r"\s*\([^)]*\)", "", name or "")
	return re.sub(r"\s*\d+(?:\.\d+)?\s*(?:mm)?\s*$", "", n).strip()


def _wood_lists():
	"""Veneer woods with their Urdu names, for staff who read Urdu (Yaqoob). The Urdu name of a wood is an ERP
	Translation (language ur) of its English name - add one there for a new wood; without it the English shows.
	items: the bundle items {name, item_name, ur}; names: the woods without thickness {en, ur} (bill text)."""
	items = frappe.get_all("Item", filters={"disabled": 0, "has_batch_no": 1, "item_name": ["not like", "%(Old)%"],
		"name": ["not like", "ZZ%"]}, fields=["name", "item_name"], order_by="item_name asc")
	bases = sorted({_wood_base(i.item_name) for i in items} - {""})
	ur = {}
	if bases:
		ur = {t.source_text: t.translated_text for t in frappe.get_all("Translation",
			filters={"language": "ur", "source_text": ["in", bases]}, fields=["source_text", "translated_text"])}
	for i in items:
		b = _wood_base(i.item_name)
		i.ur = (ur[b] + i.item_name[len(b):]) if ur.get(b) and i.item_name.startswith(b) else ""
	return {"items": items, "names": [{"en": b, "ur": ur.get(b, "")} for b in bases]}


@frappe.whitelist()
def wood_list():
	"""The woods with Urdu names, for the wood picker (waste sale on the scan screen)."""
	_check_role()
	return _wood_lists()


def _form_sizes(sizes, customer_sheet=False):
	"""[{L, W, pcs, sL, sW}] -> sizes with SQFT (40-3 = 40 3/8 allowed). With the customer's own sheet,
	sL x sW is the sheet that came; L x W is what is made and charged."""
	if isinstance(sizes, str):
		sizes = json.loads(sizes or "[]")
	out = []
	for z in sizes or []:
		L, W, pcs = _parse_inch(z.get("L")), _parse_inch(z.get("W")), flt(z.get("pcs"))
		if not (L > 0 and W > 0 and pcs > 0):
			continue
		row = frappe._dict(L=flt(L, 4), W=flt(W, 4), pcs=pcs, sqft=flt(L * W * pcs / 144, 3), sL=0, sW=0)
		if customer_sheet:
			sL, sW = _parse_inch(z.get("sL")), _parse_inch(z.get("sW"))
			if sL > 0 and sW > 0:
				if not ((L <= sL + 0.001 and W <= sW + 0.001) or (L <= sW + 0.001 and W <= sL + 0.001)):
					frappe.throw(_("Design size {0:g} x {1:g} customer ki sheet {2:g} x {3:g} se bara hai.").format(L, W, sL, sW))
				row.sL, row.sW = flt(sL, 4), flt(sW, 4)
		out.append(row)
	return out


def _size_desc(wood, sizes, show_sqft=True):
	"""Bill / order line: the wood first, then each size on its own line (the customer's sheet under its size).
	A per-piece line (charged per piece, not per sqft) shows the sizes without their sqft."""
	parts = ["<p>{0}</p>".format(frappe.utils.escape_html(wood))]
	for z in sizes:
		parts.append("<p>{0:g} x {1:g} x {2:g} = {3:g}</p>".format(z.L, z.W, z.pcs, z.sqft) if show_sqft
			else "<p>{0:g} x {1:g} x {2:g}</p>".format(z.L, z.W, z.pcs))
		if z.sL and (abs(z.sL - z.L) > 0.001 or abs(z.sW - z.W) > 0.001):
			parts.append("<p>Customer sheet: {0:g} x {1:g}</p>".format(z.sL, z.sW))
	return '<div class="ql-editor read-mode">{0}</div>'.format("".join(parts))


def _sheet_item(mm):
	"""Sheet items are named by thickness only ('Sheet 18mm'); the company goes in the line. Made if missing."""
	mm = flt(mm, 2)
	if mm <= 0:
		frappe.throw(_("Sheet ki motai (mm) likhein."))
	name = "Sheet {0:g}mm".format(mm)
	if frappe.db.exists("Item", name):
		return name
	base = frappe.db.get_value("Item", "Sheet 16mm", ["item_group", "stock_uom"], as_dict=True) or frappe._dict(item_group="MDF Sheets", stock_uom="No's")
	company = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company")
	it = frappe.get_doc({"doctype": "Item", "item_code": name, "item_name": name, "item_group": base.item_group,
		"stock_uom": base.stock_uom, "is_stock_item": 1, "include_item_in_manufacturing": 1, "description": "MDF Sheet {0:g}mm".format(mm),
		"item_defaults": [{"company": company, "default_warehouse": "Stores - UTPL"}] if frappe.db.exists("Warehouse", "Stores - UTPL") else []})
	it.insert(ignore_permissions=True)
	return name


def _note_html(note):
	"""The Note (terms) from plain lines: one bullet per line."""
	lines = [re.sub(r"^[\s\-\u2022*]+", "", x).strip() for x in (note or "").splitlines()]
	lines = [x for x in lines if x]
	if not lines:
		return ""
	return "<ul>{0}</ul>".format("".join("<li>{0}</li>".format(frappe.utils.escape_html(x)) for x in lines))


def _project_rows(d, delivery, old_rows=None):
	"""Sales Order rows from the project form's lines, the total and the discount (checked). old_rows: {name: row} of
	the order being edited - a line that keeps its row (so_item) keeps its text when it has no sizes."""
	items, waste_need = [], 0
	old_rows = old_rows or {}
	for ln in d.lines or []:
		ln = frappe._dict(ln)
		rate = flt(ln.rate)
		kind = ln.kind
		old = old_rows.get(ln.so_item) if ln.so_item else None
		if ln.so_item and not old:
			frappe.throw(_("Ye line is order ki nahi."))
		if kind == "work":
			item = ln.item_code
			if not item or not frappe.db.get_value("Item", item, "default_bom"):
				frappe.throw(_("Kaam ki qisam chunein (jaise Face Making + Pressing)."))
			wood = (ln.wood or "").strip()
			if not wood:
				frappe.throw(_("Har kaam ki lakdi likhein (jaise Walnut Burl)."))
			sizes = _form_sizes(ln.sizes, cint(ln.customer_sheet))
			per_piece = cint(ln.per_piece)
			if sizes:
				qty, desc = flt(sum(z.sqft for z in sizes), 3), _size_desc(wood, sizes, show_sqft=not per_piece)
			elif old and flt(ln.sqft) > 0:
				qty, desc = flt(ln.sqft, 3), old.description
			else:
				frappe.throw(_("{0}: size likhein (L x W x pieces).").format(wood))
			wh = FG_WAREHOUSE
			if per_piece:
				# charged per piece / set: the bill shows No's; qty x conversion stays the SQFT made
				sqft = qty
				qty = flt(ln.pqty, 3) or flt(sum(z.pcs for z in sizes), 3)
				if qty <= 0:
					frappe.throw(_("{0}: kitne piece / set ka bill banega, likhein.").format(wood))
		elif kind == "sheet":
			item = _sheet_item(ln.mm)
			wood = "{0} {1:g}mm MDF Sheet".format((ln.company or SHEET_COMPANY).strip(), flt(ln.mm, 2))
			qty, desc, wh = flt(ln.qty, 3), '<div class="ql-editor read-mode"><p>{0}</p></div>'.format(frappe.utils.escape_html(wood)), FG_WAREHOUSE
		elif kind == "veneer":
			sizes = _form_sizes(ln.sizes)
			if cint(ln.waste):
				item, wood, wh = WASTE_ITEM, (ln.wood or "").strip(), WASTE_WAREHOUSE
				if not wood:
					frappe.throw(_("Waste wale veneer ki lakdi likhein (bill par yehi aayega)."))
			else:
				item = ln.item_code
				if not item or not frappe.get_cached_value("Item", item, "has_batch_no"):
					frappe.throw(_("Veneer ki lakdi chunein."))
				wood, wh = _wood(frappe.get_cached_value("Item", item, "item_name") or item), VENEER_WAREHOUSE
			qty = flt(sum(z.sqft for z in sizes), 3) if sizes else flt(ln.sqft, 3)
			desc = _size_desc(wood, sizes) if sizes else (old.description if old else
				'<div class="ql-editor read-mode"><p>{0}</p></div>'.format(frappe.utils.escape_html(wood)))
			if item == WASTE_ITEM:
				waste_need += qty
		elif kind == "other" and old:
			# a row made outside the scan form: only its qty and rate change here
			item, wood, wh = old.item_code, (_lines_text(old.description) or [old.item_code])[0], old.warehouse
			qty, desc = flt(ln.qty, 3), old.description
		else:
			continue
		if old and old.item_code != item:
			frappe.throw(_("{0}: purani line ki cheez ({1}) nahi badal sakti; line hata kar nayi daalein.").format(wood, old.item_code))
		if qty <= 0:
			frappe.throw(_("{0}: qty / size likhein.").format(wood))
		if rate <= 0:
			frappe.throw(_("{0}: rate likhein.").format(wood))
		uom = old.uom if old else frappe.get_cached_value("Item", item, "stock_uom")
		cf = flt(old.conversion_factor) if old else 1
		if kind == "work":
			if cint(ln.per_piece):
				uom, cf = PIECE_UOM, flt(sqft / qty, 6) if sqft > 0 else 1
			elif uom == PIECE_UOM:
				uom, cf = frappe.get_cached_value("Item", item, "stock_uom"), 1  # back from per piece to per sqft
		row = {"item_code": item, "qty": qty, "uom": uom, "conversion_factor": cf, "rate": rate, "price_list_rate": rate,
			"discount_percentage": 0, "description": desc, "warehouse": wh, "delivery_date": delivery, "so_item": ln.so_item or None}
		if kind == "work":
			row["design"] = {"level": ln.design_level if ln.design_level in DESIGN_LEVELS else "", "new": ln.design_new or None,
				"clear": cint(ln.design_clear)}
		if item == WASTE_ITEM:
			row["item_name"] = wood  # the bill shows the wood only, never that it is waste
		if frappe.db.exists("Cost Center", VENEER_CC):
			row["cost_center"] = VENEER_CC
		items.append(row)
	if not items:
		frappe.throw(_("Kam az kam ek kaam / sheet / veneer likhein."))
	if waste_need and waste_need > _waste_available() + 0.01:
		frappe.throw(_("Waste stock mein sirf {0} sqft hai (jo kisi aur kaam ke liye nahi rakha). {1} sqft likha.").format(
			frappe.format(_waste_available()), frappe.format(waste_need)))
	total = flt(sum(flt(r["qty"]) * flt(r["rate"]) for r in items), 2)
	discount = flt(d.discount, 2)
	if discount < 0 or discount >= total:
		frappe.throw(_("Discount 0 se zyada aur total ({0}) se kam hona chahiye.").format(frappe.format(total)))
	return items, total, discount


DESIGN_LEVELS = ("Asaan", "Darmiyana", "Mushkil")


def _set_design(doctype, row, parent_doctype, parent, design):
	"""Write a line's design level and picture. design = {level, new (data URL), clear}."""
	if not frappe.get_meta(doctype).has_field("custom_design_level"):
		return
	val = {"custom_design_level": design.get("level") or ""}
	if design.get("new"):
		if not str(design["new"]).startswith("data:image/"):
			frappe.throw(_("Design ki sirf tasveer lagti hai."))
		val["custom_design_image"] = _save_picture(design["new"], None, parent_doctype, parent)
	elif design.get("clear"):
		val["custom_design_image"] = ""
	frappe.db.set_value(doctype, row, val, update_modified=False)


@frappe.whitelist()
def set_design(row, level=None, image=None):
	"""Design level / picture for an old bill line, from the past-rates list. Kept on its Sales Order line when it has one."""
	_check_role()
	if not _is_manager():
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	it = frappe.db.get_value("Sales Invoice Item", row, ["name", "parent", "so_detail", "sales_order"], as_dict=True)
	if not it:
		frappe.throw(_("Ye line nahi mili."))
	design = {"level": level if level in DESIGN_LEVELS else "", "new": image or None}
	if it.so_detail and frappe.db.exists("Sales Order Item", it.so_detail):
		_set_design("Sales Order Item", it.so_detail, "Sales Order", it.sales_order, design)
	else:
		_set_design("Sales Invoice Item", it.name, "Sales Invoice", it.parent, design)
	return 1


def _project_bill(so, project, terms, discount, posting_date=None, amended_from=None, links=None):
	"""The project's bill from its Sales Order (full amount, discount shown on it). Submitted at once for the owner or a
	manager - then `links` (payments / discounts of a cancelled bill) go on it; anyone else's stays a draft."""
	from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

	on = posting_date or nowdate()
	si = make_sales_invoice(so.name)
	si.posting_date = on
	si.set_posting_time = 1
	si.due_date = on
	si.set("payment_schedule", [])
	si.update_stock = 0
	si.project = project
	si.terms = terms
	si.apply_discount_on = "Grand Total"
	si.discount_amount = discount
	if amended_from:
		si.amended_from = amended_from
	if si.meta.has_field("cost_center") and frappe.db.exists("Cost Center", VENEER_CC):
		si.cost_center = VENEER_CC
	si.flags.ignore_permissions = True
	si.insert()
	if _is_manager():
		si.submit()
		if links:
			_relink(si, links)
			si.reload()
	return si


def _project_name(customer_name, title, date, exclude=None):
	"""'Khalid Mehmood - Bed Back (28/12/2026)'. A project's name must be its own: a second one of the same customer on the
	same day (and with the same work name) gets a number, 'Khalid Mehmood - 2 (28/12/2026)'."""
	base = customer_name + (" - " + title.strip() if (title or "").strip() else "")
	for n in range(1, 100):
		tail = "{0} ({1})".format("" if n == 1 else (" {0}" if base != customer_name else " - {0}").format(n), date)
		name = base[:140 - len(tail)] + tail  # the number and date always fit
		hit = frappe.db.get_value("Project", {"project_name": name}, "name")
		if not hit or hit == exclude:
			return name
	return name


def _received_json(d):
	"""The material rows of the 'only material came' form, checked, as the project's stored text."""
	rows = []
	for z in d.rows or []:
		z = frappe._dict(z)
		L, W, pcs, what = _parse_inch(z.L), _parse_inch(z.W), flt(z.pcs), (z.what or "").strip()[:80]
		if not (what or L or W):
			continue
		if not (L > 0 and W > 0 and pcs > 0):
			frappe.throw(_("{0}: size aur kitne piece, dono likhein.").format(what or _("Maal")))
		rows.append({"what": what, "L": flt(L, 4), "W": flt(W, 4), "pcs": pcs})
	if not rows:
		frappe.throw(_("Kam az kam ek size likhein."))
	return json.dumps({"rows": rows, "note": (d.note or "").strip()[:500], "by": _user_label(frappe.session.user)}, ensure_ascii=False)


def _intake_check(project):
	"""An open project that only has the customer's material on it so far."""
	p = frappe.get_doc("Project", project)
	if p.status != "Open" or not _received(project):
		frappe.throw(_("Project {0} mein maal wali entry khuli nahi hai; page dobara kholein.").format(project))
	if frappe.db.exists("Sales Order", {"project": project, "docstatus": ["<", 2]}):
		frappe.throw(_("Project {0} ka order pehle ban chuka hai; page dobara kholein.").format(project))
	return p


@frappe.whitelist()
def save_intake(data, project=None):
	"""The customer left his sheets / pieces: a project with only his name and the sizes, no order and no bill. Wood, design
	and rate are written later (create_project with this project). With project: correct what was written."""
	_check_role()
	d = frappe._dict(json.loads(data) if isinstance(data, str) else (data or {}))
	if not frappe.get_meta("Project").has_field("custom_received"):
		frappe.throw(_("ERP mein 'custom_received' field nahi bani."))
	rec = _received_json(d)
	if project:
		p = _intake_check(project)
	else:
		if not d.customer or not frappe.db.exists("Customer", d.customer):
			frappe.throw(_("Customer chunein."))
		p = frappe.get_doc({"doctype": "Project", "customer": d.customer, "status": "Open", "expected_start_date": nowdate(),
			"company": frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company")})
	cname = frappe.db.get_value("Customer", p.customer, "customer_name") or p.customer
	p.project_name = _project_name(cname, d.title, frappe.utils.formatdate(p.expected_start_date or nowdate(), "dd/MM/yyyy"), exclude=project)
	p.custom_received = rec
	p.flags.ignore_permissions = True
	p.save()
	if not project and not _is_owner():
		_notify_owners(_("{0} ne {1} ka maal likha ({2}): design aur rate baqi hai").format(
			_user_label(frappe.session.user), cname, p.name), "Project", p.name)
	return {"project": p.name, "project_name": p.project_name}


@frappe.whitelist()
def drop_intake(project):
	"""The customer took his material back: the project is cancelled, nothing is deleted. Owner / manager."""
	_check_role()
	if not _is_manager():
		frappe.throw(_("Ye sirf owner ya manager kar sakta hai."), frappe.PermissionError)
	p = _intake_check(project)
	p.status = "Cancelled"
	p.flags.ignore_permissions = True
	p.save()
	p.add_comment("Info", "[Veneer Scan] " + _("Customer ka maal wapis / kaam nahi hua: project band kiya."))
	return {"project": p.name}


@frappe.whitelist()
def create_project(data, project=None):
	"""New project from scan: Project + Sales Order (submitted) + its bill. data = {customer, title, lines, discount, note}.
	lines: {kind: work, item_code, wood, customer_sheet, sizes: [{L, W, pcs, sL, sW}], rate}
	       {kind: sheet, mm, company, qty, rate}
	       {kind: veneer, item_code | waste + wood, sizes: [{L, W, pcs}] or sqft, rate}
	The owner's / a manager's bill is submitted at once (full amount, discount shown on it); anyone else's stays a draft.
	project: a project that so far has only the customer's material (save_intake); the order goes on it."""
	_check_role()
	d = frappe._dict(json.loads(data) if isinstance(data, str) else (data or {}))
	proj = _intake_check(project) if project else None
	customer = proj.customer if proj else d.customer
	if not customer or not frappe.db.exists("Customer", customer):
		frappe.throw(_("Customer chunein."))
	company = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company")
	today = nowdate()
	delivery = frappe.utils.add_days(today, PROJECT_DAYS)
	items, total, discount = _project_rows(d, delivery)
	terms = _note_html(d.note)
	if not terms:
		frappe.throw(_("Note likhna zaroori hai."))
	title = (d.title or "").strip()
	cname = frappe.db.get_value("Customer", customer, "customer_name") or customer
	pname = _project_name(cname, title, frappe.utils.formatdate(proj and proj.expected_start_date or today, "dd/MM/yyyy"), exclude=project)

	if proj:
		proj.project_name = pname
	else:
		proj = frappe.get_doc({"doctype": "Project", "project_name": pname, "customer": customer, "company": company,
			"status": "Open", "expected_start_date": today})
	proj.flags.ignore_permissions = True
	proj.save()

	so = frappe.new_doc("Sales Order")
	so.update({"customer": customer, "company": company, "transaction_date": today, "delivery_date": delivery,
		"project": proj.name, "order_type": "Sales", "ignore_pricing_rule": 1, "terms": terms})
	if so.meta.has_field("cost_center") and frappe.db.exists("Cost Center", VENEER_CC):
		so.cost_center = VENEER_CC
	designs = []
	for r in items:
		r.pop("so_item", None)
		designs.append(r.pop("design", None))
		so.append("items", r)
	if discount:
		so.apply_discount_on = "Grand Total"
		so.discount_amount = discount
	so.flags.ignore_permissions = True
	so.insert()
	so.submit()
	for row, design in zip(so.items, designs):
		if design:
			_set_design("Sales Order Item", row.name, "Sales Order", so.name, design)

	si = _project_bill(so, proj.name, terms, discount)
	submitted = si.docstatus
	amount = flt(si.rounded_total or si.grand_total)
	if not _is_owner():
		_notify_owners(_("{0} ne naya project banaya: {1} ({2}), Rs {3}{4}").format(
			_user_label(frappe.session.user), proj.name, cname, frappe.utils.fmt_money(amount, precision=0),
			"" if submitted else " - " + _("bill draft hai, aap submit karein")), "Project", proj.name)
	return {"project": proj.name, "project_name": proj.project_name, "sales_order": so.name, "invoice": si.name,
		"submitted": submitted, "total": amount, "discount": discount, "customer": customer, "customer_name": cname}


# ---------------------------------------------------------------- edit a project (owner / manager; others while the bill is a draft)

_SHEET_LINE = re.compile(r"^\s*Customer sheet:\s*([\d.]+)\s*x\s*([\d.]+)", re.I)
_PNAME = re.compile(r"^(.*?)(?: - (.*))? \((\d{1,2}/\d{1,2}/\d{4})\)$")


def _project_bills(so_name, project):
	names = set(frappe.get_all("Sales Invoice Item", filters={"sales_order": so_name, "docstatus": ["<", 2]}, pluck="parent"))
	names |= set(frappe.get_all("Sales Invoice", filters={"project": project, "docstatus": ["<", 2]}, pluck="name"))
	if not names:
		return []
	return frappe.get_all("Sales Invoice", filters={"name": ["in", list(names)], "docstatus": ["<", 2], "is_return": 0},
		fields=["name", "docstatus", "posting_date"], order_by="posting_date asc, creation asc")


def _project_edit_check(project):
	"""The project, its one open Sales Order and its bills - if the person may edit it."""
	p = frappe.get_doc("Project", project)
	if p.status != "Open":
		frappe.throw(_("Project {0} {1} hai; isay edit nahi kar sakte.").format(project, _(p.status)))
	sos = _project_sos(project)
	if len(sos) != 1:
		frappe.throw(_("Is project ke {0} orders hain; isay desk se badlein.").format(len(sos)))
	so = frappe.get_doc("Sales Order", sos[0].name)
	bills = _project_bills(so.name, project)
	if bills and frappe.db.exists("Sales Invoice", {"is_return": 1, "docstatus": ["<", 2], "return_against": ["in", [b.name for b in bills]]}):
		frappe.throw(_("Is project ke bill ka return bana hua hai; isay desk se badlein."))
	if any(b.docstatus == 1 for b in bills) and not _is_manager():
		frappe.throw(_("Bill submit ho chuka hai; ab sirf owner ya manager project badal sakte hain."), frappe.PermissionError)
	return p, so, bills


def _parse_sizes(txt):
	"""Size lines written by the project form back into form rows; (sizes, customer sheet?, understood?)."""
	sizes, cs = [], 0
	for t in txt:
		m = _SIZE_LINE.match(t)
		if m:
			sizes.append({"L": _inch_text(m.group(1)), "W": _inch_text(m.group(2)), "pcs": m.group(3), "sL": "", "sW": "", "sqft": flt(m.group(4), 3)})
			continue
		m = _SIZE_LINE_NOSQFT.match(t)
		if m:
			sizes.append({"L": _inch_text(m.group(1)), "W": _inch_text(m.group(2)), "pcs": m.group(3), "sL": "", "sW": "",
				"sqft": flt(flt(m.group(1)) * flt(m.group(2)) * flt(m.group(3)) / 144, 3)})
			continue
		m = _SHEET_LINE.match(t)
		if m and sizes:
			sizes[-1]["sL"], sizes[-1]["sW"], cs = _inch_text(m.group(1)), _inch_text(m.group(2)), 1
			continue
		return [], 0, False
	if cs:
		for z in sizes:
			if not z["sL"]:
				z["sL"], z["sW"] = z["L"], z["W"]
			z["touched"] = 1
	return sizes, cs, bool(sizes)


@frappe.whitelist()
def project_edit_data(project):
	"""The project's order as the project form's lines, to edit it."""
	_check_role()
	p, so, bills = _project_edit_check(project)
	lines = []
	for it in so.items:
		txt = _lines_text(it.description)
		wos = frappe.get_all("Work Order", filters={"sales_order_item": it.name, "docstatus": ["<", 2]}, fields=["name", "docstatus"])
		vkind = None if frappe.get_cached_value("Item", it.item_code, "default_bom") else _veneer_kind(it.item_code)
		vdn = _veneer_draft_dn(it.name) if vkind == "bundle" else None
		ln = {"so_item": it.name, "rate": flt(it.rate), "delivered": flt(it.delivered_qty),
			"work_started": any(w.docstatus == 1 for w in wos),
			"locked": flt(it.delivered_qty) > 0 or any(w.docstatus == 1 for w in wos), "has_scan": bool(wos or vdn)}
		m = re.fullmatch(r"Sheet (\d+(?:\.\d+)?)mm", it.item_code or "")
		if frappe.get_cached_value("Item", it.item_code, "default_bom") and frappe.get_cached_value("Item", it.item_code, "stock_uom") == "SQFT":
			sizes, cs, ok = _parse_sizes(txt[1:])
			ln.update(kind="work", item_code=it.item_code, wood=txt[0] if txt else "", customer_sheet=cs,
				design_level=it.get("custom_design_level") or "", design_pic=it.get("custom_design_image") or "")
			if it.uom == PIECE_UOM:
				# per piece: the sizes are only the line's text, the bill qty is the pieces / sets
				ln.update(per_piece=1, pqty=flt(it.qty, 3))
				if ok:
					ln["sizes"] = sizes
				else:
					ln.update(sizes=[], sqft=flt(it.stock_qty, 3), sqft_mode=1, text=txt)
			elif ok and abs(sum(z["sqft"] for z in sizes) - flt(it.qty)) < 0.01:
				ln["sizes"] = sizes
			else:
				ln.update(sizes=[], sqft=flt(it.qty, 3), sqft_mode=1, text=txt)
		elif m:
			c = re.match(r"^(.*?)\s*\d+(?:\.\d+)?\s*mm", txt[0], re.I) if txt else None
			ln.update(kind="sheet", mm=m.group(1), company=(c.group(1).strip() if c and c.group(1).strip() else SHEET_COMPANY), qty=flt(it.qty, 3))
		elif vkind:
			sizes, _cs, ok = _parse_sizes(txt[1:])
			ln.update(kind="veneer", waste=1 if vkind == "waste" else 0, item_code="" if vkind == "waste" else it.item_code,
				wood=(it.item_name or (txt[0] if txt else "")) if vkind == "waste" else "")
			if ok and abs(sum(z["sqft"] for z in sizes) - flt(it.qty)) < 0.01:
				ln["sizes"] = [dict(z, sL="", sW="") for z in sizes]
			else:
				ln.update(sizes=[], sqft=flt(it.qty, 3), sqft_mode=1, text=txt)
		else:
			ln.update(kind="other", item_code=it.item_code, text=txt or [it.item_code], qty=flt(it.qty, 3))
		lines.append(ln)
	m = _PNAME.match(p.project_name or "")
	return {"project": p.name, "project_name": p.project_name, "title": (m.group(2) or "") if m else "",
		"customer": {"name": so.customer, "customer_name": so.customer_name, "customer_ur": _cust_ur(so.customer)},
		"discount": flt(so.discount_amount), "note": "\n".join(_lines_text(so.terms)), "lines": lines,
		"bills": [{"name": b.name, "docstatus": b.docstatus} for b in bills], "sales_order": so.name}


@frappe.whitelist()
def update_project(project, data):
	"""Save an edited project: the Sales Order's rows, discount and Note change (rows already delivered or whose work
	has started keep at least that much); the bill is made again - a draft is replaced, a submitted one is cancelled
	and a new one (same date, number -1) takes its payments and discounts."""
	_check_role()
	p, so, bills = _project_edit_check(project)
	d = frappe._dict(json.loads(data) if isinstance(data, str) else (data or {}))
	old_rows = {r.name: r for r in so.items}
	items, total, discount = _project_rows(d, so.delivery_date, old_rows)
	terms = _note_html(d.note)
	if not terms:
		frappe.throw(_("Note likhna zaroori hai."))
	kept = {r["so_item"] for r in items if r["so_item"]}
	for r in items:
		o = old_rows.get(r["so_item"]) if r["so_item"] else None
		if o and abs(flt(r["qty"]) - flt(o.qty)) > 0.0005 and frappe.db.exists("Work Order", {"sales_order_item": o.name, "docstatus": 1}):
			frappe.throw(_("{0}: is ka kaam (Work Order) shuru ho chuka; is ki qty nahi badal sakti (rate badal sakta hai).").format(
				(_lines_text(o.description) or [o.item_code])[0]))
	for name, o in old_rows.items():
		if name in kept:
			continue
		label = (_lines_text(o.description) or [o.item_code])[0]
		if flt(o.delivered_qty) > 0:
			frappe.throw(_("{0}: deliver ho chuki line hata nahi sakte.").format(label))
		for w in frappe.get_all("Work Order", filters={"sales_order_item": name, "docstatus": ["<", 2]}, fields=["name", "docstatus"]):
			if w.docstatus == 1 or frappe.db.exists("Work Order Bundle", {"parent": w.name, "parenttype": "Work Order"}):
				frappe.throw(_("{0}: is line par veneer scan / kaam ho chuka ({1}); isay hata nahi sakte.").format(label, w.name))
			frappe.delete_doc("Work Order", w.name, ignore_permissions=True)
		vdn = _veneer_draft_dn(name)
		if vdn:
			frappe.delete_doc("Delivery Note", vdn, ignore_permissions=True)  # the line goes, its scanned veneer is free again
	# the bill is made again: payments and discounts on a submitted one are kept to go on the new one
	links, submitted = [], [b for b in bills if b.docstatus == 1]
	for b in submitted:
		links += _bill_links(b.name)
	for b in bills:
		if b.docstatus == 1:
			doc = frappe.get_doc("Sales Invoice", b.name)
			doc.flags.ignore_permissions = True
			doc.cancel()
		else:
			frappe.delete_doc("Sales Invoice", b.name, ignore_permissions=True)
	from erpnext.controllers.accounts_controller import update_child_qty_rate

	trans = [{"docname": r["so_item"], "item_code": r["item_code"], "qty": r["qty"], "rate": r["rate"], "uom": r["uom"],
		"conversion_factor": r["conversion_factor"], "delivery_date": str(r["delivery_date"]), "description": r["description"],
		"idx": i} for i, r in enumerate(items, 1)]
	prev = frappe.flags.ignore_permissions
	frappe.flags.ignore_permissions = True
	try:
		update_child_qty_rate("Sales Order", json.dumps(trans), so.name)
	finally:
		frappe.flags.ignore_permissions = prev
	so = frappe.get_doc("Sales Order", so.name)
	# new rows: the right warehouse, and a waste row shows only its wood
	want = {r["description"]: r for r in items}
	for row in so.items:
		r = want.get(row.description)
		if not r or r["so_item"]:
			continue
		if row.warehouse != r["warehouse"]:
			row.warehouse = r["warehouse"]
		if r.get("item_name") and row.item_name != r["item_name"]:
			row.item_name = r["item_name"]
	so.terms = terms
	so.apply_discount_on = "Grand Total"
	so.discount_amount = discount
	so.flags.ignore_validate_update_after_submit = True
	so.flags.ignore_permissions = True
	so.calculate_taxes_and_totals()
	so.save()
	by_row = {r["so_item"]: r for r in items if r["so_item"]}
	for row in so.items:
		r = by_row.get(row.name) or want.get(row.description)
		if r and r.get("design"):
			_set_design("Sales Order Item", row.name, "Sales Order", so.name, r["design"])
	# a draft Work Order follows its line's new qty
	for r in items:
		o = old_rows.get(r["so_item"]) if r["so_item"] else None
		new_stock = flt(r["qty"]) * (flt(r["conversion_factor"]) or 1)
		if not o or abs(new_stock - flt(o.qty) * (flt(o.conversion_factor) or 1)) <= 0.0005:
			continue
		for w in frappe.get_all("Work Order", filters={"sales_order_item": o.name, "docstatus": 0}, pluck="name"):
			wo = frappe.get_doc("Work Order", w)
			wo.qty = new_stock
			wo.flags.ignore_permissions = True
			wo.save()
	title = (d.title or "").strip()
	m = _PNAME.match(p.project_name or "")
	if m:
		pname = _project_name(m.group(1), title, m.group(3), exclude=p.name)
		if pname != p.project_name:
			frappe.db.set_value("Project", p.name, "project_name", pname)
	si = _project_bill(so, p.name, terms, discount, posting_date=submitted[0].posting_date if submitted else None,
		amended_from=submitted[0].name if len(submitted) == 1 else None, links=links)
	amount = flt(si.rounded_total or si.grand_total)
	if not _is_owner():
		_notify_owners(_("{0} ne project badla: {1} ({2}), naya bill {3} Rs {4}").format(
			_user_label(frappe.session.user), p.name, so.customer_name, si.name, frappe.utils.fmt_money(amount, precision=0)),
			"Project", p.name)
	return {"project": p.name, "project_name": frappe.db.get_value("Project", p.name, "project_name"), "sales_order": so.name,
		"invoice": si.name, "submitted": si.docstatus, "total": amount, "discount": discount, "customer": so.customer,
		"customer_name": so.customer_name, "edited": 1, "outstanding": flt(si.outstanding_amount) if si.docstatus == 1 else amount,
		"old_bills": [b.name for b in bills]}


# ---------------------------------------------------------------- finish a job, return waste, deliver

WASTE_ITEM = "Waste-Veneer"
WASTE_WAREHOUSE = "Veneer Department - UTPL"


def _parse_inch(v):
	"""Sizes as they write them: a point is a plain decimal (1.5 = one and a half inch = 1 inch 4 sutar); sutar (eighths)
	only with a dash: 40-3 = 40 3/8. A number (not text) stays as it is."""
	if isinstance(v, (int, float)):
		return flt(v)
	txt = str(v if v is not None else "").strip()
	m = re.fullmatch(r"(\d+)-([0-7])", txt)
	return flt(m.group(1)) + flt(m.group(2)) / 8 if m else flt(txt)


def _inch_text(v):
	"""A saved size (decimal inches) as the text a form shows: 14.5 -> '14.5', 45.0 -> '45'."""
	return "{0:.4f}".format(flt(v, 4)).rstrip("0").rstrip(".")


def _waste_back(waste):
	"""Waste coming back after a job: [{item_code, bundle_id, L, W, pieces}] -> rows with sqft."""
	if isinstance(waste, str):
		waste = json.loads(waste or "[]")
	lines = []
	for w in waste or []:
		L, W, pcs = _parse_inch(w.get("L")), _parse_inch(w.get("W")), flt(w.get("pieces"))
		if L <= 0 or W <= 0 or pcs <= 0:
			continue
		lines.append(frappe._dict(item_code=w.get("item_code"), bundle_id=w.get("bundle_id"), L=L, W=W, pieces=pcs,
			sqft=flt(L * W * pcs / 144, 3), share=1))
	return lines


@frappe.whitelist()
def complete_job(work_order, waste=None):
	"""Submit the Work Order, transfer its bundles and finish it. `waste` = [{item_code, bundle_id, L, W, pieces}]
	comes back into stock as Waste-Veneer (SQFT) in the Veneer Department, valued at the bundles' average rate."""
	_check_role()
	return _finish_wo(work_order, _waste_back(waste))


def _finish_wo(work_order, lines):
	wo = frappe.get_doc("Work Order", work_order)
	if wo.docstatus == 2 or wo.status in ("Completed", "Stopped", "Closed", "Cancelled"):
		frappe.throw(_("Work Order {0} pehle hi {1} hai.").format(wo.name, wo.status))
	if not wo.get("custom_bundles"):
		frappe.throw(_("Is Work Order mein koi bundle scan nahi hua."))
	waste_sqft = flt(sum(x.sqft for x in lines), 3)
	used = flt(sum(flt(b.sqft) for b in wo.custom_bundles), 3)
	if waste_sqft >= used:
		frappe.throw(_("Waste ({0} sqft) bundles ke veneer ({1} sqft) se zyada nahi ho sakta.").format(waste_sqft, used))

	from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry

	out = {"work_order": wo.name}
	if wo.docstatus == 0:
		wo.submit()
	wo.reload()
	if not wo.skip_transfer and flt(wo.material_transferred_for_manufacturing) < flt(wo.qty):
		tr = frappe.get_doc(make_stock_entry(wo.name, "Material Transfer for Manufacture",
			flt(wo.qty) - flt(wo.material_transferred_for_manufacturing)))
		tr.insert()
		tr.submit()
		out["transfer"] = tr.name
	wo.reload()
	mf = frappe.get_doc(make_stock_entry(wo.name, "Manufacture", flt(wo.qty) - flt(wo.produced_qty)))
	mf.insert()  # the "Stock Entry - Work Order Bundles" script puts the scanned bundles in the veneer rows
	if lines:
		raw = [d for d in mf.items if d.s_warehouse and not d.is_finished_item and not d.get("secondary_item_type")]
		qty = sum(flt(d.transfer_qty) for d in raw)
		rate = flt(sum(flt(d.basic_amount) for d in raw) / qty, 4) if qty else 0
		wood = {b.bundle_id: _wood(frappe.db.get_value("Item", b.item_code, "item_name") or b.item_code) for b in wo.custom_bundles if b.bundle_id}
		parts = ["{0} {1:g} x {2:g} x {3:g}{4}".format(wood.get(x.bundle_id) or _wood(x.item_code or ""), x.L, x.W, x.pieces,
			"" if flt(x.share) >= 0.999 else " ({0:g}%)".format(flt(x.share * 100, 1))) for x in lines]
		note = "Waste from {0}{1}: {2}".format(wo.name, " (" + wo.project + ")" if wo.project else "", "; ".join(parts))
		mf.append("items", {
			"item_code": WASTE_ITEM,
			"qty": waste_sqft,
			"transfer_qty": waste_sqft,
			"uom": frappe.db.get_value("Item", WASTE_ITEM, "stock_uom") or "SQFT",
			"stock_uom": frappe.db.get_value("Item", WASTE_ITEM, "stock_uom") or "SQFT",
			"conversion_factor": 1,
			"t_warehouse": WASTE_WAREHOUSE,
			# v16: a scrap output is a secondary item; "Manual" keeps our rate and takes its value
			# out of the finished good's cost
			"secondary_item_type": "Scrap",
			"valuation_type": "Manual",
			"set_basic_rate_manually": 1,
			"basic_rate": rate,
			"allow_zero_valuation_rate": 0 if rate else 1,
			"description": note,
		})
		mf.remarks = note
		mf.save()
	mf.submit()
	out["manufacture"] = mf.name
	out["waste_sqft"] = waste_sqft
	out["used_sqft"] = used
	return out


def _pool_lines(project):
	"""Project lines that take veneer from a shared pool: they need a Work Order (BOM), their Sales Order is open
	and none of their Work Orders is submitted yet."""
	out = []
	for so in _project_sos(project):
		if so.status == "Completed":
			continue
		for it in frappe.get_all("Sales Order Item", filters={"parent": so.name, "parenttype": "Sales Order"},
				fields=["name", "item_code", "stock_qty", "bom_no"], order_by="idx asc"):
			if not (it.bom_no or frappe.db.get_value("Item", it.item_code, "default_bom")):
				continue
			if frappe.db.exists("Work Order", {"sales_order_item": it.name, "docstatus": 1}):
				continue
			out.append(frappe._dict(so=so.name, so_item=it.name, item_code=it.item_code, weight=flt(it.stock_qty),
				wo=frappe.db.get_value("Work Order", {"sales_order_item": it.name, "docstatus": 0}, "name")))
	return [x for x in out if x.weight > 0]


@frappe.whitelist()
def complete_project_job(project, waste=None):
	"""The whole project's veneer was scanned once (bundles and waste). Make a Work Order for every line that needs
	one, share the veneer - and the waste that comes back - between them by each line's SQFT, then finish them all."""
	_check_role()
	lines = _pool_lines(project)
	if len(lines) < 1:
		frappe.throw(_("Is project mein koi kaam (Work Order wali line) baqi nahi."))
	pool = []
	for x in lines:
		if x.wo:
			pool += frappe.get_all("Work Order Bundle", filters={"parent": x.wo, "parenttype": "Work Order"},
				fields=["item_code", "bundle_id", "bundle_no", "size", "pieces", "sqft", "warehouse"], order_by="idx asc")
	if not pool:
		frappe.throw(_("Is project mein abhi koi veneer add nahi hua. Pehle 'Maal add' karein."))
	from erpnext.selling.doctype.sales_order.sales_order import get_work_order_items, make_work_orders

	for x in lines:
		if not x.wo:
			so = frappe.get_doc("Sales Order", x.so)
			items = [i for i in get_work_order_items(so.name) if i.get("sales_order_item") == x.so_item]
			if not items:
				frappe.throw(_("{0} ka Work Order nahi ban sakta (BOM nahi, ya qty pehle hi poori).").format(x.item_code))
			x.wo = make_work_orders(json.dumps({"items": items}), so.name, so.company, so.project)[0]
	total = sum(x.weight for x in lines)
	for x in lines:
		x.share = x.weight / total
	# share every pool row by SQFT; the last line takes the remainder so nothing is lost to rounding
	for k, x in enumerate(lines):
		wo = frappe.get_doc("Work Order", x.wo)
		wo.set("custom_bundles", [])
		for r in pool:
			if k == len(lines) - 1:
				sq = flt(flt(r.sqft) - sum(flt(flt(r.sqft) * y.share, 3) for y in lines[:-1]), 3)
				pc = flt(flt(r.pieces) - sum(flt(flt(r.pieces) * y.share, 3) for y in lines[:-1]), 3)
			else:
				sq, pc = flt(flt(r.sqft) * x.share, 3), flt(flt(r.pieces) * x.share, 3)
			if sq <= 0:
				continue
			wo.append("custom_bundles", {"item_code": r.item_code, "bundle_id": r.bundle_id, "bundle_no": r.bundle_no,
				"size": r.size, "pieces": pc, "sqft": sq, "warehouse": r.warehouse})
		_set_required(wo)
		wo.save()
	back = _waste_back(waste)
	done = []
	for x in lines:
		mine = [frappe._dict(w, sqft=flt(w.sqft * x.share, 3), share=x.share) for w in back]
		done.append(_finish_wo(x.wo, mine))
	return {"work_orders": [d["work_order"] for d in done], "used_sqft": flt(sum(d["used_sqft"] for d in done), 3),
		"waste_sqft": flt(sum(d["waste_sqft"] for d in done), 3), "project": project,
		"shares": [{"work_order": x.wo, "item_code": x.item_code, "share": flt(x.share * 100, 1)} for x in lines]}


@frappe.whitelist()
def deliver(sales_order, so_items=None):
	"""Delivery Note for the chosen lines (Sales Order Item names) of a Sales Order, submitted."""
	_check_role()
	from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

	chosen = json.loads(so_items) if isinstance(so_items, str) else so_items
	project = frappe.db.get_value("Sales Order", sales_order, "project")
	if project and not _is_owner() and _delivery_gate(project, _project_due(project)) not in ("ok", "approved"):
		frappe.throw(_("Is project ke paise baqi hain. Deliver karne ke liye owner ki ijazat chahiye."), title=_("Ijazat chahiye"))
	dn = make_delivery_note(sales_order)
	if chosen is not None:
		dn.set("items", [d for d in dn.items if d.so_detail in set(chosen)])
	if not dn.items:
		frappe.throw(_("Deliver karne ke liye koi line nahi bachi."))
	if any(_veneer_kind(d.item_code) == "bundle" for d in dn.items):
		frappe.throw(_("Veneer wali line Projects se 'Veneer do (scan)' kar ke deliver karein."))
	_fix_dn_warehouses(dn)
	dn.insert()
	dn.submit()
	return {"doctype": "Delivery Note", "name": dn.name}


def _project_problems(project):
	"""What still stands between a project and Completed: delivery, bill, open jobs, money due."""
	sos = frappe.get_all("Sales Order", filters={"project": project, "docstatus": 1, "status": ["!=", "Closed"]},
		fields=["name", "per_delivered", "per_billed"])
	problems = []
	left = [s.name for s in sos if not _so_delivered(s)]
	if left:
		problems.append(_("Abhi deliver nahi hua: {0}").format(", ".join(left)))
	unbilled = [s.name for s in sos if flt(s.per_billed) < 99.99]
	if unbilled:
		problems.append(_("Is ka bill (Sales Invoice) poora submit nahi hua: {0}").format(", ".join(unbilled))
			+ ("" if _is_manager() else " " + _("(owner submit karenge)")))
	open_wo = frappe.get_all("Work Order", filters={"project": project, "docstatus": ["<", 2],
		"status": ["not in", ["Completed", "Stopped", "Closed"]]}, pluck="name")
	if open_wo:
		problems.append(_("Ye Work Order abhi mukammal nahi: {0}").format(", ".join(open_wo)))
	due = _project_due(project)
	if due > 0.99:
		problems.append(_("Customer par is project ke abhi {0} baqi hain.").format(frappe.format(due, {"fieldtype": "Currency"}))
			if _is_manager() else _("Is project ke paise abhi nahi aaye. Owner se baat karein."))
	return problems


@frappe.whitelist()
def complete_project(project):
	"""Mark the project Completed. Allowed only when everything on its Sales Orders is delivered and billed,
	no job (Work Order) is left open and the customer owes nothing on the project's invoices."""
	_check_role()
	problems = _project_problems(project)
	if problems:
		frappe.throw("<br>".join(problems), title=_("Project abhi Complete nahi ho sakta"))
	doc = frappe.get_doc("Project", project)
	doc.status = "Completed"
	doc.save()
	return {"doctype": "Project", "name": doc.name, "status": doc.status}


@frappe.whitelist()
def project_left(project):
	"""Owner: what is still pending on a project, shown before finishing it anyway."""
	_check_role()
	if not _is_owner():
		frappe.throw(_("Ye sirf owner dekh sakta hai."), frappe.PermissionError)
	return {"problems": _project_problems(project), "status": frappe.db.get_value("Project", project, "status")}


@frappe.whitelist()
def force_complete_project(project):
	"""Owner: finish a project even though delivery / bill / money is still pending. Nothing else is changed:
	money still due stays on the customer's account; open jobs and Sales Orders stay as they are."""
	_check_role()
	if not _is_owner():
		frappe.throw(_("Project zabardasti sirf owner khatam kar sakta hai."), frappe.PermissionError)
	problems = _project_problems(project)
	doc = frappe.get_doc("Project", project)
	if doc.status != "Completed":
		doc.status = "Completed"
		doc.flags.ignore_permissions = True
		doc.save()
		doc.add_comment("Info", _("Owner ne project khatam kiya (zabardasti).") + (" " + _("Us waqt baqi tha:") + "<br>" + "<br>".join(problems) if problems else ""))
	return {"doctype": "Project", "name": doc.name, "status": doc.status, "problems": problems}


# ---------------------------------------------------------------- open a delivered / finished job again (owner), correct its material

def _undo_docs(project):
	"""Submitted Delivery Notes of the project (newest first) and its submitted Work Orders."""
	sos = frappe.get_all("Sales Order", filters={"project": project, "docstatus": 1}, pluck="name")
	names = frappe.get_all("Delivery Note Item", filters={"against_sales_order": ["in", sos or [""]], "docstatus": 1}, pluck="parent", distinct=True)
	dns = frappe.get_all("Delivery Note", filters={"name": ["in", names or [""]], "docstatus": 1, "is_return": 0},
		fields=["name", "posting_date"], order_by="posting_date desc, creation desc")
	for d in dns:
		d.lines = frappe.get_all("Delivery Note Item", filters={"parent": d.name}, fields=["so_detail", "item_code", "description", "qty", "uom"],
			order_by="idx asc")
	wos = frappe.get_all("Work Order", filters={"sales_order": ["in", sos or [""]], "docstatus": 1},
		fields=["name", "sales_order_item", "production_item", "qty", "stock_uom"], order_by="creation asc")
	return dns, wos


def _job_waste(work_order):
	"""Waste put back in stock when this job was finished: (sqft, note)."""
	r = frappe.db.sql("""select sum(d.transfer_qty), max(d.description) from `tabStock Entry Detail` d join `tabStock Entry` s on s.name = d.parent
		where s.work_order = %s and s.docstatus = 1 and s.purpose = 'Manufacture' and d.item_code = %s and ifnull(d.t_warehouse, '') != ''""",
		(work_order, WASTE_ITEM))
	return (flt(r[0][0], 3), strip_html(r[0][1] or "")) if r and r[0][0] else (0, "")


@frappe.whitelist()
def undo_info(project):
	"""Owner: what can be opened again on a project - its deliveries, and its finished jobs with the veneer on them."""
	_check_role()
	if not _is_owner():
		frappe.throw(_("Delivery ya kaam wapis sirf owner khol sakta hai."), frappe.PermissionError)
	dns, wos = _undo_docs(project)
	jobs = []
	for w in wos:
		rows = frappe.get_all("Work Order Bundle", filters={"parent": w.name, "parenttype": "Work Order"},
			fields=["item_code", "bundle_id", "bundle_no", "pieces", "sqft"], order_by="idx asc")
		txt = _lines_text(frappe.db.get_value("Sales Order Item", w.sales_order_item, "description")) if w.sales_order_item else []
		jobs.append({"work_order": w.name, "text": txt[0] if txt else w.production_item, "item": w.production_item, "bundles": rows,
			"waste": _job_waste(w.name)[0], "can": bool(rows and w.sales_order_item),
			"delivery": [d.name for d in dns if any(x.so_detail == w.sales_order_item for x in d.lines)]})
	return {"status": frappe.db.get_value("Project", project, "status"), "jobs": jobs,
		"deliveries": [{"name": d.name, "date": str(d.posting_date), "lines": [(_lines_text(x.description) or [x.item_code])[0] for x in d.lines]}
			for d in dns]}


def _undo_delivery(name):
	"""Cancel a Delivery Note: its things come back to stock. Veneer that was scanned for the customer goes on a new
	draft Delivery Note, so it stays reserved for the project and need not be scanned again."""
	dn = frappe.get_doc("Delivery Note", name)
	if frappe.db.exists("Delivery Note", {"return_against": name, "docstatus": 1}):
		frappe.throw(_("{0} ka maal wapis (return) ho chuka hai; isay yahan se nahi khol sakte.").format(name))
	bill = frappe.get_all("Sales Invoice Item", filters={"delivery_note": name, "docstatus": 1}, pluck="parent", limit=1)
	if bill:
		frappe.throw(_("Bill {0} isi delivery {1} se bana hai. Pehle bill cancel karein.").format(bill[0], name))
	dn.flags.ignore_permissions = True
	dn.cancel()
	keep = [d for d in dn.items if d.batch_no and _veneer_kind(d.item_code) == "bundle"]
	if not keep:
		return None
	new = frappe.copy_doc(dn)
	new.amended_from = dn.name
	ids = {(d.batch_no, d.so_detail) for d in keep}
	new.set("items", [d for d in new.items if (d.batch_no, d.so_detail) in ids])
	for d in new.items:
		d.serial_and_batch_bundle = None
		d.use_serial_batch_fields = 1
	new.flags.ignore_permissions = True
	new.insert()
	return new.name


def _undo_job(name):
	"""Cancel a finished job: its stock entries (newest first), then the Work Order. A new draft Work Order for the same
	line takes the same material, ready to be corrected."""
	from erpnext.selling.doctype.sales_order.sales_order import get_work_order_items, make_work_orders

	old = frappe.get_doc("Work Order", name)
	rows = [b.as_dict() for b in old.get("custom_bundles") or []]
	if not rows or not old.sales_order_item:
		frappe.throw(_("{0} purane tareeqe ka Work Order hai (bundles scan nahi hue); isay yahan se nahi khol sakte.").format(name))
	if frappe.db.exists("Work Order", {"sales_order_item": old.sales_order_item, "docstatus": 0}):
		frappe.throw(_("Is line ka ek draft Work Order pehle se hai. Pehle usay mukammal karein ya hatayein."))
	extra = [r.as_dict() for r in old.required_items if r.item_code != old.production_item and r.item_code != WASTE_ITEM
		and not frappe.get_cached_value("Item", r.item_code, "has_batch_no")]
	waste = _job_waste(name)
	for se in frappe.get_all("Stock Entry", filters={"work_order": name, "docstatus": 1}, pluck="name",
			order_by="posting_date desc, posting_time desc, creation desc"):
		doc = frappe.get_doc("Stock Entry", se)
		doc.flags.ignore_permissions = True
		doc.cancel()
	old.reload()
	old.flags.ignore_permissions = True
	old.cancel()
	so = frappe.get_doc("Sales Order", old.sales_order)
	if so.status in ("Closed", "Completed", "On Hold"):
		frappe.throw(_("Sales Order {0} {1} hai; pehle usay ERP mein kholein.").format(so.name, so.status))
	items = [i for i in get_work_order_items(so.name) if i.get("sales_order_item") == old.sales_order_item]
	if not items:
		frappe.throw(_("{0} ki jagah naya Work Order nahi ban saka.").format(name))
	wo = frappe.get_doc("Work Order", make_work_orders(json.dumps({"items": items}), so.name, so.company, so.project)[0])
	wo.set("custom_bundles", [])
	for b in rows:
		wo.append("custom_bundles", {k: b.get(k) for k in ("item_code", "bundle_id", "bundle_no", "size", "pieces", "sqft", "warehouse")})
	_set_required(wo)
	for r in extra:
		row = next((x for x in wo.required_items if x.item_code == r.item_code), None)
		if row:
			row.required_qty = r.required_qty
		else:
			wo.append("required_items", {k: r.get(k) for k in ("item_code", "item_name", "description", "stock_uom", "required_qty",
				"source_warehouse", "include_item_in_manufacturing")})
	wo.save()
	return {"old": name, "new": wo.name, "waste": waste[0], "waste_note": waste[1]}


@frappe.whitelist()
def reopen_project(project, jobs=None):
	"""Owner: take a delivery back, and open finished jobs again. jobs = Work Orders to open: their deliveries come back
	too. Without jobs only the project's deliveries come back. Bills and payments are not touched. All or nothing."""
	_check_role()
	if not _is_owner():
		frappe.throw(_("Delivery ya kaam wapis sirf owner khol sakta hai."), frappe.PermissionError)
	want = set(json.loads(jobs) if isinstance(jobs, str) else (jobs or []))
	dns, wos = _undo_docs(project)
	picked = [w for w in wos if w.name in want]
	if len(picked) != len(want):
		frappe.throw(_("Kaam ki list badal chuki hai; page dobara kholein."))
	so_items = {w.sales_order_item for w in picked}
	back = [d.name for d in dns if not want or any(x.so_detail in so_items for x in d.lines)]
	p = frappe.get_doc("Project", project)
	was = p.status
	if not back and not picked and was == "Open":
		frappe.throw(_("Is project mein wapis kholne ko kuch nahi."))
	if was != "Open":
		p.status = "Open"
		p.flags.ignore_permissions = True
		p.save()
	from erpnext.stock.stock_ledger import NegativeStockError

	try:
		drafts = [x for x in [_undo_delivery(n) for n in back] if x]
		opened = [_undo_job(w.name) for w in picked]
	except NegativeStockError as e:
		frappe.clear_messages()
		frappe.throw(_("Wapis nahi khul sakta: is kaam se nikla maal (jaise waste) aage istemal ho chuka hai, stock minus mein chala jayega.")
			+ "<br>" + str(e), title=_("Stock kam hai"))
	p.add_comment("Info", "{0} {1}<br>{2}<br>{3}".format(SCAN_TAG, _("Project wapis khola gaya."),
		_("Delivery cancel") + ": " + (", ".join(back) or "-"),
		"<br>".join("{0} -> {1}{2}".format(x["old"], x["new"], " | " + frappe.utils.escape_html(x["waste_note"]) if x["waste"] else "") for x in opened)))
	return {"project": project, "deliveries": back, "drafts": drafts, "jobs": opened, "was": was}


@frappe.whitelist()
def edit_job_material(work_order, rows):
	"""Correct the material of a draft Work Order: rows = {bundle row name: pieces}, 0 takes the row off. For a waste row
	the number is its sqft. Pieces can only go down here - more is added by scanning, which checks the stock."""
	_check_role()
	rows = json.loads(rows) if isinstance(rows, str) else (rows or {})
	wo = frappe.get_doc("Work Order", work_order)
	if wo.docstatus != 0:
		frappe.throw(_("Ye kaam mukammal ho chuka hai. Pehle owner 'Wapis kholein' se isay khole."))
	if set(rows) - {b.name for b in wo.custom_bundles}:
		frappe.throw(_("Maal ki list badal chuki hai; page dobara kholein."))
	keep, log = [], []
	for b in wo.custom_bundles:
		if b.name not in rows:
			keep.append(b)
			continue
		new, waste = flt(rows[b.name], 3), not b.bundle_id
		old = flt(b.sqft if waste else b.pieces)
		label = "{0} {1}".format(b.item_code, "" if waste else "#" + str(b.bundle_no or b.bundle_id))
		if new < 0 or new > old + 0.0005:
			frappe.throw(_("{0}: yahan sirf kam kar sakte hain (abhi {1:g}). Zyada karna ho to 'Maal add (scan)' se dalein.").format(label, old))
		if abs(new - old) <= 0.0005:
			keep.append(b)
			continue
		log.append("{0}: {1:g} -> {2:g}".format(label, old, new))
		if new == 0:
			continue
		if waste:
			b.sqft = new
		else:
			if "strips" in (b.size or ""):
				frappe.throw(_("{0}: is mein strips kati hui hain. Isay hata kar dobara scan karein.").format(label))
			b.sqft = flt(flt(b.sqft) * new / old, 3)
			b.pieces = new
		keep.append(b)
	if not log:
		return {"work_order": wo.name, "changed": 0}
	if not keep:
		# nothing left on it: the next scan makes a fresh Work Order
		frappe.delete_doc("Work Order", wo.name, ignore_permissions=True)
		return {"work_order": None, "changed": len(log)}
	had = {b.item_code for b in wo.custom_bundles}
	wo.set("custom_bundles", keep)
	left = {b.item_code for b in keep}
	wo.set("required_items", [r for r in wo.required_items if r.item_code not in had - left])
	_set_required(wo)
	wo.save()
	wo.add_comment("Info", "{0} {1}: {2}".format(SCAN_TAG, _("Maal theek kiya"), "; ".join(log)))
	return {"work_order": wo.name, "changed": len(log)}


@frappe.whitelist()
def cancel_project_bill(invoice):
	"""Owner: take away a wrong bill. A draft is deleted; a submitted bill is cancelled (ERPNext keeps the record, and
	any payment on it is unlinked and stays as the customer's money). Stock taken by the bill comes back."""
	_check_role()
	if not _is_owner():
		frappe.throw(_("Bill sirf owner cancel / delete kar sakta hai."), frappe.PermissionError)
	si = frappe.get_doc("Sales Invoice", invoice)
	if si.docstatus == 0:
		frappe.delete_doc("Sales Invoice", si.name, ignore_permissions=True)
		return {"name": invoice, "done": "deleted"}
	if si.docstatus != 1:
		frappe.throw(_("Ye bill pehle hi cancel hai."))
	si.flags.ignore_permissions = True
	si.cancel()
	return {"name": si.name, "done": "cancelled"}


# ---------------------------------------------------------------- sale history, bundle history, returns, sharing

SI_PRINT_FORMAT = "Usman Trader Sales Invoice"
QTN_PRINT_FORMAT = "Usman Trader Quotation"


def _psq(batch):
	return flt(frappe.db.get_value("Batch", batch, "custom_piece_sqft")) if batch else 0


def _row_pieces(row):
	"""Pieces on an invoice row: the typed pieces, else worked out from the bundle's piece size."""
	if flt(row.get("custom_pieces")):
		return abs(flt(row.get("custom_pieces")))
	psq = _psq(row.get("batch_no"))
	return flt(abs(flt(row.get("stock_qty"))) / psq, 1) if psq else 0


def _is_project_sale(si):
	if si.get("project"):
		return True
	for r in si.items:
		if r.get("project"):
			return True
		if r.get("sales_order") and frappe.db.get_value("Sales Order", r.sales_order, "project"):
			return True
	return False


def _is_cut_row(row):
	"""Strips sold per running foot (clapper cut) are cut pieces: they never come back. A row billed by the
	bundle's customer size (Sq.Ft) is whole pieces."""
	uom = row.get("uom") or ""
	if uom == BILL_UOM:
		return False
	return uom != (row.get("stock_uom") or uom) or uom.upper() == "RFT"


def _returned(invoice):
	"""{original row name: (pieces returned, stock qty returned)} from returns of `invoice`, counting the ones
	still waiting for the owner too (so the same pieces cannot be returned twice)."""
	out = {}
	for r in frappe.db.sql(
		"""select i.sales_invoice_item, i.custom_pieces, i.stock_qty, i.batch_no from `tabSales Invoice Item` i
		join `tabSales Invoice` s on s.name = i.parent
		where s.is_return = 1 and s.return_against = %s and s.docstatus < 2""",
		(invoice,),
		as_dict=True,
	):
		pcs, qty = out.get(r.sales_invoice_item, (0, 0))
		out[r.sales_invoice_item] = (pcs + _row_pieces(r), qty + abs(flt(r.stock_qty)))
	return out


@frappe.whitelist()
def sale_history(txt=None):
	"""Recent veneer sales (invoices with bundle rows), newest first."""
	_check_role()
	txt = (txt or "").strip()
	cond, args = "", []
	if txt:
		cond = """and (s.name like %s or s.customer like %s or s.customer_name like %s or i.batch_no like %s
			or s.name in (select r.return_against from `tabSales Invoice` r where r.is_return = 1 and r.name like %s)
			or s.customer in (select c.name from `tabCustomer` c where c.alias like %s))"""
		args = [f"%{txt}%"] * 6
	owner = _is_owner()
	names = frappe.db.sql(
		f"""select distinct s.name from `tabSales Invoice` s join `tabSales Invoice Item` i on i.parent = s.name
		where s.docstatus < 2 and s.is_return = 0 and (ifnull(i.batch_no, '') != '' or i.item_code = %s) {cond}
		order by s.posting_date desc, s.creation desc limit 30""",
		[WASTE_ITEM] + args,
	)
	out = []
	for (name,) in names:
		si = frappe.get_doc("Sales Invoice", name)
		back = _returned(name)
		returns = []
		for c in frappe.get_all("Sales Invoice", filters={"is_return": 1, "return_against": name, "docstatus": 1},
				fields=["name", "posting_date", "grand_total", "rounded_total"], order_by="posting_date asc, creation asc"):
			pcs = sum(_row_pieces(it) for it in frappe.get_all("Sales Invoice Item", filters={"parent": c.name, "parenttype": "Sales Invoice"},
				fields=["custom_pieces", "stock_qty", "batch_no"]))
			returns.append({"name": c.name, "date": str(c.posting_date), "amount": abs(flt(c.rounded_total or c.grand_total)), "pieces": abs(flt(pcs, 1))})
		project_sale = _is_project_sale(si)
		items = []
		for r in si.items:
			b = frappe.db.get_value("Batch", r.batch_no, ["custom_bundle_no", "custom_piece_sqft"], as_dict=True) if r.batch_no else None
			pcs = _row_pieces(r)
			items.append({
				"row": r.name,
				"item_code": r.item_code,
				"wood": _wood(r.item_name or r.item_code),
				"bundle_id": r.batch_no,
				"bundle_no": (b or {}).get("custom_bundle_no"),
				"pieces": pcs,
				"returned": flt(back.get(r.name, (0, 0))[0], 1),
				"qty": flt(r.qty, 3),
				"uom": r.uom,
				"rate": flt(r.rate),
				"amount": flt(r.amount),
				"can_return": bool(r.batch_no) and si.docstatus == 1 and not project_sale and not _is_cut_row(r),
				"cut": _is_cut_row(r),
				"waste": r.item_code == WASTE_ITEM,
			})
			if owner:  # purchase cost per this row's unit, shown to the owner only
				items[-1]["cost"] = flt(_batch_cost(r.batch_no) * (flt(r.conversion_factor) or 1), 2) if r.batch_no else 0
		out.append({
			"name": si.name,
			"date": str(si.posting_date),
			"customer": si.customer,
			"customer_name": si.customer_name,
			"customer_ur": _cust_ur(si.customer),
			"docstatus": si.docstatus,
			"status": si.status,
			"total": flt(si.rounded_total or si.grand_total),
			"outstanding": flt(si.outstanding_amount),
			"pending_amount": _pending_total(si.name) if si.docstatus == 1 else 0,
			"return_pending": frappe.get_all("Sales Invoice", filters={"is_return": 1, "return_against": si.name, "docstatus": 0}, pluck="name"),
			"returns": returns,
			"full_return": bool(returns) and sum(x["amount"] for x in returns) >= flt(si.rounded_total or si.grand_total) - 0.99,
			"project_sale": project_sale,
			"can_delete": si.docstatus == 0 and not project_sale and (owner or si.owner == frappe.session.user),
			# edit: a draft by its maker or the owner; a submitted bill by the owner while nothing came back from it
			"can_edit": not project_sale and ((si.docstatus == 0 and (owner or si.owner == frappe.session.user))
				or (si.docstatus == 1 and owner and not returns and not back)),
			"sold_by": _user_label(si.owner),
			"payments": _payments(si.name) if si.docstatus == 1 else [],
			"items": items,
		})
	return out


@frappe.whitelist()
def bundle_history(code):
	_check_role()
	bid = _bundle_id(code)
	psq = _psq(bid)
	pcs = lambda q: flt(abs(flt(q)) / psq, 1) if psq else 0  # noqa: E731
	rows = []
	for r in frappe.db.sql(
		"""select p.posting_date, p.name, p.supplier, i.qty, i.stock_qty from `tabPurchase Receipt Item` i
		join `tabPurchase Receipt` p on p.name = i.parent where i.batch_no = %s and p.docstatus = 1""", (bid,), as_dict=True):
		rows.append({"date": str(r.posting_date), "type": "Purchase", "doc": r.name, "doctype": "Purchase Receipt", "party": r.supplier, "pieces": pcs(r.stock_qty), "sqft": flt(r.stock_qty, 3)})
	for r in frappe.db.sql(
		"""select s.posting_date, s.name, s.customer_name, s.docstatus, s.is_return, i.stock_qty, i.custom_pieces, i.batch_no
		from `tabSales Invoice Item` i join `tabSales Invoice` s on s.name = i.parent
		where i.batch_no = %s and s.docstatus < 2""", (bid,), as_dict=True):
		rows.append({"date": str(r.posting_date), "type": "Return" if r.is_return else ("Sale" if r.docstatus else "Sale (Draft)"),
			"doc": r.name, "doctype": "Sales Invoice", "party": r.customer_name,
			"pieces": (1 if r.is_return else -1) * _row_pieces(r), "sqft": flt(r.stock_qty, 3)})
	for r in frappe.db.sql(
		"""select date(w.creation) as d, w.name, w.project, w.status, w.docstatus, b.pieces, b.sqft
		from `tabWork Order Bundle` b join `tabWork Order` w on w.name = b.parent
		where b.parenttype = 'Work Order' and b.bundle_id = %s and w.docstatus < 2""", (bid,), as_dict=True):
		rows.append({"date": str(r.d), "type": "Project ({0})".format("Draft" if not r.docstatus else r.status),
			"doc": r.name, "doctype": "Work Order", "party": r.project, "pieces": -flt(r.pieces), "sqft": -flt(r.sqft)})
	rows.sort(key=lambda x: x["date"])
	return {"bundle_id": bid, "rows": rows}


@frappe.whitelist()
def make_return(invoice, lines, refund=None):
	"""Credit Note (Sales Return) for pieces coming back from a veneer sale; they go back into the same bundles.
	lines = [{row: original invoice row, pieces}]. When the customer has already paid more than what is still
	owed on the bill, `refund` must say what to do with the money: 'cash' (pay back from Cash) or 'credit'."""
	_check_role()
	if isinstance(lines, str):
		lines = json.loads(lines or "[]")
	want = {ln.get("row"): flt(ln.get("pieces")) for ln in lines or [] if flt(ln.get("pieces")) > 0}
	if not want:
		frappe.throw(_("Kitne pieces wapis aaye, likhein."))
	si = frappe.get_doc("Sales Invoice", invoice)
	if si.docstatus != 1 or si.is_return:
		frappe.throw(_("Sirf submit hue bill ka return ho sakta hai. Draft bill ho to usi ko theek kar dein."))
	if _is_project_sale(si):
		frappe.throw(_("Project ka maal return nahi hota. Return sirf veneer sale ka hota hai."))
	back = _returned(si.name)
	orig = {r.name: r for r in si.items}

	from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

	ret = make_sales_return(si.name)
	keep = []
	amount = 0
	for r in ret.items:
		pcs = want.get(r.sales_invoice_item)
		if not pcs:
			continue
		o = orig[r.sales_invoice_item]
		if _is_cut_row(o) or not o.batch_no:
			frappe.throw(_("{0}: kata hua veneer (strips / cut pieces) return nahi hota.").format(o.batch_no or o.item_code))
		sold_pcs, sold_qty = _row_pieces(o), abs(flt(o.stock_qty))
		done_pcs, done_qty = back.get(o.name, (0, 0))
		left_pcs, left_qty = flt(sold_pcs - done_pcs, 1), flt(sold_qty - done_qty, 3)
		if pcs > left_pcs + 0.05:
			frappe.throw(_("{0}: {1} pieces likhe, is bill se sirf {2} pieces wapis ho sakte hain.").format(
				o.batch_no or o.item_code, frappe.format(pcs), frappe.format(left_pcs)))
		stock_qty = left_qty if pcs >= left_pcs - 0.05 else flt(pcs * _psq(o.batch_no), 3)
		cf = flt(o.conversion_factor) or 1
		r.qty = -flt(stock_qty / cf, 3)
		r.stock_qty = -stock_qty
		r.custom_pieces = pcs
		r.batch_no = o.batch_no
		r.use_serial_batch_fields = 1
		r.serial_and_batch_bundle = None
		keep.append(r)
		amount += abs(r.qty) * flt(o.rate)
	if not keep:
		frappe.throw(_("Kitne pieces wapis aaye, likhein."))
	ret.set("items", keep)
	# fixed charges (round off etc.) stay on the original bill
	ret.set("taxes", [t for t in ret.get("taxes") or [] if t.charge_type != "Actual"])
	ret.set("payment_schedule", [])
	amount = flt(amount, 2)

	extra = flt(amount - max(flt(si.outstanding_amount), 0) - _discount_share(si, amount), 2)
	if extra > 0.99 and refund not in ("cash", "credit"):
		return {"ask": True, "amount": amount, "outstanding": flt(si.outstanding_amount), "refund": extra}
	mode = refund if extra > 0.99 else "bill"
	ret.posting_date = nowdate()
	ret.set_posting_time = 1
	ret.remarks = "{0} Return against {1} - refund:{2} - by {3}".format(SCAN_TAG, si.name, mode, _user_label(frappe.session.user))
	if not _is_owner():
		# staff: the credit note waits as a draft; the owner ticks it after checking the pieces
		ret.flags.ignore_permissions = True
		ret.insert()
		_notify_owners(_("Confirm karein: {0} ne return likha: {1} ({2}), Rs {3}{4}").format(
			_user_label(frappe.session.user), ret.name, si.customer_name,
			frappe.utils.fmt_money(abs(flt(ret.rounded_total or ret.grand_total)), precision=0),
			", cash wapis diye" if mode == "cash" else ""), "Sales Invoice", ret.name)
		return {"doctype": "Sales Invoice", "name": ret.name, "amount": abs(flt(ret.rounded_total or ret.grand_total)),
			"mode": mode, "pending": True}
	ret.insert()
	return _finish_return(ret, si, mode)


def _bill_discount(invoice):
	"""(discount given on a bill - in its payments or as discount entries -, part of it already taken back by returns)."""
	given = flt(frappe.db.sql(
		"""select sum(d.amount * (select sum(r.allocated_amount) from `tabPayment Entry Reference` r
				where r.parent = p.name and r.reference_doctype = 'Sales Invoice' and r.reference_name = %(si)s)
				/ (select sum(r.allocated_amount) from `tabPayment Entry Reference` r where r.parent = p.name))
			from `tabPayment Entry Deduction` d join `tabPayment Entry` p on p.name = d.parent
			where p.docstatus = 1 and d.account = %(acc)s and exists (select 1 from `tabPayment Entry Reference` r
				where r.parent = p.name and r.reference_doctype = 'Sales Invoice' and r.reference_name = %(si)s)""",
		{"acc": DISCOUNT_ACCOUNT, "si": invoice})[0][0])
	given += flt(frappe.db.sql(
		"""select sum(a.credit_in_account_currency) from `tabJournal Entry Account` a join `tabJournal Entry` j on j.name = a.parent
		where j.docstatus = 1 and j.user_remark like %s and a.reference_type = 'Sales Invoice' and a.reference_name = %s""",
		(SCAN_TAG + " Discount%", invoice))[0][0])
	back = flt(frappe.db.sql(
		"""select sum(a.credit_in_account_currency - a.debit_in_account_currency) from `tabJournal Entry Account` a
		join `tabJournal Entry` j on j.name = a.parent
		where j.docstatus = 1 and a.account = %s and j.user_remark like %s""",
		(DISCOUNT_ACCOUNT, "{0} Return adjust%(bill {1})%".format(SCAN_TAG, invoice)))[0][0])
	return flt(given, 2), flt(back, 2)


def _discount_share(si, amount):
	"""The part of the bill's discount that goes with `amount` worth of returned goods (call before the credit
	note is submitted). Discount is spread over the whole bill, so returning a third of the goods takes back a
	third of the discount; the last return takes back whatever is left."""
	given, back = _bill_discount(si.name)
	left = max(flt(given - back, 2), 0)
	total = abs(flt(si.rounded_total or si.grand_total))
	if not left or not total:
		return 0
	before = abs(flt(frappe.db.sql(
		"""select sum(if(rounded_total != 0, rounded_total, grand_total)) from `tabSales Invoice`
		where is_return = 1 and return_against = %s and docstatus = 1""", (si.name,))[0][0]))
	if before + amount >= total - 0.99:
		return left
	return min(flt(round(given * amount / total)), left)


def _finish_return(ret, si, mode):
	"""Submit the credit note and settle it. The bill's discount comes back in proportion to the goods returned.
	If the credit note is worth more than what is still due on the bill it stands on its own and is settled in
	this order: (1) against what is still due on the bill, (2) the discount coming back, (3) what is left is the
	customer's money: paid back in cash, or kept as credit in his account. Otherwise it lowers the bill's due and
	the discount coming back is added to it. A cash refund by staff waits as their pending entry, so it comes off
	the cash they hand over to the owner."""
	due = max(flt(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount")), 0)
	amount = abs(flt(ret.rounded_total or ret.grand_total))
	share = _discount_share(si, amount)
	own = amount > due + 0.99
	if ret.meta.has_field("update_outstanding_for_self"):
		ret.update_outstanding_for_self = 1 if own else 0
	ret.set_posting_time = 1
	ret.flags.ignore_permissions = True
	ret.save()
	ret.submit()
	out = {"doctype": "Sales Invoice", "name": ret.name, "amount": amount, "mode": "bill", "discount_back": share}
	to_bill = to_disc_cn = 0
	left = 0
	if own:
		ret.reload()
		left = abs(flt(ret.outstanding_amount))
		to_bill = flt(min(due, left), 2)
		to_disc_cn = flt(min(share, left - to_bill), 2)
	disc_on_bill = flt(share - to_disc_cn, 2)  # discount coming back that the customer still has to pay on the bill
	cc = VENEER_CC if frappe.db.exists("Cost Center", VENEER_CC) else frappe.get_cached_value("Company", si.company, "cost_center")
	party = {"account": si.debit_to, "party_type": "Customer", "party": si.customer, "cost_center": cc}
	rows = []
	if to_bill + to_disc_cn > 0.005:
		rows.append(dict(party, debit_in_account_currency=flt(to_bill + to_disc_cn, 2), reference_type="Sales Invoice", reference_name=ret.name))
	on_bill = flt(to_bill - disc_on_bill, 2)
	if on_bill > 0.005:
		rows.append(dict(party, credit_in_account_currency=on_bill, reference_type="Sales Invoice", reference_name=si.name))
	elif on_bill < -0.005:
		rows.append(dict(party, debit_in_account_currency=-on_bill, reference_type="Sales Invoice", reference_name=si.name))
	if share > 0.005:
		rows.append({"account": DISCOUNT_ACCOUNT, "cost_center": cc, "credit_in_account_currency": share})
	if rows:
		je = frappe.get_doc({"doctype": "Journal Entry", "voucher_type": "Journal Entry", "company": si.company,
			"posting_date": nowdate(), "accounts": rows,
			"user_remark": "{0} Return adjust {1} (bill {2}): baqi bill Rs {3}, discount wapis Rs {4}".format(
				SCAN_TAG, ret.name, si.name, to_bill, share)})
		je.flags.ignore_permissions = True
		je.insert()
		je.submit()
		out["adjust"] = je.name
	extra = flt(left - to_bill - to_disc_cn, 2)
	out["refund"] = max(extra, 0)
	if extra <= 0.005:
		return out
	out["mode"] = mode if mode in ("cash", "credit") else "credit"
	if out["mode"] == "cash":
		by_staff = ret.owner != frappe.session.user
		pe = frappe.get_doc({
			"doctype": "Payment Entry", "payment_type": "Pay", "company": si.company, "posting_date": nowdate(),
			"mode_of_payment": "Cash", "party_type": "Customer", "party": si.customer, "owner": ret.owner,
			"paid_from": MAIN_CASH, "paid_to": si.debit_to, "paid_amount": extra, "received_amount": extra,
			"reference_no": ret.name, "reference_date": nowdate(), "cost_center": cc, "custom_remarks": 1,
			"remarks": "{0} Cash wapis - veneer return {1} (bill {2}) by {3}".format(SCAN_TAG, ret.name, si.name,
				_user_label(ret.owner)),
			"references": [{"reference_doctype": "Sales Invoice", "reference_name": ret.name, "allocated_amount": -extra}],
		})
		pe.flags.ignore_permissions = True
		pe.insert()
		if by_staff:
			out["cash_pending"] = True
		else:
			pe.submit()
		out["payment"] = pe.name
	return out


@frappe.whitelist()
def confirm_return(credit_note):
	"""Owner only: pieces checked -> submit the staff's credit note (stock goes back into the bundles)."""
	_check_role()
	if not _is_owner():
		frappe.throw(_("Sirf owner confirm kar sakta hai."), frappe.PermissionError)
	ret = frappe.get_doc("Sales Invoice", credit_note)
	if ret.docstatus != 0 or not ret.is_return or not (ret.remarks or "").startswith(SCAN_TAG):
		frappe.throw(_("Ye return confirm ke liye pending nahi."))
	m = re.search(r"refund:(\w+)", ret.remarks or "")
	si = frappe.get_doc("Sales Invoice", ret.return_against)
	out = _finish_return(ret, si, m.group(1) if m else "bill")
	_notify_user(ret.owner, _("Owner ne return confirm kar diya: {0}").format(ret.name), "Sales Invoice", ret.name)
	return out


@frappe.whitelist()
def reject_return(credit_note, reason=None):
	_check_role()
	if not _is_owner():
		frappe.throw(_("Sirf owner reject kar sakta hai."), frappe.PermissionError)
	ret = frappe.get_doc("Sales Invoice", credit_note)
	if ret.docstatus != 0 or not ret.is_return or not (ret.remarks or "").startswith(SCAN_TAG):
		frappe.throw(_("Ye return pending nahi."))
	creator, against = ret.owner, ret.return_against
	frappe.delete_doc("Sales Invoice", ret.name, ignore_permissions=True)
	_notify_user(creator, _("Owner ne return reject kiya ({0}){1}").format(against, (" - " + reason) if reason else ""),
		"Sales Invoice", against)
	return {"ok": True}


def _wa_number(customer):
	ph = _phone_of(customer, frappe.db.get_value("Customer", customer, "mobile_no"))
	return "92" + ph[1:] if ph else None


@frappe.whitelist()
def app_version():
	"""The deployed app version: the scan page compares it with its own to ask for a reload after a deploy."""
	from adms_bridge import __version__

	return __version__


@frappe.whitelist()
def share_bill(invoice, doctype=None):
	"""Public PDF link of the bill or quotation (works without login) and the customer's WhatsApp number."""
	_check_role()
	doctype = "Quotation" if doctype == "Quotation" else "Sales Invoice"
	fmt = QTN_PRINT_FORMAT if doctype == "Quotation" else SI_PRINT_FORMAT
	si = frappe.get_doc(doctype, invoice)
	si.check_permission("read")
	key = si.get_document_share_key(expires_on=frappe.utils.add_days(nowdate(), 60))
	from urllib.parse import urlencode

	q = urlencode({"doctype": doctype, "name": si.name, "format": fmt, "no_letterhead": 1, "key": key})
	pdf = frappe.utils.get_url("/api/method/frappe.utils.print_format.download_pdf?" + q)
	amount = flt(si.rounded_total or si.grand_total)
	msg = "Assalam o Alaikum {0},\nUsman Trader - {1} {2}\nTotal: Rs {3}".format(
		si.customer_name, "Quotation" if doctype == "Quotation" else "Bill", si.name, frappe.utils.fmt_money(amount, precision=0))
	if doctype == "Sales Invoice" and flt(si.outstanding_amount) > 0.99 and si.docstatus == 1:
		msg += "\nBaqi: Rs {0}".format(frappe.utils.fmt_money(si.outstanding_amount, precision=0))
	msg += "\nBill (PDF): " + pdf
	return {"pdf": pdf, "wa": _wa_number(si.customer if doctype == "Sales Invoice" else si.party_name), "message": msg, "draft": si.docstatus == 0,
		"print": "/printview?" + urlencode({"doctype": doctype, "name": si.name, "format": fmt, "no_letterhead": 1, "trigger_print": 1})}


# ---------------------------------------------------------------- rates, submit, payments (owner confirms)
#
# Payments taken by staff are kept as DRAFT Payment Entries (nothing hits the books) until the owner confirms
# them: cash when he has received it, online after checking the transaction in the bank. The owner's own
# payments are booked straight away. Staff never see online money except what they entered themselves.

MAIN_CASH = "Cash - UTPL"
BANK_ACCOUNT = "3440301000003202 - AUM Trading - UTPL"
DISCOUNT_ACCOUNT = "Discount Account - UTPL"
SCAN_TAG = "[Veneer Scan]"
BILL_UOM = "Sq.Ft"
EXTRA_ROUND_LIMIT = 10  # Rs paid over a bill up to this go to Round Off; more stays as the customer's advance  # unit of a bill row priced by the bundle's customer size (stock stays in SQFT)


def _is_owner():
	return "System Manager" in frappe.get_roles()


def _user_label(user):
	return frappe.utils.get_fullname(user) or user


def _notify_owners(subject, doctype, name):
	owners = frappe.get_all("Has Role", filters={"role": "System Manager", "parenttype": "User"}, pluck="parent")
	for u in set(owners):
		if u in ("Administrator", "Guest", frappe.session.user) or not frappe.db.get_value("User", u, "enabled"):
			continue
		frappe.get_doc({"doctype": "Notification Log", "for_user": u, "type": "Alert", "subject": subject,
			"document_type": doctype, "document_name": name}).insert(ignore_permissions=True)


def _notify_user(user, subject, doctype, name):
	if user and user not in ("Administrator", "Guest", frappe.session.user):
		frappe.get_doc({"doctype": "Notification Log", "for_user": user, "type": "Alert", "subject": subject,
			"document_type": doctype, "document_name": name}).insert(ignore_permissions=True)


def _pe_mode(paid_to, paid_from=None, payment_type="Receive"):
	acc = paid_to if payment_type == "Receive" else paid_from
	return "online" if frappe.db.get_value("Account", acc, "account_type") == "Bank" else "cash"


def _pe_rows(where, args):
	return frappe.db.sql(
		f"""select p.name, p.posting_date, p.docstatus, p.payment_type, p.paid_to, p.paid_from, p.paid_amount,
			p.reference_no, p.owner, p.party_name, p.remarks, r.reference_name as invoice, r.allocated_amount,
			(select sum(x.allocated_amount) from `tabPayment Entry Reference` x where x.parent = p.name) as all_allocated,
			(select count(*) from `tabPayment Entry Reference` x where x.parent = p.name) as n_bills,
			(select sum(d.amount) from `tabPayment Entry Deduction` d where d.parent = p.name) as discount,
			(select group_concat(f.file_url) from `tabFile` f where f.attached_to_doctype = 'Payment Entry'
				and f.attached_to_name = p.name) as files
		from `tabPayment Entry` p left join `tabPayment Entry Reference` r on r.parent = p.name
		where {where} order by p.creation desc""",
		args, as_dict=True)


def _pe_dict(r):
	return {"doctype": "Payment Entry", "name": r.name, "date": str(r.posting_date), "pending": r.docstatus == 0,
		"mode": _pe_mode(r.paid_to, r.paid_from, r.payment_type), "type": r.payment_type,
		"amount": flt(r.paid_amount), "discount": flt(r.discount), "reference": r.reference_no,
		"by": _user_label(r.owner), "by_user": r.owner, "party": r.party_name, "invoice": r.invoice,
		"files": [f for f in (r.files or "").split(",") if f]}


def _je_rows(where, args):
	"""Discount-only entries (Journal Entry: Discount Account Dr / customer Cr against the bill)."""
	return frappe.db.sql(
		f"""select j.name, j.posting_date, j.docstatus, j.owner, j.user_remark, a.reference_name as invoice,
			a.credit_in_account_currency as discount, c.customer_name as party_name,
			(select group_concat(f.file_url) from `tabFile` f where f.attached_to_doctype = 'Journal Entry'
				and f.attached_to_name = j.name) as files
		from `tabJournal Entry` j
		join `tabJournal Entry Account` a on a.parent = j.name and a.reference_type = 'Sales Invoice' and a.party_type = 'Customer'
		left join `tabCustomer` c on c.name = a.party
		where j.user_remark like %s and {where} order by j.creation desc""",
		[SCAN_TAG + " Discount%"] + list(args), as_dict=True)


def _je_dict(r):
	return {"doctype": "Journal Entry", "name": r.name, "date": str(r.posting_date), "pending": r.docstatus == 0,
		"mode": "discount", "type": "Discount", "amount": 0, "discount": flt(r.discount), "reference": None,
		"by": _user_label(r.owner), "by_user": r.owner, "party": r.party_name, "invoice": r.invoice,
		"files": [f for f in (r.files or "").split(",") if f]}


def _payments(invoice):
	"""Payments against a bill, booked and pending. Online money is shown only to the owner, and to the
	person who entered a still-pending one."""
	owner = _is_owner()
	out = []
	for r in _pe_rows("r.reference_doctype = 'Sales Invoice' and r.reference_name = %s and p.docstatus < 2", (invoice,)):
		d = _pe_dict(r)
		if d["mode"] == "online" and not owner and not (d["pending"] and r.owner == frappe.session.user):
			continue
		if cint(r.n_bills) > 1 and flt(r.all_allocated):
			# one payment for several bills: this bill shows only its own part
			d["whole"], part = d["amount"], flt(r.allocated_amount) / flt(r.all_allocated)
			d["discount"] = flt(d["discount"] * part, 2)
			d["amount"] = flt(flt(r.allocated_amount) - d["discount"], 2)
		out.append(d)
	out += [_je_dict(r) for r in _je_rows("a.reference_name = %s and j.docstatus < 2", (invoice,))]
	return out


def _pending_total(invoice):
	pe = flt(frappe.db.sql(
		"""select sum(r.allocated_amount) from `tabPayment Entry Reference` r join `tabPayment Entry` p on p.name = r.parent
		where r.reference_doctype = 'Sales Invoice' and r.reference_name = %s and p.docstatus = 0""", (invoice,))[0][0])
	je = flt(frappe.db.sql(
		"""select sum(a.credit_in_account_currency) from `tabJournal Entry Account` a join `tabJournal Entry` j on j.name = a.parent
		where a.reference_type = 'Sales Invoice' and a.reference_name = %s and j.docstatus = 0""", (invoice,))[0][0])
	return pe + je


def _save_picture(image, image_name, doctype, name):
	"""image = data URL from the phone (already shrunk there)."""
	if not image:
		return None
	import base64 as b64

	header, _sep, data = image.partition(",")
	ext = "jpg" if "jpeg" in header or "jpg" in header else ("png" if "png" in header else ("pdf" if "pdf" in header else "jpg"))
	f = frappe.get_doc({"doctype": "File", "file_name": "{0}-{1}.{2}".format(name, frappe.generate_hash(length=5), ext),
		"attached_to_doctype": doctype, "attached_to_name": name, "is_private": 1, "content": b64.b64decode(data)})
	f.insert(ignore_permissions=True)
	return f.file_url


def _batch_cost(batch):
	"""Purchase cost per stock unit (SQFT) of a bundle, from its incoming stock entries."""
	if not batch:
		return 0
	r = frappe.db.sql(
		"""select sum(sbe.qty * sbe.incoming_rate) / sum(sbe.qty)
		from `tabSerial and Batch Entry` sbe
		join `tabSerial and Batch Bundle` sbb on sbb.name = sbe.parent and sbb.docstatus = 1 and sbb.is_cancelled = 0
		where sbe.batch_no = %s and sbe.qty > 0 and sbe.incoming_rate > 0 and sbb.type_of_transaction = 'Inward'
			and sbb.voucher_type in ('Purchase Receipt', 'Purchase Invoice', 'Stock Reconciliation', 'Stock Entry')""",
		(batch,))
	return flt(r[0][0], 4) if r and r[0][0] else 0


@frappe.whitelist()
def delete_draft(doctype, name):
	"""Throw away a draft veneer sale (Sales Invoice) or quotation made by mistake: its pieces are free again.
	Only the person who made it, or the owner. Project bills and returns are not deleted from here."""
	_check_role()
	if doctype not in ("Sales Invoice", "Quotation"):
		frappe.throw(_("Ye cheez yahan se khatam nahi hoti."))
	doc = frappe.get_doc(doctype, name)
	if doc.docstatus != 0:
		frappe.throw(_("Sirf Draft khatam ho sakta hai. {0} submit ho chuka hai.").format(name))
	if doctype == "Sales Invoice" and (doc.is_return or _is_project_sale(doc)):
		frappe.throw(_("Ye project ya return ka bill hai, yahan se khatam nahi hota."))
	if not _is_owner() and doc.owner != frappe.session.user:
		frappe.throw(_("Ye draft {0} ne banaya tha. Sirf woh ya owner isay khatam kar sakta hai.").format(_user_label(doc.owner)),
			frappe.PermissionError)
	party = doc.get("customer_name") or doc.get("party_name") or ""
	frappe.delete_doc(doctype, name, ignore_permissions=True)
	if not _is_owner():
		_notify_owners(_("{0} ne draft khatam kiya: {1} ({2})").format(_user_label(frappe.session.user), name, party), None, None)
	return {"ok": True, "name": name}


@frappe.whitelist()
def submit_bill(invoice, rates):
	"""Set the rates of a draft veneer bill (from Veneer Scan) and submit it."""
	_check_role()
	if isinstance(rates, str):
		rates = json.loads(rates or "{}")
	si = frappe.get_doc("Sales Invoice", invoice)
	if si.docstatus != 0:
		frappe.throw(_("Ye bill pehle hi submit ho chuka hai."))
	if not _is_owner() and (_is_project_sale(si) or si.is_return or any(not r.batch_no and r.item_code != WASTE_ITEM for r in si.items)):
		# staff may only finish veneer sales made from scan; project and other bills stay with the owner
		frappe.throw(_("Ye veneer sale ka bill nahi. Isay sirf owner submit kar sakta hai."), frappe.PermissionError)
	for r in si.items:
		if r.name in rates:
			r.rate = flt(rates[r.name])
			r.price_list_rate = 0
			r.discount_percentage = 0
			r.discount_amount = 0
		if flt(r.rate) <= 0:
			frappe.throw(_("Har line ka rate likhein ({0}).").format(r.item_code))
	if not _is_owner():
		low = []
		for r in si.items:
			cost = flt(_batch_cost(r.batch_no) * (flt(r.conversion_factor) or 1), 2)
			if cost and flt(r.rate) < cost - 0.005:
				b = frappe.db.get_value("Batch", r.batch_no, "custom_bundle_no") or r.batch_no
				low.append(_("#{0} {1}: rate Rs {2} likha, kharid Rs {3} / {4}").format(
					b, _wood(r.item_name or r.item_code), frappe.format(flt(r.rate)), frappe.format(cost), r.uom))
		if low:
			frappe.throw(_("Rate kharid se kam hai:") + "<br>" + "<br>".join(low) + "<br>" + _("Ye bill owner hi submit kar sakta hai."),
				title=_("Rate kam hai"))
	si.set_posting_time = 1
	si.flags.ignore_permissions = True
	si.save()
	si.submit()
	if not _is_owner():
		_notify_owners(_("{0} ne veneer bill submit kiya: {1} ({2}), Rs {3}").format(
			_user_label(frappe.session.user), si.name, si.customer_name,
			frappe.utils.fmt_money(si.rounded_total or si.grand_total, precision=0)), "Sales Invoice", si.name)
	return {"name": si.name, "total": flt(si.rounded_total or si.grand_total)}


@frappe.whitelist()
def open_bills(customer):
	"""The customer's submitted bills that still have money due, oldest first: one payment can settle several."""
	_check_role()
	out = []
	for b in frappe.get_all("Sales Invoice", filters={"customer": customer, "docstatus": 1, "is_return": 0, "outstanding_amount": [">", 0.99]},
			fields=["name", "posting_date", "project", "outstanding_amount"], order_by="posting_date asc, creation asc"):
		due = flt(flt(b.outstanding_amount) - _pending_total(b.name), 2)
		if due > 0.99:
			txt = _lines_text(frappe.db.get_value("Sales Invoice Item", {"parent": b.name, "idx": 1}, "description"))
			out.append({"name": b.name, "date": str(b.posting_date), "project": b.project or "", "due": due, "text": txt[0] if txt else ""})
	return out


def _split_payment(bills, money):
	"""[(name, due)] oldest first -> [(name, part)]: each bill is filled before the next one gets anything."""
	out, left = [], flt(money, 2)
	for name, due in bills:
		part = min(flt(due, 2), left)
		if part > 0.009:
			out.append((name, flt(part, 2)))
			left = flt(left - part, 2)
	return out


@frappe.whitelist()
def record_payment(invoice, mode, amount, discount=0, reference=None, image=None, posting_date=None, extra_as=None, others=None):
	"""Payment against a submitted veneer bill. The owner's is booked at once; anyone else's waits as a draft
	until the owner confirms it (cash: when he gets the cash; online: after checking the bank).
	others = more open bills of the same customer paid with the same money: one entry, the oldest bill filled first."""
	_check_role()
	amount, discount = flt(amount), flt(discount)
	others = [n for n in dict.fromkeys(json.loads(others) if isinstance(others, str) and others else (others or [])) if n != invoice]
	si = frappe.get_doc("Sales Invoice", invoice)
	if si.docstatus != 1:
		frappe.throw(_("Pehle bill submit karein."))
	due = flt(si.outstanding_amount) - _pending_total(si.name)
	bills, projects = [(si.name, due, si.posting_date, si.creation)], {si.project} - {None, ""}
	for n in others:
		o = frappe.db.get_value("Sales Invoice", n, ["name", "customer", "debit_to", "docstatus", "is_return", "outstanding_amount",
			"posting_date", "creation", "project"], as_dict=True)
		if not o or o.docstatus != 1 or o.is_return or o.customer != si.customer or o.debit_to != si.debit_to:
			frappe.throw(_("Bill {0} is customer ka khula bill nahi.").format(n))
		d = flt(o.outstanding_amount) - _pending_total(n)
		if d <= 0.99:
			frappe.throw(_("Bill {0} par ab kuch baqi nahi; page dobara kholein.").format(n))
		bills.append((o.name, d, o.posting_date, o.creation))
		projects |= {o.project} - {None, ""}
	bills.sort(key=lambda b: (str(b[2]), str(b[3])))
	due = flt(sum(b[1] for b in bills), 2) if others else due
	if amount <= 0 and discount <= 0:
		frappe.throw(_("Amount likhein."))
	if others and amount <= 0:
		frappe.throw(_("Sirf discount ek waqt mein ek hi bill par lagta hai."))
	# a customer may pay more than the bill. extra_as says where the extra goes:
	# "round" = Round Off (income): the bill closes and the customer's ledger shows no difference;
	# "credit" = stays on the customer's account as an advance for the next bill.
	# Not chosen: up to EXTRA_ROUND_LIMIT rounds off, more stays as credit.
	extra = flt(amount + discount - due, 2)
	if extra > 0.99 and (discount > 0 or due <= 0.99):
		frappe.throw(_("Amount + discount ({0}) baqi raqam ({1}) se zyada hai (pending payments bhi gine gaye hain).").format(
			amount + discount, flt(due, 2)))
	extra = extra if extra > 0.99 else 0
	if not extra:
		extra_as = ""
	elif extra_as not in ("round", "credit"):
		extra_as = "round" if extra <= EXTRA_ROUND_LIMIT else "credit"
	reference = (reference or "").strip()
	if amount <= 0:
		return _discount_only(si, discount, image)
	if mode == "online":
		if not reference:
			frappe.throw(_("Online payment ka Reference / Transaction ID likhna zaroori hai."))
		dup = frappe.db.get_value("Payment Entry", {"reference_no": reference, "docstatus": ["<", 2], "paid_to": BANK_ACCOUNT}, "name")
		if dup:
			frappe.throw(_("Ye Reference ID pehle hi ek payment mein lagi hai: {0}").format(dup))
		paid_to, mop = BANK_ACCOUNT, ("Wire Transfer" if frappe.db.exists("Mode of Payment", "Wire Transfer") else None)
		# bank entries go on the slip's own date, so the bank statement matches day by day
		on = frappe.utils.getdate(posting_date) if posting_date else frappe.utils.getdate(nowdate())
		if on > frappe.utils.getdate(nowdate()):
			frappe.throw(_("Slip ki date aage ki nahi ho sakti."))
	elif mode == "cash":
		paid_to, mop = MAIN_CASH, "Cash"
		on = frappe.utils.getdate(nowdate())
	else:
		frappe.throw(_("Cash ya Online chunein."))
	cc = VENEER_CC if frappe.db.exists("Cost Center", VENEER_CC) else None
	pe = frappe.get_doc({
		"doctype": "Payment Entry", "payment_type": "Receive", "company": si.company, "posting_date": on,
		"mode_of_payment": mop, "party_type": "Customer", "party": si.customer,
		"paid_from": si.debit_to, "paid_to": paid_to, "paid_amount": amount, "received_amount": amount,
		"reference_no": reference or None, "reference_date": on if reference else None, "cost_center": cc,
		# money for bills of different projects belongs to no single one: the bills carry it
		"project": (list(projects)[0] if len(projects) == 1 and (not extra or len(bills) == 1) else None),
		"custom_remarks": 1,  # keep the tag: ERPNext rewrites remarks otherwise
		"remarks": "{0} {1} payment for {2} ({3}) - received by {4}{5}".format(SCAN_TAG, mode.title(), ", ".join(b[0] for b in bills),
			si.customer_name, _user_label(frappe.session.user),
			"" if not extra else (". Rs {0} bill se zyada aaye ({1})".format(frappe.utils.fmt_money(extra, precision=0),
				"round off" if extra_as == "round" else "customer ke khate mein advance"))),
		"references": [{"reference_doctype": "Sales Invoice", "reference_name": n, "allocated_amount": part}
			for n, part in _split_payment([(b[0], b[1]) for b in bills], amount + discount - extra)],
		"deductions": [{"account": DISCOUNT_ACCOUNT, "cost_center": cc, "amount": discount, "description": "Discount"}] if discount else [],
	})
	if extra_as == "round":
		ro = frappe.get_cached_value("Company", si.company, "round_off_account")
		pe.append("deductions", {"account": ro, "cost_center": cc, "amount": -extra,
			"description": "Rs {0} bill se zyada aaye".format(frappe.utils.fmt_money(extra, precision=0))})
	pe.flags.ignore_permissions = True
	pe.insert()
	_save_picture(image, None, "Payment Entry", pe.name)
	if _is_owner():
		pe.submit()
		status = "booked"
	else:
		status = "pending"
		_notify_owners(_("Confirm karein: {0} ne {1} Rs {2} liye{3} - {4} ({5})").format(
			_user_label(frappe.session.user), "Cash" if mode == "cash" else "Online",
			frappe.utils.fmt_money(amount, precision=0), ((", discount Rs " + frappe.utils.fmt_money(discount, precision=0)) if discount else "")
			+ ((", Rs {0} zyada ({1})".format(frappe.utils.fmt_money(extra, precision=0), "round off" if extra_as == "round" else "advance")) if extra else ""),
			si.customer_name, ", ".join(b[0] for b in bills)), "Payment Entry", pe.name)
	return {"name": pe.name, "status": status, "extra": extra, "extra_as": extra_as,
		"bills": [{"name": b[0], "outstanding": flt(frappe.db.get_value("Sales Invoice", b[0], "outstanding_amount"))} for b in bills],
		"outstanding": flt(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"))}


# ---------------------------------------------------------------- customer credit: show it, put it on a bill,
# pay it back (owner). Credit = the customer's money we hold: paid more than a bill, an advance, a return.

def _credit_vouchers(customer):
	"""Vouchers holding the customer's money not yet used on a bill. kind 'advance' = paid for an open project
	(against its open Sales Order, or tagged with the open project); kind 'credit' = free money (paid more, old
	advance, return)."""
	rows = frappe.db.sql("""select against_voucher_type as vt, against_voucher_no as vn, sum(amount) as amt
		from `tabPayment Ledger Entry`
		where party_type = 'Customer' and party = %s and delinked = 0 and account_type = 'Receivable'
		group by against_voucher_type, against_voucher_no having sum(amount) < -0.009""", (customer,), as_dict=True)
	pes = [r.vn for r in rows if r.vt == "Payment Entry"]
	so_of, pe_info = {}, {}
	if pes:
		for x in frappe.db.sql("""select r.parent, r.reference_name from `tabPayment Entry Reference` r
			join `tabSales Order` so on so.name = r.reference_name
			where r.parenttype = 'Payment Entry' and r.reference_doctype = 'Sales Order' and r.parent in %(p)s
				and so.docstatus = 1 and so.status not in ('Completed', 'Closed', 'Cancelled')""", {"p": pes}, as_dict=True):
			so_of[x.parent] = x.reference_name
		for x in frappe.get_all("Payment Entry", filters={"name": ["in", pes]}, fields=["name", "project", "posting_date", "reference_no"]):
			pe_info[x.name] = x
	out = []
	for r in rows:
		pe = pe_info.get(r.vn) or {}
		so = so_of.get(r.vn)
		project = pe.get("project") or (frappe.db.get_value("Sales Order", so, "project") if so else None)
		open_project = bool(project) and frappe.db.get_value("Project", project, "status") == "Open"
		kind = "advance" if (so or open_project) else "credit"
		out.append(frappe._dict(vt=r.vt, vn=r.vn, amount=flt(-flt(r.amt), 2), kind=kind,
			project=project if kind == "advance" else None, so=so,
			date=pe.get("posting_date") or frappe.db.get_value(r.vt, r.vn, "posting_date"), ref=pe.get("reference_no")))
	return out


def _customer_credit(customer, vouchers=False):
	"""loose: the customer's money not tied to anything (shown as Credit, can go on any of his bills), even when he owes
	more than that on another bill; free: the part of it that can be paid back to him; advance: paid for an open project; open: both, what can go on a bill; net: what we owe him after all his bills."""
	bal = flt(frappe.db.sql("""select sum(debit - credit) from `tabGL Entry`
		where party_type = 'Customer' and party = %s and is_cancelled = 0""", (customer,))[0][0])
	vs = _credit_vouchers(customer)
	free = flt(sum(v.amount for v in vs if v.kind == "credit"), 2)
	adv = flt(sum(v.amount for v in vs if v.kind == "advance"), 2)
	net = max(flt(-bal, 2), 0)
	out = {"open": flt(free + adv, 2), "loose": free, "free": min(free, net), "advance": adv, "net": net,
		"projects": sorted({v.project for v in vs if v.project})}
	if vouchers:
		out["vouchers"] = [{"vt": v.vt, "vn": v.vn, "amount": v.amount, "kind": v.kind, "project": v.project,
			"date": str(v.date or ""), "ref": v.ref} for v in vs]
	return out


def _reconcile(customer, company, account, target, only=None):
	"""ERPNext's Payment Reconciliation: put the customer's unused money on `target` (a bill, or the Payment Entry
	that paid money back); `only` limits which vouchers' money is used. Returns the amount put on it."""
	prev = frappe.flags.ignore_permissions
	frappe.flags.ignore_permissions = True
	try:
		pr = frappe.get_doc("Payment Reconciliation")
		pr.company = company
		pr.party_type = "Customer"
		pr.party = customer
		pr.receivable_payable_account = account
		pr.get_unreconciled_entries()
		inv = [x.as_dict() for x in pr.invoices if x.invoice_number == target]
		pay = [x.as_dict() for x in pr.payments if only is None or x.reference_name in only]
		if not inv or not pay:
			return 0
		pr.allocate_entries({"payments": pay, "invoices": inv})
		amt = flt(sum(flt(a.allocated_amount) for a in pr.allocation), 2)
		if amt > 0:
			pr.reconcile()
		return amt
	finally:
		frappe.flags.ignore_permissions = prev


@frappe.whitelist()
def customer_credit(customer):
	_check_role()
	return _customer_credit(customer, vouchers=_is_owner())


@frappe.whitelist()
def adjust_credit(invoice):
	"""Put the customer's credit (extra payments, advances, returns) on this bill. No new money comes in."""
	_check_role()
	si = frappe.get_doc("Sales Invoice", invoice)
	if si.docstatus != 1 or si.is_return:
		frappe.throw(_("Pehle bill submit karein."))
	if flt(si.outstanding_amount) <= 0.009:
		frappe.throw(_("Is bill par kuch baqi nahi."))
	use = {v.vn for v in _credit_vouchers(si.customer) if v.kind == "credit" or (si.project and v.project == si.project)}
	if not use:
		frappe.throw(_("Is customer ka koi credit nahi."))
	amt = _reconcile(si.customer, si.company, si.debit_to, si.name, only=use)
	if not amt:
		frappe.throw(_("Credit is bill par nahi lag saka."))
	if not _is_owner():
		_notify_owners(_("{0} ne customer ka credit bill par lagaya: Rs {1} - {2} ({3})").format(
			_user_label(frappe.session.user), frappe.utils.fmt_money(amt, precision=0), si.customer_name, si.name),
			"Sales Invoice", si.name)
	return {"adjusted": amt, "outstanding": flt(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount")),
		"credit": _customer_credit(si.customer)}


@frappe.whitelist()
def refund_credit(customer, mode, amount, reference=None, posting_date=None, image=None):
	"""Owner only: pay the customer's credit back (cash or bank). A Payment Entry (Pay) is made and matched with
	the money it pays back, so the credit goes down by that much."""
	_check_role()
	if not _is_owner():
		frappe.throw(_("Paise wapis sirf owner bhej sakta hai."), frappe.PermissionError)
	if not customer or not frappe.db.exists("Customer", customer):
		frappe.throw(_("Customer chunein."))
	amount = flt(amount, 2)
	c = _customer_credit(customer)
	room = c["free"]
	if amount <= 0:
		frappe.throw(_("Amount likhein."))
	if amount > room + 0.01:
		frappe.throw(_("Customer ka credit sirf Rs {0} hai.").format(frappe.utils.fmt_money(room, precision=0)))
	reference = (reference or "").strip()
	if mode == "online":
		if not reference:
			frappe.throw(_("Online payment ka Reference / Transaction ID likhna zaroori hai."))
		dup = frappe.db.get_value("Payment Entry", {"reference_no": reference, "docstatus": ["<", 2], "paid_from": BANK_ACCOUNT}, "name")
		if dup:
			frappe.throw(_("Ye Reference ID pehle hi ek payment mein lagi hai: {0}").format(dup))
		paid_from, mop = BANK_ACCOUNT, ("Wire Transfer" if frappe.db.exists("Mode of Payment", "Wire Transfer") else None)
		on = frappe.utils.getdate(posting_date) if posting_date else frappe.utils.getdate(nowdate())
		if on > frappe.utils.getdate(nowdate()):
			frappe.throw(_("Slip ki date aage ki nahi ho sakti."))
	elif mode == "cash":
		paid_from, mop = MAIN_CASH, "Cash"
		on = frappe.utils.getdate(nowdate())
	else:
		frappe.throw(_("Cash ya Online chunein."))
	company = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company")
	account = frappe.db.get_value("Payment Ledger Entry", {"party_type": "Customer", "party": customer, "delinked": 0,
		"account_type": "Receivable"}, "account") or frappe.get_cached_value("Company", company, "default_receivable_account")
	cc = VENEER_CC if frappe.db.exists("Cost Center", VENEER_CC) else None
	name = frappe.db.get_value("Customer", customer, "customer_name") or customer
	pe = frappe.get_doc({
		"doctype": "Payment Entry", "payment_type": "Pay", "company": company, "posting_date": on,
		"mode_of_payment": mop, "party_type": "Customer", "party": customer,
		"paid_from": paid_from, "paid_to": account, "paid_amount": amount, "received_amount": amount,
		"reference_no": reference or None, "reference_date": on if reference else None, "cost_center": cc,
		"custom_remarks": 1,
		"remarks": "{0} Credit wapis: Rs {1} {2} ko {3} diye - by {4}".format(SCAN_TAG, frappe.utils.fmt_money(amount, precision=0),
			name, "cash" if mode == "cash" else "bank se", _user_label(frappe.session.user)),
	})
	pe.flags.ignore_permissions = True
	pe.insert()
	_save_picture(image, None, "Payment Entry", pe.name)
	pe.submit()
	_reconcile(customer, company, account, pe.name, only={v.vn for v in _credit_vouchers(customer) if v.kind == "credit"})
	return {"name": pe.name, "credit": _customer_credit(customer)}


@frappe.whitelist()
def link_targets(customer):
	"""Owner: where a customer's loose money can be joined - his bills with money due, and his open projects."""
	_check_role()
	bills = frappe.get_all("Sales Invoice", filters={"customer": customer, "docstatus": 1, "is_return": 0, "outstanding_amount": [">", 0.99]},
		fields=["name", "posting_date", "outstanding_amount", "project"], order_by="posting_date asc")
	projects = frappe.db.sql("""select distinct p.name, p.project_name from `tabProject` p
		left join `tabSales Order` so on so.project = p.name and so.docstatus = 1
		where p.status = 'Open' and (p.customer = %(c)s or so.customer = %(c)s) order by p.creation desc""", {"c": customer}, as_dict=True)
	return {"bills": bills, "projects": projects}


@frappe.whitelist()
def link_credit(voucher_type, voucher, target_type, target):
	"""Owner: join a customer's loose money with one of his bills (it is put on the bill) or one of his open
	projects (the payment is tagged with the project, so it counts as that project's advance)."""
	_check_role()
	if not _is_owner():
		frappe.throw(_("Ye sirf owner kar sakta hai."), frappe.PermissionError)
	if voucher_type == "Payment Entry":
		customer = frappe.db.get_value("Payment Entry", voucher, "party")
	elif voucher_type == "Sales Invoice":
		customer = frappe.db.get_value("Sales Invoice", voucher, "customer")
	elif voucher_type == "Journal Entry":
		customer = frappe.db.get_value("Journal Entry Account", {"parent": voucher, "party_type": "Customer"}, "party")
	else:
		customer = None
	if not customer:
		frappe.throw(_("Ye entry kisi customer ki nahi."))
	v = next((x for x in _credit_vouchers(customer) if x.vt == voucher_type and x.vn == voucher), None)
	if not v:
		frappe.throw(_("Is entry mein koi bacha hua paisa nahi."))
	if target_type == "Sales Invoice":
		si = frappe.get_doc("Sales Invoice", target)
		if si.customer != customer or si.docstatus != 1 or flt(si.outstanding_amount) <= 0.009:
			frappe.throw(_("Ye bill is customer ka nahi, ya is par kuch baqi nahi."))
		amt = _reconcile(customer, si.company, si.debit_to, si.name, only={voucher})
		if not amt:
			frappe.throw(_("Ye paisa is bill par nahi lag saka."))
		msg = _("Rs {0} bill {1} par lag gaye").format(frappe.utils.fmt_money(amt, precision=0), si.name)
	elif target_type == "Project":
		if frappe.db.get_value("Project", target, "status") != "Open":
			frappe.throw(_("Project open nahi."))
		sos = _project_sos(target)
		if not any(so.customer == customer for so in sos):
			frappe.throw(_("Ye project is customer ka nahi."))
		# the project's submitted bills with money due take it first; what is left becomes the project's advance
		put = 0
		for b in frappe.get_all("Sales Invoice", filters={"project": target, "customer": customer, "docstatus": 1, "is_return": 0,
				"outstanding_amount": [">", 0.009]}, fields=["name", "company", "debit_to"], order_by="posting_date asc"):
			put += _reconcile(customer, b.company, b.debit_to, b.name, only={voucher})
		left = flt(v.amount - put, 2)
		tagged = 0
		if left > 0.99:
			if voucher_type != "Payment Entry":
				if not put:
					frappe.throw(_("Is project ka koi bill baqi nahi; return / journal ka paisa sirf bill par lag sakta hai."))
			else:
				frappe.db.set_value("Payment Entry", voucher, "project", target, update_modified=False)
				frappe.db.sql("""update `tabGL Entry` set project = %s where voucher_type = 'Payment Entry' and voucher_no = %s""", (target, voucher))
				tagged = left
		frappe.get_doc(voucher_type, voucher).add_comment("Comment", "{0} Project {1} se joda by {2}".format(
			SCAN_TAG, target, _user_label(frappe.session.user)))
		amt = flt(put + tagged, 2)
		msg = _("Rs {0} project {1} se jud gaye").format(frappe.utils.fmt_money(amt, precision=0), target)
	else:
		frappe.throw(_("Bill ya project chunein."))
	return {"message": msg, "credit": _customer_credit(customer, vouchers=True)}


@frappe.whitelist()
def project_payment_target(project):
	"""Owner: where a payment for this project goes - its submitted bills that still have money due, or (no bill
	submitted yet) an advance against the project's Sales Order."""
	_check_role()
	if not _is_owner():
		frappe.throw(_("Project ki payment sirf owner daal sakta hai."), frappe.PermissionError)
	bills = frappe.get_all("Sales Invoice", filters={"project": project, "docstatus": 1, "is_return": 0, "outstanding_amount": [">", 0.99]},
		fields=["name", "customer", "customer_name", "outstanding_amount", "rounded_total", "grand_total", "posting_date"],
		order_by="posting_date asc")
	if bills:
		return {"kind": "bill", "bills": [{"name": b.name, "customer": b.customer, "customer_name": b.customer_name,
			"outstanding": flt(b.outstanding_amount), "pending_amount": _pending_total(b.name),
			"total": flt(b.rounded_total or b.grand_total), "date": str(b.posting_date)} for b in bills]}
	sos = _project_sos(project)
	money = _project_money(project, sos)
	if not sos or money["due"] <= 0.99:
		frappe.throw(_("Is project par kuch baqi nahi."))
	so = ([s for s in sos if flt(s.per_billed) < 99.99] or sos)[0]
	return {"kind": "advance", "sales_order": so.name, "customer": so.customer, "customer_name": so.customer_name,
		"due": money["due"], "project": project}


@frappe.whitelist()
def record_advance(sales_order, mode, amount, reference=None, image=None, posting_date=None):
	"""Money for a project whose bill is not submitted yet - an advance against its Sales Order (whatever is
	more than the order's remaining value stays as the project's advance). The owner's is booked at once; anyone
	else's (e.g. an advance taken while making the project) waits as a draft until the owner confirms it."""
	_check_role()
	from erpnext.accounts.party import get_party_account

	so = frappe.get_doc("Sales Order", sales_order)
	amount = flt(amount)
	if so.docstatus != 1 or amount <= 0:
		frappe.throw(_("Amount likhein."))
	due = _project_money(so.project)["due"] if so.project else flt(so.rounded_total or so.grand_total) - flt(so.advance_paid)
	if amount > due + 0.99:
		frappe.throw(_("Amount ({0}) project ke baqi ({1}) se zyada hai.").format(amount, flt(due, 2)))
	reference = (reference or "").strip()
	if mode == "online":
		if not reference:
			frappe.throw(_("Online payment ka Reference / Transaction ID likhna zaroori hai."))
		dup = frappe.db.get_value("Payment Entry", {"reference_no": reference, "docstatus": ["<", 2], "paid_to": BANK_ACCOUNT}, "name")
		if dup:
			frappe.throw(_("Ye Reference ID pehle hi ek payment mein lagi hai: {0}").format(dup))
		paid_to, mop = BANK_ACCOUNT, ("Wire Transfer" if frappe.db.exists("Mode of Payment", "Wire Transfer") else None)
		on = frappe.utils.getdate(posting_date) if posting_date else frappe.utils.getdate(nowdate())
		if on > frappe.utils.getdate(nowdate()):
			frappe.throw(_("Slip ki date aage ki nahi ho sakti."))
	elif mode == "cash":
		paid_to, mop, on = MAIN_CASH, "Cash", frappe.utils.getdate(nowdate())
	else:
		frappe.throw(_("Cash ya Online chunein."))
	room = max(flt(so.rounded_total or so.grand_total) - flt(so.advance_paid), 0)
	alloc = flt(min(amount, room), 2)
	cc = VENEER_CC if frappe.db.exists("Cost Center", VENEER_CC) else None
	pe = frappe.get_doc({
		"doctype": "Payment Entry", "payment_type": "Receive", "company": so.company, "posting_date": on,
		"mode_of_payment": mop, "party_type": "Customer", "party": so.customer,
		"paid_from": get_party_account("Customer", so.customer, so.company), "paid_to": paid_to,
		"paid_amount": amount, "received_amount": amount, "project": so.project or None,
		"reference_no": reference or None, "reference_date": on if reference else None, "cost_center": cc,
		"custom_remarks": 1,
		"remarks": "{0} {1} advance for {2} ({3}{4}) - received by {5}".format(SCAN_TAG, mode.title(), so.name, so.customer_name,
			", " + so.project if so.project else "", _user_label(frappe.session.user)),
		"references": [{"reference_doctype": "Sales Order", "reference_name": so.name, "allocated_amount": alloc}] if alloc > 0 else [],
	})
	pe.flags.ignore_permissions = True
	pe.insert()
	_save_picture(image, None, "Payment Entry", pe.name)
	if _is_owner():
		pe.submit()
		status = "booked"
	else:
		status = "pending"
		_notify_owners(_("Confirm karein: {0} ne {1} Rs {2} advance liya - {3} ({4}{5})").format(
			_user_label(frappe.session.user), "Cash" if mode == "cash" else "Online", frappe.utils.fmt_money(amount, precision=0),
			so.customer_name, so.name, ", " + so.project if so.project else ""), "Payment Entry", pe.name)
	return {"name": pe.name, "status": status, "outstanding": _project_due(so.project) if so.project else flt(due - amount, 2)}


@frappe.whitelist()
def project_discount(project, amount, submit_draft=0):
	"""Owner: a discount on a project, taken off its submitted bills (oldest first). Bills are always submitted at
	full value; with submit_draft the project's draft bills are submitted first."""
	_check_role()
	if not _is_owner():
		frappe.throw(_("Discount sirf owner de sakta hai."), frappe.PermissionError)
	amount = flt(amount, 2)
	if amount <= 0:
		frappe.throw(_("Discount ki raqam likhein."))
	if cint(submit_draft):
		for d in frappe.get_all("Sales Invoice", filters={"project": project, "docstatus": 0, "is_return": 0}, pluck="name"):
			si = frappe.get_doc("Sales Invoice", d)
			si.set_posting_time = 1
			si.submit()
	bills = frappe.get_all("Sales Invoice", filters={"project": project, "docstatus": 1, "is_return": 0, "outstanding_amount": [">", 0.99]},
		fields=["name", "outstanding_amount"], order_by="posting_date asc")
	room = sum(flt(b.outstanding_amount) - _pending_total(b.name) for b in bills)
	if not bills:
		if frappe.db.exists("Sales Invoice", {"project": project, "docstatus": 0, "is_return": 0}):
			frappe.throw(_("Is project ka bill abhi Draft hai. Pehle bill submit hoga, phir discount lagega."), title=_("Bill draft hai"))
		frappe.throw(_("Is project ka koi bill nahi jis par discount lag sake."))
	if amount > room + 0.99:
		frappe.throw(_("Discount ({0}) bill ke baqi ({1}) se zyada hai.").format(amount, flt(room, 2)))
	left, made = amount, []
	for b in bills:
		if left <= 0.005:
			break
		take = flt(min(left, flt(b.outstanding_amount) - _pending_total(b.name)), 2)
		if take <= 0.005:
			continue
		made.append(_discount_only(frappe.get_doc("Sales Invoice", b.name), take)["name"])
		left = flt(left - take, 2)
	return {"entries": made, "due": _project_due(project)}


def _discount_only(si, discount, image=None):
	"""No money now, only a discount on what is left: Discount Account Dr, customer Cr against the bill."""
	cc = VENEER_CC if frappe.db.exists("Cost Center", VENEER_CC) else frappe.get_cached_value("Company", si.company, "cost_center")
	je = frappe.get_doc({
		"doctype": "Journal Entry", "voucher_type": "Journal Entry", "company": si.company, "posting_date": nowdate(),
		"user_remark": "{0} Discount on {1} ({2}) - by {3}".format(SCAN_TAG, si.name, si.customer_name, _user_label(frappe.session.user)),
		"accounts": [
			{"account": DISCOUNT_ACCOUNT, "debit_in_account_currency": discount, "cost_center": cc},
			{"account": si.debit_to, "party_type": "Customer", "party": si.customer, "credit_in_account_currency": discount,
				"reference_type": "Sales Invoice", "reference_name": si.name, "cost_center": cc},
		],
	})
	je.flags.ignore_permissions = True
	je.insert()
	_save_picture(image, None, "Journal Entry", je.name)
	if _is_owner():
		je.submit()
		status = "booked"
	else:
		status = "pending"
		_notify_owners(_("Confirm karein: {0} ne discount diya Rs {1} - {2} ({3})").format(
			_user_label(frappe.session.user), frappe.utils.fmt_money(discount, precision=0), si.customer_name, si.name),
			"Journal Entry", je.name)
	return {"name": je.name, "status": status,
		"outstanding": flt(frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"))}


def _pending_doc(name):
	"""A pending entry from Veneer Scan: a draft Payment Entry, or a draft discount Journal Entry."""
	dt = "Journal Entry" if frappe.db.exists("Journal Entry", name) else "Payment Entry"
	doc = frappe.get_doc(dt, name)
	tag = doc.user_remark if dt == "Journal Entry" else doc.remarks
	if doc.docstatus != 0 or not (tag or "").startswith(SCAN_TAG):
		frappe.throw(_("Ye entry confirm ke liye pending nahi."))
	return doc


@frappe.whitelist()
def pending_payments():
	"""Owner: everything waiting for him, with a total per person. Others: only what they entered themselves."""
	_check_role()
	owner = _is_owner()
	where = "p.docstatus = 0 and p.remarks like %s"
	args = [SCAN_TAG + "%"]
	if not owner:
		where += " and p.owner = %s"
		args.append(frappe.session.user)
	rows = []
	for r in _pe_rows(where, args):
		same = next((d for d in rows if d["name"] == r.name), None)
		if same:  # one payment for several bills is one line, its money counted once
			same["invoice"] = ", ".join(x for x in (same["invoice"], r.invoice) if x)
		else:
			rows.append(_pe_dict(r))
	rows += [_je_dict(r) for r in _je_rows("j.docstatus = 0" + ("" if owner else " and j.owner = %s"), [] if owner else [frappe.session.user])]
	returns = []
	rf = {"is_return": 1, "docstatus": 0, "remarks": ["like", SCAN_TAG + "%"]}
	if not owner:
		rf["owner"] = frappe.session.user
	for d in frappe.get_all("Sales Invoice", filters=rf, order_by="creation desc",
			fields=["name", "return_against", "customer_name", "grand_total", "rounded_total", "owner", "posting_date", "remarks"]):
		m = re.search(r"refund:(\w+)", d.remarks or "")
		lines = []
		for it in frappe.get_all("Sales Invoice Item", filters={"parent": d.name, "parenttype": "Sales Invoice"},
				fields=["item_name", "item_code", "batch_no", "custom_pieces", "stock_qty"], order_by="idx asc"):
			b = frappe.db.get_value("Batch", it.batch_no, "custom_bundle_no") if it.batch_no else None
			lines.append("{0}{1} {2} pcs".format(("#" + b + " ") if b else "", _wood(it.item_name or it.item_code), frappe.format(_row_pieces(it))))
		returns.append({"name": d.name, "against": d.return_against, "party": d.customer_name, "by": _user_label(d.owner),
			"date": str(d.posting_date), "amount": abs(flt(d.rounded_total or d.grand_total)),
			"refund": m.group(1) if m else "bill", "lines": lines})
	old = []
	if owner:
		cutoff = frappe.utils.add_days(nowdate(), -3)
		for d in frappe.db.sql("""select s.name, s.customer_name as party, date(s.creation) as d, sum(i.stock_qty) as sqft,
				sum(ifnull(i.custom_pieces, 0)) as pcs
			from `tabSales Invoice` s join `tabSales Invoice Item` i on i.parent = s.name
			where s.docstatus = 0 and s.is_return = 0 and s.update_stock = 1 and ifnull(i.batch_no, '') != ''
				and date(s.creation) <= %s group by s.name order by s.creation""", (cutoff,), as_dict=True):
			old.append({"doctype": "Sales Invoice", "name": d.name, "party": d.party, "date": str(d.d), "pieces": flt(d.pcs, 1), "sqft": flt(d.sqft, 2),
				"can_delete": not _is_project_sale(frappe.get_doc("Sales Invoice", d.name))})
		for d in frappe.db.sql("""select w.name, w.project as party, date(w.creation) as d, sum(b.sqft) as sqft, sum(b.pieces) as pcs
			from `tabWork Order` w join `tabWork Order Bundle` b on b.parent = w.name and b.parenttype = 'Work Order'
			where (w.docstatus = 0 or (w.docstatus = 1 and w.status = 'Not Started')) and date(w.creation) <= %s
			group by w.name order by w.creation""", (cutoff,), as_dict=True):
			old.append({"doctype": "Work Order", "name": d.name, "party": d.party, "date": str(d.d), "pieces": flt(d.pcs, 1), "sqft": flt(d.sqft, 2)})
	people = {}
	for d in rows:
		if d["mode"] == "cash":  # cash taken minus cash given back on returns = what he owes the owner
			sign = 1 if d["type"] == "Receive" else -1
			people[d["by"]] = flt(people.get(d["by"], 0) + sign * d["amount"], 2)
	deliveries = []
	if owner:
		for t in frappe.get_all("ToDo", filters={"status": "Open", "reference_type": "Project", "description": ["like", DELIVERY_TAG + "%"]},
				fields=["name", "reference_name", "assigned_by", "creation", "description"], order_by="creation desc"):
			sos = _project_sos(t.reference_name)
			deliveries.append({"todo": t.name, "project": t.reference_name, "party": sos[0].customer_name if sos else "",
				"by": _user_label(t.assigned_by), "date": str(t.creation)[:10], "due": _project_due(t.reference_name)})
	return {"owner": owner, "rows": rows, "cash_by_person": people, "returns": returns, "old_drafts": old,
		"deliveries": deliveries}


@frappe.whitelist()
def confirm_payment(payment):
	"""Owner only: cash received / online checked in the bank -> book the payment."""
	_check_role()
	if not _is_owner():
		frappe.throw(_("Sirf owner confirm kar sakta hai."), frappe.PermissionError)
	pe = _pending_doc(payment)
	if pe.doctype == "Journal Entry":
		pe.flags.ignore_permissions = True
		pe.submit()
		_notify_user(pe.owner, _("Owner ne discount confirm kar diya: {0}, Rs {1}").format(
			pe.name, frappe.utils.fmt_money(pe.total_debit, precision=0)), "Journal Entry", pe.name)
		return {"name": pe.name}
	if _pe_mode(pe.paid_to, pe.paid_from, pe.payment_type) == "cash":
		pe.posting_date = nowdate()  # cash is in the company's hands from today
	pe.set_posting_time = 1
	pe.save()
	pe.submit()
	_notify_user(pe.owner, _("Owner ne payment confirm kar di: {0}, Rs {1}").format(pe.name, frappe.utils.fmt_money(pe.paid_amount, precision=0)),
		"Payment Entry", pe.name)
	return {"name": pe.name}


@frappe.whitelist()
def reject_payment(payment, reason=None):
	"""Owner only: throw away a pending payment (wrong amount, money not received ...)."""
	_check_role()
	if not _is_owner():
		frappe.throw(_("Sirf owner reject kar sakta hai."), frappe.PermissionError)
	pe = _pending_doc(payment)
	if pe.doctype == "Journal Entry":
		creator, amount = pe.owner, pe.total_debit
		invoice = next((a.reference_name for a in pe.accounts if a.reference_type == "Sales Invoice"), None)
	else:
		creator, amount = pe.owner, pe.paid_amount
		invoice = pe.references[0].reference_name if pe.references else None
	frappe.delete_doc(pe.doctype, pe.name, ignore_permissions=True)
	_notify_user(creator, _("Owner ne payment reject ki: Rs {0}{1}{2}").format(frappe.utils.fmt_money(amount, precision=0),
		(" (" + invoice + ")") if invoice else "", (" - " + reason) if reason else ""), "Sales Invoice", invoice)
	return {"ok": True}


# ---------------------------------------------------------------- print helper

def qr_svg(text, scale=4):
	"""QR code of `text` as an SVG data URI, for print formats: <img src="{{ qr_svg(doc.name) }}">."""
	import pyqrcode

	q = pyqrcode.create(str(text or ""), error="M")
	buf = io.BytesIO()
	q.svg(buf, scale=scale, quiet_zone=1, xmldecl=False, svgns=True, omithw=True)
	return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()
