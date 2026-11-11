"""Send users to the machine from the ERP (ADMS server commands, v0.9).

A machine asks GET /iclock/getrequest?SN=... every ~30 seconds ("Delay" in the handshake). The answer
may carry commands, one per line, "C:<id>:<command>". The machine runs them and POSTs the results to
/iclock/devicecmd as lines like "ID=<id>&Return=<code>&CMD=<cmd>" (Return 0 = done, below 0 = failed).

- An Employee saved with an Attendance Device ID (and Active) is added to, or renamed on, every enabled
  machine with "Push Employees to Machine" ticked.
- Only when "Also Remove Users From Machine" is ticked as well: an Employee whose ID is cleared or changed,
  who is no longer Active, or who is deleted, is removed from the machine. Removing a user also removes
  their fingerprints/face, so it is off by default (important on a machine shared with another site).
- Fingerprints/faces cannot travel this way: the person enrols once at the machine (Menu > User > Edit).
- "push_all_employees" queues every Active employee with an ID, for a first fill or a re-sync.
"""
from urllib.parse import parse_qs

import frappe
from frappe.utils import add_days, add_to_date, cint, get_datetime, now_datetime

from adms_bridge.adms.protocol import normalize_pin

COMMAND = "ADMS Bridge Device Command"
SETTINGS = "ADMS Bridge Settings"
BATCH = 20  # commands handed to a machine per poll
RESEND_AFTER_MINUTES = 10  # a Sent command with no answer by then is sent again
MAX_ATTEMPTS = 3
NAME_LIMIT = 24  # longest name most ZKTeco machines keep
KEEP_DAYS = 30


def user_command(pin: str, name: str) -> str:
	clean = " ".join((name or "").replace("\t", " ").split())[:NAME_LIMIT]
	return f"DATA UPDATE USERINFO PIN={pin}\tName={clean}\tPri=0\tPasswd=\tCard=\tGrp=1\tTZ=0000000100000000\tVerify=0"


def delete_command(pin: str) -> str:
	return f"DATA DELETE USERINFO PIN={pin}"


def _push_devices(serial_number=None) -> list:
	settings = frappe.get_cached_doc(SETTINGS)
	rows = [
		r
		for r in settings.get("devices") or []
		if cint(r.get("enabled")) and cint(r.get("push_employees")) and (r.serial_number or "").strip()
	]
	if serial_number:
		rows = [r for r in rows if r.serial_number.strip().lower() == serial_number.strip().lower()]
	return rows


def queue(device, command: str, *, employee=None, pin=None, action="Add / Update") -> bool:
	"""Queue one command for one machine. Skipped when the same command is already waiting there."""
	sn = device.serial_number.strip()
	if frappe.get_all(COMMAND, filters={"device_sn": sn, "command": command, "status": "Pending"}, limit_page_length=1):
		return False
	frappe.get_doc(
		{
			"doctype": COMMAND,
			"device_sn": sn,
			"device_name": device.device_name or sn,
			"action": action,
			"employee": employee,
			"pin": pin,
			"command": command,
			"status": "Pending",
		}
	).insert(ignore_permissions=True)
	return True


def employee_changed(doc, method=None):
	"""Employee on_update: keep the machines' user list in step with the ERP."""
	devices = _push_devices()
	if not devices:
		return
	before = doc.get_doc_before_save() if hasattr(doc, "get_doc_before_save") else None
	new_pin = normalize_pin(doc.get("attendance_device_id")) if doc.get("attendance_device_id") else ""
	old_pin = normalize_pin(before.get("attendance_device_id")) if before and before.get("attendance_device_id") else ""
	active = doc.get("status") == "Active"
	was_active = bool(before) and before.get("status") == "Active"
	renamed = bool(before) and before.get("employee_name") != doc.get("employee_name")

	for device in devices:
		if old_pin and was_active and (old_pin != new_pin or not active) and cint(device.get("push_remove_users")):
			queue(device, delete_command(old_pin), employee=doc.name, pin=old_pin, action="Remove")
		if new_pin and active and (not was_active or new_pin != old_pin or renamed):
			queue(device, user_command(new_pin, doc.get("employee_name")), employee=doc.name, pin=new_pin)


def employee_deleted(doc, method=None):
	pin = normalize_pin(doc.get("attendance_device_id")) if doc.get("attendance_device_id") else ""
	if not pin:
		return
	for device in _push_devices():
		if cint(device.get("push_remove_users")):
			queue(device, delete_command(pin), employee=None, pin=pin, action="Remove")


@frappe.whitelist()
def push_all_employees(serial_number=None) -> dict:
	"""Queue every Active employee that has an Attendance Device ID (first fill / re-sync)."""
	frappe.only_for("System Manager")
	devices = _push_devices(serial_number)
	if not devices:
		frappe.throw("No enabled machine has 'Push Employees to Machine' ticked.")
	queued = 0
	for emp in frappe.get_all(
		"Employee",
		filters={"status": "Active", "attendance_device_id": ["is", "set"]},
		fields=["name", "employee_name", "attendance_device_id"],
		limit_page_length=0,
	):
		pin = normalize_pin(emp.attendance_device_id)
		if not pin:
			continue
		for device in devices:
			queued += queue(device, user_command(pin, emp.employee_name), employee=emp.name, pin=pin)
	frappe.db.commit()
	return {"queued": queued, "machines": [d.device_name or d.serial_number for d in devices]}


def pending_for(sn: str) -> str:
	"""Answer to getrequest: the commands waiting for this machine, or "" when there are none."""
	now = now_datetime()
	rows = frappe.get_all(
		COMMAND,
		filters={"device_sn": sn, "status": ["in", ["Pending", "Sent"]]},
		fields=["name", "status", "command", "attempts", "sent_on"],
		order_by="creation asc",
		limit_page_length=BATCH * 3,
	)
	due = []
	for row in rows:
		if row.status == "Sent":
			if cint(row.attempts) >= MAX_ATTEMPTS:
				frappe.db.set_value(COMMAND, row.name, {"status": "Failed", "result": "No answer from the machine"}, update_modified=False)
				continue
			if row.sent_on and get_datetime(row.sent_on) > add_to_date(now, minutes=-RESEND_AFTER_MINUTES):
				continue  # sent a moment ago: wait for the machine's answer
		due.append(row)
		if len(due) >= BATCH:
			break
	for row in due:
		frappe.db.set_value(
			COMMAND, row.name, {"status": "Sent", "sent_on": now, "attempts": cint(row.attempts) + 1}, update_modified=False
		)
	return "".join(f"C:{row.name}:{row.command}\n" for row in due)


def record_results(sn: str, body: str) -> dict:
	"""devicecmd: mark each answered command Done or Failed."""
	summary = {"done": 0, "failed": 0}
	for line in (body or "").splitlines():
		values = {k: v[0] for k, v in parse_qs(line.strip()).items()}
		cmd_id, ret = values.get("ID"), values.get("Return")
		if not cmd_id or ret is None:
			continue
		if not frappe.get_all(COMMAND, filters={"name": cmd_id, "device_sn": sn}, limit_page_length=1):
			continue
		ok = cint(ret) >= 0
		frappe.db.set_value(
			COMMAND,
			cmd_id,
			{"status": "Done" if ok else "Failed", "result": f"Return={ret}", "done_on": now_datetime()},
			update_modified=False,
		)
		summary["done" if ok else "failed"] += 1
	return summary


def clear_old():
	"""Daily: forget finished commands after KEEP_DAYS."""
	frappe.db.delete(COMMAND, {"status": ["in", ["Done", "Failed"]], "creation": ["<", add_days(now_datetime(), -KEEP_DAYS)]})
