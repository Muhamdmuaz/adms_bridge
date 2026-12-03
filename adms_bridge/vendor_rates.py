"""Timber Terminal veneer rate list -> the "Timber Terminal" buying Price List (v0.14).

Timber Terminal (TT) keeps its rate list as an Excel file on Google Drive, shared by link. Once a day
(and on the "Sync from TT rate list" button) this downloads that file, reads the "Veneers" tab, where
every rate sits in the cell just right of its name ("Sapelli" | 54), and for every Item whose
"Timber Terminal Rate Name" (custom field tt_rate_name) matches one of those names, keeps that Item's
price in the "Timber Terminal" price list equal to TT's rate.

- Every changed rate is written as a comment on the price list (old -> new) and sent as a notification.
- An Item whose name is no longer found in the list is reported the same way; its price is left as is.
- If the file cannot be downloaded or read, nothing is changed and the failure is reported.

Optional site_config keys:
  tt_rate_file_id   Google Drive file id of the rate list (default: DEFAULT_FILE_ID)
  tt_rate_sheet     tab to read (default: "Veneers")
  tt_rate_notify    list of users to notify (default: every enabled System Manager)
"""
import io
import re

import frappe
from frappe.utils import flt, getdate, today
from frappe.utils.html_utils import escape_html

PRICE_LIST = "Timber Terminal"
DEFAULT_FILE_ID = "17ORcqARWnLECWzvpMPlsxgtfyi1jNiI8"
DEFAULT_SHEET = "Veneers"
DOWNLOAD_URL = "https://drive.google.com/uc?export=download&id={}"


def norm(text) -> str:
	"""Compare names without caring about case or extra spaces."""
	return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def as_rate(value):
	"""A positive number from a cell (number, or text such as ' 1,250 '), else None."""
	if isinstance(value, bool) or value is None:
		return None
	if isinstance(value, (int, float)):
		return float(value) if value > 0 else None
	if isinstance(value, str):
		txt = value.strip().replace(",", "")
		if re.fullmatch(r"\d+(\.\d+)?", txt):
			num = float(txt)
			return num if num > 0 else None
	return None


def parse_rates(content: bytes, sheet: str = DEFAULT_SHEET):
	"""Return ({normalized name: (name as written, rate)}, first date found in the tab or None)."""
	from openpyxl import load_workbook

	wb = load_workbook(io.BytesIO(content), data_only=True, read_only=True)
	ws = next((wb[n] for n in wb.sheetnames if norm(n) == norm(sheet)), None)
	if ws is None:
		raise ValueError('Tab "{}" not found in the rate list (tabs: {})'.format(sheet, ", ".join(wb.sheetnames)))
	rates = {}
	list_date = None
	for row in ws.iter_rows(values_only=True):
		cells = list(row)
		for i, value in enumerate(cells):
			if list_date is None and hasattr(value, "year") and hasattr(value, "month"):
				list_date = value
			if not isinstance(value, str) or not value.strip() or as_rate(value) is not None:
				continue
			if i + 1 < len(cells):
				rate = as_rate(cells[i + 1])
				if rate is not None:
					rates.setdefault(norm(value), (value.strip(), rate))
	wb.close()
	return rates, list_date


def download(file_id: str) -> bytes:
	import requests

	resp = requests.get(DOWNLOAD_URL.format(file_id), timeout=60)
	resp.raise_for_status()
	if not resp.content.startswith(b"PK"):  # an .xlsx file is a zip
		raise ValueError("The link did not return an Excel file. Is the rate list still shared by link?")
	return resp.content


def notify_users():
	users = frappe.conf.get("tt_rate_notify")
	if users:
		return list(users)
	managers = frappe.get_all("Has Role", filters={"role": "System Manager", "parenttype": "User"}, pluck="parent")
	return sorted(
		u for u in set(managers) if u not in ("Administrator", "Guest") and frappe.db.get_value("User", u, "enabled")
	)


def notify(subject: str, html: str):
	for user in notify_users():
		frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": user,
				"type": "Alert",
				"subject": subject,
				"email_content": html,
				"document_type": "Price List",
				"document_name": PRICE_LIST,
			}
		).insert(ignore_permissions=True)


def ensure_price_list():
	if not frappe.db.exists("Price List", PRICE_LIST):
		frappe.get_doc(
			{"doctype": "Price List", "price_list_name": PRICE_LIST, "buying": 1, "selling": 0, "enabled": 1}
		).insert(ignore_permissions=True)


def apply_rates(rates: dict, list_date=None):
	"""Bring the price list in line with `rates`. Returns (changes, missing, checked)."""
	ensure_price_list()
	valid_from = getdate(list_date) if list_date else getdate(today())
	changes, missing, checked = [], [], 0
	items = frappe.get_all(
		"Item",
		filters={"tt_rate_name": ["is", "set"], "disabled": 0},
		fields=["name", "tt_rate_name", "stock_uom"],
		order_by="name asc",
	)
	for item in items:
		hit = rates.get(norm(item.tt_rate_name))
		if not hit:
			missing.append("{} ({})".format(item.name, item.tt_rate_name))
			continue
		checked += 1
		written_as, new_rate = hit
		price = frappe.db.get_value(
			"Item Price",
			{"item_code": item.name, "price_list": PRICE_LIST},
			["name", "price_list_rate"],
			as_dict=True,
		)
		if price and abs(flt(price.price_list_rate) - new_rate) < 0.005:
			continue
		if price:
			doc = frappe.get_doc("Item Price", price.name)
		else:
			doc = frappe.new_doc("Item Price")
			doc.item_code = item.name
			doc.price_list = PRICE_LIST
			doc.uom = item.stock_uom
		doc.price_list_rate = new_rate
		doc.valid_from = valid_from
		doc.note = "TT rate list: {}".format(written_as)
		doc.save(ignore_permissions=True)
		changes.append((item.name, flt(price.price_list_rate) if price else None, new_rate))
	return changes, missing, checked


def report_html(changes, missing, checked, list_date=None):
	lines = []
	if list_date:
		lines.append("Rate list date: {}".format(frappe.utils.formatdate(list_date)))
	if changes:
		lines.append("<b>Rates changed ({}):</b>".format(len(changes)))
		for name, old, new in changes:
			lines.append("{}: {} &rarr; {}".format(name, "new" if old is None else "{:g}".format(old), "{:g}".format(new)))
	if missing:
		lines.append("<b>Not found in TT list ({}), price left as is:</b>".format(len(missing)))
		lines.extend(missing)
	lines.append("{} items checked.".format(checked))
	return "<br>".join(lines)


def sync():
	file_id = frappe.conf.get("tt_rate_file_id") or DEFAULT_FILE_ID
	sheet = frappe.conf.get("tt_rate_sheet") or DEFAULT_SHEET
	try:
		rates, list_date = parse_rates(download(file_id), sheet)
		if not rates:
			raise ValueError('No "name | rate" pairs found on the "{}" tab'.format(sheet))
	except Exception as exc:
		frappe.log_error(title="Timber Terminal rate sync failed", message=frappe.get_traceback())
		notify(
			"Timber Terminal rate sync failed",
			"The TT rate list could not be read: {}<br>No prices were changed.".format(escape_html(str(exc))),
		)
		return {"ok": False, "error": str(exc)}

	changes, missing, checked = apply_rates(rates, list_date)
	html = report_html(changes, missing, checked, list_date)
	if changes or missing:
		frappe.get_doc("Price List", PRICE_LIST).add_comment("Comment", html)
		subject = "Timber Terminal rates: {} changed".format(len(changes)) if changes else "Timber Terminal rates: names not found"
		notify(subject, html)
	return {"ok": True, "changed": len(changes), "missing": len(missing), "checked": checked, "report": html}


def scheduled_sync():
	sync()


@frappe.whitelist()
def sync_now():
	frappe.only_for("System Manager")
	return sync()
