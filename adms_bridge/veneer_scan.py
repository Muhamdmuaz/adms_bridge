"""Veneer Scan (v0.15.1): scan a veneer bundle's sticker and send pieces to a project's Work Order or to a sale.

The "Veneer Scan" desk page (/app/veneer-scan) calls the methods below.

- A bundle is a Batch (its name is the bundle ID printed on the sticker, also as a QR code).
- Pieces already put on a draft (or not yet started) Work Order, or on a draft Sales Invoice that updates
  stock, count as reserved: they are not offered again.
- Project: the pieces go into that Sales Order line's draft Work Order ("Veneer Bundles Used" table and the
  Required Items), which is created from the Sales Order when it does not exist yet. A submitted Work Order
  is never changed from here.
- Sale: a draft Sales Invoice is made for the customer with one row per bundle; the rate is left for the owner.
"""
import base64
import io
import json
import re

import frappe
from frappe import _
from frappe.utils import cint, flt, nowdate, strip_html

ALLOWED_ROLES = ("System Manager", "Stock User", "Stock Manager", "Manufacturing User", "Manufacturing Manager")
VENEER_CC = "Veneer Department - UTPL"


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
		where i.batch_no = %s and s.docstatus = 0 and s.update_stock = 1
		group by s.name""",
		(batch,),
	):
		if r[0] != exclude:
			out.append({"doctype": "Sales Invoice", "name": r[0], "sqft": flt(r[1], 3)})
	return out


def _bundle_info(code, exclude=None):
	bid = _bundle_id(code)
	b = frappe.db.get_value(
		"Batch",
		bid,
		["name", "item", "disabled", "custom_bundle_no", "custom_length_in", "custom_width_in",
			"custom_pieces", "custom_piece_sqft", "manufacturing_date"],
		as_dict=True,
	)
	if not b:
		frappe.throw(_("Bundle {0} ERP mein nahi mila.").format(frappe.bold(code)))
	item = frappe.db.get_value("Item", b.item, ["item_name", "stock_uom", "has_batch_no"], as_dict=True) or {}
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
	return frappe._dict(
		bundle_id=b.name,
		item_code=b.item,
		item_name=item.get("item_name") or b.item,
		stock_uom=item.get("stock_uom") or "SQFT",
		bundle_no=b.custom_bundle_no or "",
		L=flt(b.custom_length_in, 3),
		W=flt(b.custom_width_in, 3),
		psq=psq,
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
	return [t.strip() for t in strip_html(desc).splitlines() if t.strip()]


# ---------------------------------------------------------------- API used by the page

@frappe.whitelist()
def get_bundle(code):
	_check_role()
	info = _bundle_info(code)
	if info.disabled:
		frappe.throw(_("Bundle {0} disabled hai.").format(info.bundle_id))
	return info


@frappe.whitelist()
def open_projects(txt=None):
	_check_role()
	txt = (txt or "").strip().lower()
	projects = frappe.get_all(
		"Project",
		filters={"status": "Open"},
		fields=["name", "project_name", "creation"],
		order_by="creation desc",
		limit_page_length=200,
	)
	out = []
	for p in projects:
		sos = frappe.get_all(
			"Sales Order",
			filters={"project": p.name, "docstatus": 1, "status": ["not in", ["Closed", "Completed"]]},
			fields=["name", "customer", "customer_name", "transaction_date"],
			order_by="transaction_date asc",
		)
		if not sos:
			continue
		hay = " ".join([p.name, p.project_name or ""] + [f"{s.customer} {s.customer_name}" for s in sos]).lower()
		if txt and txt not in hay:
			continue
		lines = []
		for s in sos:
			for it in frappe.get_all(
				"Sales Order Item",
				filters={"parent": s.name, "parenttype": "Sales Order"},
				fields=["name", "item_code", "description", "qty", "uom", "bom_no"],
				order_by="idx asc",
			):
				bom = it.bom_no or frappe.db.get_value("Item", it.item_code, "default_bom")
				wos = frappe.get_all(
					"Work Order",
					filters={"sales_order_item": it.name, "docstatus": ["<", 2]},
					fields=["name", "docstatus", "status"],
				)
				bundles = []
				for w in wos:
					bundles += frappe.get_all(
						"Work Order Bundle",
						filters={"parent": w.name, "parenttype": "Work Order"},
						fields=["item_code", "bundle_id", "bundle_no", "pieces", "sqft"],
						order_by="idx asc",
					)
				lines.append(
					{
						"so": s.name,
						"so_item": it.name,
						"item_code": it.item_code,
						"text": _lines_text(it.description),
						"qty": flt(it.qty, 3),
						"uom": it.uom,
						"can_scan": bool(bom),
						"work_orders": [
							{"name": w.name, "docstatus": w.docstatus, "status": w.status} for w in wos
						],
						"bundles": bundles,
					}
				)
		out.append(
			{
				"project": p.name,
				"project_name": p.project_name,
				"customer": sos[0].customer,
				"customer_name": sos[0].customer_name,
				"date": str(sos[0].transaction_date),
				"sales_orders": [s.name for s in sos],
				"lines": lines,
			}
		)
		if len(out) >= 40:
			break
	return out


@frappe.whitelist()
def customers(txt=None):
	_check_role()
	txt = (txt or "").strip()
	or_filters = None
	if txt:
		or_filters = [["name", "like", f"%{txt}%"], ["customer_name", "like", f"%{txt}%"], ["mobile_no", "like", f"%{txt}%"]]
	return frappe.get_list(
		"Customer",
		filters={"disabled": 0},
		or_filters=or_filters,
		fields=["name", "customer_name", "mobile_no"],
		order_by="modified desc",
		limit_page_length=25,
	)


def _clean_lines(lines, exclude=None):
	"""Merge repeated bundles, re-check what is left and work out SQFT on the server."""
	if isinstance(lines, str):
		lines = json.loads(lines)
	merged = {}
	order = []
	for ln in lines or []:
		bid = _bundle_id(ln.get("bundle_id"))
		pcs = flt(ln.get("pieces"))
		if pcs <= 0:
			continue
		if bid not in merged:
			merged[bid] = 0
			order.append(bid)
		merged[bid] += pcs
	if not order:
		frappe.throw(_("Koi bundle ya pieces nahi diye."))
	out = []
	bad = []
	for bid in order:
		info = _bundle_info(bid, exclude)
		pcs = merged[bid]
		if info.disabled:
			bad.append(_("Bundle {0} disabled hai.").format(bid))
			continue
		if pcs > flt(info.avail_pieces) + 0.05:
			bad.append(
				_("Bundle {0}: {1} pieces likhe, sirf {2} bache hain.").format(
					info.bundle_no or bid, frappe.format(pcs), frappe.format(info.avail_pieces)
				)
			)
			continue
		info.pieces = pcs
		info.sqft = _sqft_for(info, pcs)
		out.append(info)
	if bad:
		frappe.throw("<br>".join(bad))
	return out


def _wood(item_name):
	return re.sub(r"\s*\(Old\)\s*$", "", item_name or "")


@frappe.whitelist()
def save(purpose, lines, customer=None, so_item=None):
	"""purpose 'project' (with so_item = Sales Order Item name) or 'sale' (with customer)."""
	_check_role()
	if purpose == "sale":
		return _save_sale(customer, lines)
	if purpose == "project":
		return _save_project(so_item, lines)
	frappe.throw(_("Purpose galat hai."))


def _save_sale(customer, lines):
	if not customer or not frappe.db.exists("Customer", customer):
		frappe.throw(_("Customer chunein."))
	picks = _clean_lines(lines)
	company = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company")
	si = frappe.new_doc("Sales Invoice")
	si.customer = customer
	si.company = company
	si.posting_date = nowdate()
	si.due_date = nowdate()
	si.update_stock = 1
	si.set_warehouse = picks[0].warehouse
	if frappe.db.exists("Cost Center", VENEER_CC):
		si.cost_center = VENEER_CC
	for p in picks:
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
				frappe.utils.escape_html(_wood(p.item_name)), p.L, p.W, p.pieces, p.sqft
			),
		}
		if frappe.db.exists("Cost Center", VENEER_CC):
			row["cost_center"] = VENEER_CC
		si.append("items", row)
	si.insert()
	return {"doctype": "Sales Invoice", "name": si.name, "lines": [(p.bundle_id, p.pieces, p.sqft) for p in picks]}


def _save_project(so_item, lines):
	so_name = frappe.db.get_value("Sales Order Item", so_item, "parent") if so_item else None
	if not so_name:
		frappe.throw(_("Project ki line chunein."))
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
	picks = _clean_lines(lines)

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
		row = next((b for b in wo.custom_bundles if b.bundle_id == p.bundle_id), None)
		if row:
			row.pieces = flt(row.pieces) + p.pieces
			row.sqft = flt(flt(row.sqft) + p.sqft, 3)
		else:
			wo.append(
				"custom_bundles",
				{
					"item_code": p.item_code,
					"bundle_id": p.bundle_id,
					"bundle_no": p.bundle_no,
					"size": "{0:g} x {1:g}".format(p.L, p.W),
					"pieces": p.pieces,
					"sqft": p.sqft,
					"warehouse": p.warehouse,
				},
			)
	totals = {}
	first_wh = {}
	for b in wo.custom_bundles:
		totals[b.item_code] = flt(totals.get(b.item_code, 0) + flt(b.sqft), 3)
		first_wh.setdefault(b.item_code, b.warehouse)
	for item_code, qty in totals.items():
		r = next((x for x in wo.required_items if x.item_code == item_code), None)
		if r:
			r.required_qty = qty
		else:
			it = frappe.db.get_value("Item", item_code, ["item_name", "stock_uom", "description"], as_dict=True)
			wo.append(
				"required_items",
				{
					"item_code": item_code,
					"item_name": it.item_name,
					"description": it.description,
					"stock_uom": it.stock_uom,
					"required_qty": qty,
					"source_warehouse": first_wh.get(item_code),
					"include_item_in_manufacturing": 1,
				},
			)
	wo.save()
	return {
		"doctype": "Work Order",
		"name": wo.name,
		"project": so.project,
		"lines": [(p.bundle_id, p.pieces, p.sqft) for p in picks],
	}


# ---------------------------------------------------------------- print helper

def qr_svg(text, scale=4):
	"""QR code of `text` as an SVG data URI, for print formats: <img src="{{ qr_svg(doc.name) }}">."""
	import pyqrcode

	q = pyqrcode.create(str(text or ""), error="M")
	buf = io.BytesIO()
	q.svg(buf, scale=scale, quiet_zone=1, xmldecl=False, svgns=True, omithw=True)
	return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()
