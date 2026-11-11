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
- v0.11, a shared machine: the OTHER site (the one punches are forwarded to) can add / remove ITS people
  on the machine too, with a plain Frappe Webhook on its Employee calling `remote_employee` here. Needs
  "Accept Employees From Other Site" on the machine row; removing needs "Other Site May Remove Users".
  An ID that belongs to an Active employee of THIS site is never touched by the other site.
- v0.12: the other site may instead keep a "Machine Command" doctype (Add / Remove requests made with
  buttons there). The bridge pulls its Pending rows (every N minutes while the machine is online, and at
  once when that site's Webhook calls `pull_now`), queues them for the machine, and writes Sent / Done /
  Failed back to that row. Each row is taken once; IDs of this site's Active employees are refused.
"""
from urllib.parse import parse_qs

import frappe
from frappe.utils import add_days, add_to_date, cint, get_datetime, now_datetime

from adms_bridge.adms import forward
from adms_bridge.adms.protocol import normalize_pin

COMMAND = "ADMS Bridge Device Command"
SETTINGS = "ADMS Bridge Settings"
BATCH = 20  # commands handed to a machine per poll
RESEND_AFTER_MINUTES = 10  # a Sent command with no answer by then is sent again
MAX_ATTEMPTS = 3
NAME_LIMIT = 24  # longest name most ZKTeco machines keep
KEEP_DAYS = 30


def user_command(pin: str, name: str) -> str:
	return f"DATA UPDATE USERINFO PIN={pin}\tName={clean_name(name)}\tPri=0\tPasswd=\tCard=\tGrp=1\tTZ=0000000100000000\tVerify=0"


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


def queue(
	device, command: str, *, employee=None, pin=None, action="Add / Update", source_site=None, remote_employee=None,
	remote_command=None, optional=0,
) -> bool:
	"""Queue one command for one machine. Skipped when the same command is already waiting there
	(except for a row of the other site's Machine Command, which must get its own answer)."""
	sn = device.serial_number.strip()
	if not remote_command and frappe.get_all(
		COMMAND, filters={"device_sn": sn, "command": command, "status": "Pending"}, limit_page_length=1
	):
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
			"source_site": source_site,
			"remote_employee": remote_employee,
			"remote_command": remote_command,
			"optional": optional,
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


REMOTE_ROLE = "ADMS Bridge Remote"


def _site(url) -> str:
	url = (url or "").strip().lower()
	for prefix in ("https://", "http://"):
		if url.startswith(prefix):
			url = url[len(prefix) :]
	return url.rstrip("/")


@frappe.whitelist(methods=["POST"])
def remote_employee(site=None, **kwargs) -> dict:
	"""Webhook from the other site's Employee (save / delete). Since v0.13 only a trigger: the bridge reads
	that site's current employees itself and brings the machine in line (see sync_remote_employees),
	so late, repeated or out-of-order webhooks cannot do anything wrong."""
	return pull_now(site=site)


def clean_name(name) -> str:
	return " ".join((name or "").replace("\t", " ").encode("ascii", "ignore").decode().split())[:NAME_LIMIT]


def _known(device, site_key) -> tuple:
	"""What the bridge has put on this machine for the other site, per ID, from the command history:
	{pin: {"present", "name", "employee", "manual"}} and {pin: failures in a row}."""
	rows = frappe.get_all(
		COMMAND,
		filters={"device_sn": device.serial_number.strip(), "source_site": site_key},
		fields=["action", "pin", "command", "status", "remote_employee", "remote_command", "optional"],
		order_by="creation asc",
		limit_page_length=0,
	)
	known, fails = {}, {}
	for r in rows:
		if cint(r.get("optional")) or not r.pin:
			continue
		if r.status == "Failed":
			fails[r.pin] = fails.get(r.pin, 0) + 1
			continue
		fails[r.pin] = 0
		known[r.pin] = {
			"present": r.action != "Remove",
			"name": (r.command or "").split("Name=", 1)[-1].split("\t", 1)[0] if r.action != "Remove" else "",
			"employee": r.remote_employee,
			"manual": bool(r.remote_command),
		}
	return known, fails


def _warn_once(key, summary, details, sn):
	"""One Warning per day for the same standing problem, not one per sync."""
	key = f"adms_bridge:warned:{key}"
	if _cache().get_value(key):
		return
	_cache().set_value(key, 1, expires_in_sec=24 * 3600)
	frappe.get_doc(
		{"doctype": "ADMS Bridge Log", "kind": "Warning", "device_sn": sn, "summary": summary[:140], "details": details}
	).insert(ignore_permissions=True)


MAX_FAILS = 3  # an ID the machine refused this often in a row is left alone (a Machine Command can still force it)


def sync_remote_employees(remote, site_key, devices) -> dict:
	"""Bring the machine in line with the other site's Active employees that have an Attendance Device ID.

	State based, so it can run any number of times: someone already on the machine is not sent again, a new or
	renamed one is added, one who is gone (deleted, not Active, ID cleared or changed) is removed if allowed.
	Guards: IDs of this site's Active employees are never touched; an empty list from the other site removes
	nobody; more removals at once than "Most Users Removed In One Sync" removes nobody (all are reported instead);
	a user removed with a Machine Command is not added back until a Machine Command adds them again."""
	out = {"added": 0, "removed": 0, "held": 0}
	desired, doubles = {}, []
	for r in sorted(remote.active_employees(), key=lambda r: r.get("name") or ""):
		pin = normalize_pin(r.get("attendance_device_id")) if r.get("attendance_device_id") else ""
		if not pin:
			continue
		if pin in desired:
			doubles.append(f"ID {pin}: {desired[pin][0]} and {r.get('name')}")
			continue
		desired[pin] = (r.get("name"), clean_name(r.get("employee_name")))
	ours = _ours()
	for device in devices:
		sn = device.serial_number.strip()
		known, fails = _known(device, site_key)
		present = {pin for pin, k in known.items() if k["present"]}
		if doubles:
			_warn_once(f"double:{sn}:{len(doubles)}", f"{site_key}: two employees share one machine ID", "\n".join(doubles[:50]), sn)
		if not desired and present:
			_warn_once(f"empty:{sn}", f"{site_key} returned no employees; nobody was removed from the machine",
				"Check the API user's Read permission on Employee there (Test Connection).", sn)
			continue
		clash = []
		for pin, (emp, name) in desired.items():
			k = known.get(pin)
			if pin in ours:
				clash.append(f"ID {pin} ({emp} there) belongs to {ours[pin]} here")
				continue
			if k and k["present"] and k["name"] == name:
				continue  # already on the machine
			if k and not k["present"] and k["manual"] and k["employee"] == emp:
				continue  # taken off on purpose with a Machine Command
			if fails.get(pin, 0) >= MAX_FAILS:
				continue
			out["added"] += queue(device, user_command(pin, name), pin=pin, source_site=site_key, remote_employee=emp)
		if clash:
			_warn_once(f"clash:{sn}:{','.join(sorted(clash))[:80]}", f"{site_key}: machine ID already used by this site", "\n".join(clash[:50]), sn)
		gone = sorted(pin for pin in present if pin not in desired and pin not in ours and fails.get(pin, 0) < MAX_FAILS)
		if not gone or not cint(device.get("remote_remove_users")):
			continue
		limit = device.get("remote_max_removals")
		limit = 5 if limit in (None, "") else cint(limit)
		if len(gone) > limit:
			out["held"] += len(gone)
			_warn_once(
				f"held:{sn}:{','.join(gone)[:80]}",
				f"{site_key}: {len(gone)} users would be removed at once; none were removed",
				f"More than 'Most Users Removed In One Sync' ({limit}). Removing deletes fingerprints, so this is held back. "
				"If it is intended, raise that number for a moment or use Machine Commands. IDs: " + ", ".join(gone),
				sn,
			)
			continue
		for pin in gone:
			out["removed"] += queue(
				device, delete_command(pin), pin=pin, action="Remove", source_site=site_key, remote_employee=known[pin]["employee"]
			)
	return out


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
	"""devicecmd: mark each answered command Done or Failed (and tell the other site about its own rows)."""
	summary = {"done": 0, "failed": 0}
	report = []
	for line in (body or "").splitlines():
		values = {k: v[0] for k, v in parse_qs(line.strip()).items()}
		cmd_id, ret = values.get("ID"), values.get("Return")
		if not cmd_id or ret is None:
			continue
		rows = frappe.get_all(
			COMMAND, filters={"name": cmd_id, "device_sn": sn}, fields=["name", "optional", "remote_command"], limit_page_length=1
		)
		if not rows:
			continue
		ok = cint(ret) >= 0
		frappe.db.set_value(
			COMMAND,
			cmd_id,
			{"status": "Done" if ok else "Failed", "result": f"Return={ret}", "done_on": now_datetime()},
			update_modified=False,
		)
		if rows[0].get("remote_command"):
			report.append(rows[0].name)
		if not cint(rows[0].get("optional")):  # optional = "also delete biometrics": not every firmware knows it
			summary["done" if ok else "failed"] += 1
	if report:
		frappe.enqueue("adms_bridge.adms.commands.report_remote", queue="short", enqueue_after_commit=True, names=report)
	return summary


# ---- v0.12: the other site's "Machine Command" doctype ----

def _accepting_devices() -> list:
	settings = frappe.get_cached_doc(SETTINGS)
	return [
		r
		for r in settings.get("devices") or []
		if cint(r.get("enabled"))
		and cint(r.get("accept_remote_employees"))
		and (r.get("forward_to_site") or "").strip()
		and (r.serial_number or "").strip()
	]


def _ours() -> dict:
	return {
		normalize_pin(e.attendance_device_id): e.name
		for e in frappe.get_all(
			"Employee",
			filters={"status": "Active", "attendance_device_id": ["is", "set"]},
			fields=["name", "attendance_device_id"],
			limit_page_length=0,
		)
	}


def _cache():
	cache = frappe.cache
	return cache if hasattr(cache, "get_value") else cache()


def maybe_pull(device):
	"""On the machine's getrequest: at most every "Check Other Site ... Every (Minutes)", fetch the other
	site's Pending Machine Commands in the background. Nothing runs while the machine is offline."""
	minutes = cint(device.get("remote_poll_minutes"))
	if not minutes or not cint(device.get("accept_remote_employees")) or not (device.get("forward_to_site") or "").strip():
		return
	key = f"adms_bridge:pull:{device.serial_number.strip().lower()}"
	now = now_datetime()
	due = _cache().get_value(key)
	if due and now < get_datetime(due):
		return
	_cache().set_value(key, add_to_date(now, minutes=minutes), expires_in_sec=minutes * 120)
	frappe.enqueue(
		"adms_bridge.adms.commands.pull_remote_commands",
		queue="short",
		enqueue_after_commit=True,
		job_id=f"adms_bridge_pull_{_site(device.forward_to_site)}",
		deduplicate=True,
		site=device.forward_to_site,
	)


@frappe.whitelist(methods=["POST"])
def pull_now(site=None) -> dict:
	"""Webhook from the other site (Machine Command after_insert): fetch its Pending commands now.
	Only a trigger: what to do is read from that site with this site's own key, not taken from the call."""
	if not set(frappe.get_roles()) & {REMOTE_ROLE, "System Manager"}:
		frappe.throw("Not permitted", frappe.PermissionError)
	frappe.enqueue(
		"adms_bridge.adms.commands.pull_remote_commands",
		queue="short",
		enqueue_after_commit=True,
		job_id=f"adms_bridge_pull_{_site(site)}",
		deduplicate=True,
		site=site,
	)
	return {"queued": True}


def pull_remote_commands(site=None):
	"""Take every Pending Machine Command of the other site(s) once: queue it for the machine, mark it Sent there."""
	target = _site(site)
	by_site: dict[str, list] = {}
	for device in _accepting_devices():
		if not target or _site(device.forward_to_site) == target:
			by_site.setdefault(_site(device.forward_to_site), []).append(device)
	for site_key, devices in by_site.items():
		try:
			remote = forward.RemoteSite(devices[0])
		except Exception:
			continue  # other site unreachable: everything waits for the next time
		try:
			rows = remote.pending_machine_commands()
		except Exception:
			rows = []  # that site has no Machine Command doctype (or it is unreachable)
		ours = _ours()
		for mc in rows:
			try:
				_take(remote, site_key, devices, mc, ours)
			except Exception:
				frappe.db.rollback()
				continue
			frappe.db.commit()
		try:
			sync_remote_employees(remote, site_key, devices)
		except Exception:
			frappe.db.rollback()
		frappe.db.commit()
		report_remote(site=site_key, remote=remote)


def _take(remote, site_key, devices, mc, ours):
	name = mc.get("name")
	taken = frappe.get_all(COMMAND, filters={"remote_command": name, "source_site": site_key}, fields=["name"], limit_page_length=1)
	if taken:  # taken before, but "Sent" may not have reached that site: say it again
		remote.update_machine_command(name, {"status": "Sent"})
		return
	pin = normalize_pin(mc.get("device_pin")) if mc.get("device_pin") else ""
	action = (mc.get("action") or "").strip()
	wanted = (mc.get("device_sn") or "").strip().lower()
	device = next((d for d in devices if d.serial_number.strip().lower() == wanted), None) if wanted else devices[0]
	if not pin:
		problem = "No machine ID (device_pin)"
	elif action not in ("Add", "Remove"):
		problem = f"Unknown action {action!r} (use Add or Remove)"
	elif device is None:
		problem = f"Machine {mc.get('device_sn')} is not linked to this bridge"
	elif pin in ours:
		problem = f"ID {pin} belongs to employee {ours[pin]} of the bridge site; choose another ID"
	else:
		problem = None
	if problem:
		remote.update_machine_command(name, {"status": "Failed", "result": problem, "done_on": str(now_datetime())[:19]})
		return
	common = dict(pin=pin, source_site=site_key, remote_employee=mc.get("employee"))
	if action == "Add":
		queue(device, user_command(pin, mc.get("employee_name")), action="Add / Update", remote_command=name, **common)
	else:
		queue(device, delete_command(pin), action="Remove", remote_command=name, **common)
		for extra in (f"DATA DELETE FINGERTMP PIN={pin}", f"DATA DELETE BIODATA PIN={pin}"):
			queue(device, extra, action="Remove", optional=1, **common)
	remote.update_machine_command(
		name, {"status": "Sent", "sent_on": str(now_datetime())[:19], "device_sn": device.serial_number.strip()}
	)


def report_remote(names=None, site=None, remote=None):
	"""Write Done / Failed back to the other site's Machine Command rows (retried on every pull until it lands)."""
	filters = {"status": ["in", ["Done", "Failed"]], "remote_reported": 0, "remote_command": ["is", "set"]}
	if names:
		filters["name"] = ["in", names]
	if site:
		filters["source_site"] = site
	rows = frappe.get_all(
		COMMAND, filters=filters, fields=["name", "status", "result", "done_on", "remote_command", "source_site"], limit_page_length=0
	)
	devices = {_site(d.forward_to_site): d for d in _accepting_devices()}
	clients = {site: remote} if (site and remote) else {}
	for row in rows:
		try:
			client = clients.get(row.source_site)
			if client is None:
				client = clients[row.source_site] = forward.RemoteSite(devices[row.source_site])
			client.update_machine_command(
				row.remote_command,
				{
					"status": row.status,
					"done_on": str(row.done_on or now_datetime())[:19],
					"result": "OK" if row.status == "Done" else (row.result or "Failed"),
				},
			)
		except Exception:
			continue
		frappe.db.set_value(COMMAND, row.name, {"remote_reported": 1}, update_modified=False)
	frappe.db.commit()


def clear_old():
	"""Daily: forget finished commands after KEEP_DAYS."""
	frappe.db.delete(COMMAND, {"status": ["in", ["Done", "Failed"]], "creation": ["<", add_days(now_datetime(), -KEEP_DAYS)]})
