"""Forward a device's punches to ANOTHER Frappe/ERPNext site as Employee Checkins.

Use case: one site owns the public /iclock endpoint, but a machine belongs to a different
company that runs its own site (e.g. on a shared bench where this app cannot be installed).
That machine's row in ADMS Bridge Settings > Devices gets a "Forward To Site" plus an API key;
its punches are then NOT imported here. They are queued in "ADMS Bridge Forward Queue" (inside the
same transaction that answers the machine, so nothing is lost) and pushed over the other site's REST API.

- The other site's Employee.attendance_device_id decides who a punch belongs to (same 007 == 7 rule).
- A punch whose ID matches nobody there stays queued as "Unmatched" and is retried for a few days,
  so adding the ID to the Employee afterwards still brings the punch in.
- A punch already present there (same employee, within "Ignore Repeat Punch Within") is not sent twice.
- Like a local import, a punch is tried ONCE, right after the machine sends it. There is no 4-minute loop.
  A punch that failed (site down, key wrong) or matched nobody there is tried again only once a day, or at
  once when ADMS Bridge Settings is saved (e.g. after fixing the key or adding the ID over there).
  A failure is logged once, then again only every few hours while it lasts.
- "Pause Sending" on the machine row keeps queuing punches but sends nothing until it is unticked.
"""
import json

import frappe
from frappe.utils import add_days, add_to_date, cint, get_datetime, now_datetime

from adms_bridge.adms.protocol import normalize_pin

QUEUE = "ADMS Bridge Forward Queue"
DEVICE = "ADMS Bridge Device"
SETTINGS = "ADMS Bridge Settings"
RETRY_DAYS = 7  # unmatched / failing punches are retried this long, then left as they are
BATCH = 500
TIMEOUT = 30
REMIND_HOURS = 6  # a site that keeps failing with the same error is logged again only this often


def enqueue_punches(punches, *, device, offset_minutes, import_from=None) -> dict:
	"""Store the punches for forwarding. Safe to run twice on the same punches."""
	summary = {"queued": 0, "repeat": 0, "too_old": 0}
	cutoff = get_datetime(import_from) if import_from else None
	sn = device.serial_number
	rows = []
	for punch in sorted(punches, key=lambda p: p.time):
		when = add_to_date(punch.time, minutes=offset_minutes or 0)
		if cutoff and when < cutoff:
			summary["too_old"] += 1
			continue
		rows.append((normalize_pin(punch.pin), when, punch.status))
	if not rows:
		return summary

	times = [r[1] for r in rows]
	known = {
		(r.pin, get_datetime(r.punch_time))
		for r in frappe.get_all(
			QUEUE,
			filters={"device_sn": sn, "punch_time": ["between", [min(times), max(times)]]},
			fields=["pin", "punch_time"],
			limit_page_length=0,
		)
	}
	for pin, when, status in rows:
		if (pin, when) in known:
			summary["repeat"] += 1
			continue
		frappe.get_doc(
			{
				"doctype": QUEUE,
				"device_sn": sn,
				"device_name": device.device_name or sn,
				"target_site": device.forward_to_site,
				"pin": pin,
				"punch_time": when,
				"device_status": status,
				"status": "Pending",
			}
		).insert(ignore_permissions=True)
		known.add((pin, when))
		summary["queued"] += 1
	return summary


def kick(include_failed=False):
	"""Send soon, in the background, once the current request has committed.
	include_failed=False: only punches never tried yet. True: also the Failed / Unmatched ones."""
	frappe.enqueue(
		"adms_bridge.adms.forward.process_queue",
		queue="short",
		enqueue_after_commit=True,
		job_id="adms_bridge_forward_retry" if include_failed else "adms_bridge_forward",
		deduplicate=True,
		include_failed=bool(include_failed),
	)


def retry_days() -> int:
	"""How many days a failed / unmatched punch is retried once a day ("Retry Failed Punches For (Days)").
	0 = never on its own; it then goes only when ADMS Bridge Settings is saved."""
	value = frappe.get_cached_doc(SETTINGS).get("forward_retry_days")
	return RETRY_DAYS if value in (None, "") else max(cint(value), 0)


def retry_waiting():
	"""Daily: one more try for punches that failed or matched nobody (for retry_days())."""
	if retry_days():
		process_queue(include_failed=True)


def process_queue(include_failed=False):
	"""Background job: push waiting punches to their site. Never-tried ones only, unless include_failed."""
	now = now_datetime()
	since = add_days(now, -(retry_days() or RETRY_DAYS))
	waiting = frappe.get_all(
		QUEUE,
		filters={
			"status": ["in", ["Pending", "Unmatched", "Failed"] if include_failed else ["Pending"]],
			"punch_time": [">=", since],
		},
		fields=["name", "status", "device_sn", "device_name", "target_site", "pin", "punch_time", "attempts", "last_error"],
		order_by="punch_time asc",
		limit_page_length=BATCH,
	)
	if not waiting:
		return
	settings = frappe.get_cached_doc(SETTINGS)
	window = max(cint(settings.ignore_repeat_seconds), 0)
	devices = {(r.serial_number or "").strip().lower(): r for r in settings.get("devices") or []}

	by_device: dict[str, list] = {}
	for row in waiting:
		by_device.setdefault(row.device_sn, []).append(row)
	for sn, rows in by_device.items():
		device = devices.get((sn or "").strip().lower())
		if device is None or not device.get("forward_to_site") or cint(device.get("forward_paused")):
			continue  # forwarding switched off or paused for this machine: leave its rows alone
		health = _Health(device)
		due = rows
		try:
			_send_device_rows(device, due, window)
		except Exception as exc:  # the other site is down / key wrong: kept as Failed for the daily / manual retry
			frappe.db.rollback()
			error = str(exc)[:1000]
			for row in due:
				_mark(row, "Failed", error=error)
			kind = f"{type(exc).__name__} {getattr(getattr(exc, 'response', None), 'status_code', '') or ''}".strip()
			if health.failed(now, kind):
				fails = health.data["fails"]
				_log(
					"Warning",
					f"Forwarding to {device.forward_to_site} failed"
					+ (f" ({fails} tries in a row)" if fails > 1 else "")
					+ f": {error[:70]}",
					sn,
					"Punches stay in ADMS Bridge Forward Queue as Failed; nothing is lost and nothing is resent on its own "
					"except once a day. Fix the cause, then save ADMS Bridge Settings to send them at once. "
					f"While it keeps failing this is logged again only every {REMIND_HOURS} hours.\n\n" + frappe.get_traceback(),
				)
		else:
			before = health.worked()
			if before:
				_log("Info", f"Forwarding to {device.forward_to_site} works again after {before} failed tries", sn)
		health.save()
		frappe.db.commit()


def _cache():
	cache = frappe.cache
	return cache if hasattr(cache, "get_value") else cache()


class _Health:
	"""Whether the other site of one machine has been failing, kept in Redis (not the database), so a
	failure is logged once and not for every punch. A change to the machine's row starts it fresh."""

	def __init__(self, device):
		self.key = f"adms_bridge:forward:{(device.serial_number or '').strip().lower()}"
		sig = "|".join(str(device.get(f) or "") for f in ("forward_to_site", "forward_api_key", "modified"))
		data = _cache().get_value(self.key) or {}
		self.data = data if isinstance(data, dict) and data.get("sig") == sig else {"sig": sig}

	def failed(self, now, error) -> bool:
		"""Count one more failure. True when this one should be written to the log.
		`error` is the KIND of failure (e.g. "HTTPError 401"), so changing details do not count as new."""
		fails = cint(self.data.get("fails")) + 1
		logged = self.data.get("logged_at")
		tell = (
			fails == 1
			or error != self.data.get("error")
			or not logged
			or now >= add_to_date(get_datetime(logged), hours=REMIND_HOURS)
		)
		self.data.update(fails=fails, error=error)
		if tell:
			self.data["logged_at"] = now
		return tell

	def worked(self) -> int:
		"""The site answered: forget the failures. Returns how many there were in a row."""
		before = cint(self.data.get("fails"))
		for k in ("fails", "error", "logged_at"):
			self.data.pop(k, None)
		return before

	def save(self):
		_cache().set_value(self.key, self.data, expires_in_sec=RETRY_DAYS * 24 * 3600)


def _send_device_rows(device, rows, window):
	client = RemoteSite(device)
	employees = client.employees_by_pin()
	sent = unmatched = repeat = failed = shifted = 0
	ready = []
	wrong_list = []
	for row in rows:
		employee = employees.get(normalize_pin(row.pin))
		if not employee:
			if row.get("status") != "Unmatched" or not row.get("attempts"):
				unmatched += 1
			_mark(row, "Unmatched", error=f"No Active employee on {device.forward_to_site} has Attendance Device ID {row.pin}")
			continue
		ready.append((row, employee, get_datetime(row.punch_time)))
	if ready:
		times = [t for _, _, t in ready]
		existing = client.existing_checkins(
			{e for _, e, _ in ready}, add_to_date(min(times), seconds=-window), add_to_date(max(times), seconds=window)
		)
		for row, employee, when in ready:
			seen = existing.setdefault(employee, [])
			if any(abs((when - t).total_seconds()) <= window for t in seen):
				_mark(row, "Sent", error="Already on the other site")
				repeat += 1
				continue
			try:
				remote = client.create_checkin(employee, when, device.device_name or device.serial_number)
			except RemoteRefused as exc:  # e.g. that employee was made inactive: report it, keep going
				error = str(exc)[:1000]
				if row.get("status") != "Failed" or (row.get("last_error") or "") != error:
					failed += 1  # only a new refusal is logged, not every retry of the same one
				_mark(row, "Failed", employee=employee, error=error)
				continue
			remote, saved = remote if isinstance(remote, tuple) else (remote, None)
			seen.append(when)
			# The other site can silently replace the time with "now" when the API user may not write that
			# field (permission level). It exists over there now, so never send it again; report it loudly.
			wrong = saved is not None and abs((saved - when).total_seconds()) > 1
			_mark(
				row,
				"Sent",
				employee=employee,
				remote=remote,
				error=f"TIME CHANGED on the other site: sent {when}, saved {saved}. Fix check-in {remote} there." if wrong else None,
			)
			frappe.db.commit()  # it now exists over there: never let a later error undo this mark
			sent += 1
			if wrong:
				shifted += 1
				wrong_list.append(f"{employee}: punch {when} was saved as {saved} ({remote})")
	if sent or unmatched or failed:
		_log(
			"Warning" if (unmatched or failed or shifted) else "Info",
			f"Forwarded to {device.forward_to_site}: {sent} sent, {repeat} already there, {unmatched} unmatched, {failed} refused"
			+ (f", {shifted} TIME CHANGED" if shifted else ""),
			device.serial_number,
			(
				"The other site saved these check-ins with a different time than the punch. Its API user most likely lacks "
				"Write permission on the level of Employee Checkin's Time field. Correct these there:\n" + "\n".join(wrong_list)
			)
			if shifted
			else "",
		)


def _mark(row, status, *, employee=None, remote=None, error=None):
	values = {"status": status, "attempts": cint(row.get("attempts")) + 1, "last_error": error or ""}
	if employee:
		values["employee"] = employee
	if remote:
		values["remote_checkin"] = remote
	frappe.db.set_value(QUEUE, row.name, values, update_modified=False)


def _log(kind, summary, sn="", details=""):
	frappe.get_doc(
		{"doctype": "ADMS Bridge Log", "kind": kind, "device_sn": sn, "summary": summary[:140], "details": details}
	).insert(ignore_permissions=True)


class RemoteRefused(Exception):
	"""The other site rejected one check-in (validation), not the connection."""


class RemoteSite:
	"""The few REST calls we need on the other site, authenticated with an API key of a user that may
	read Employee and create Employee Checkin."""

	def __init__(self, device):
		import requests

		from frappe.utils.password import get_decrypted_password

		self.base = (device.forward_to_site or "").strip().rstrip("/")
		if not self.base.startswith("http"):
			self.base = "https://" + self.base
		secret = get_decrypted_password(DEVICE, device.name, "forward_api_secret", raise_exception=False)
		self.session = requests.Session()
		self.session.headers.update(
			{"Authorization": f"token {(device.forward_api_key or '').strip()}:{(secret or '').strip()}", "Accept": "application/json"}
		)

	def check(self) -> list:
		"""Read-only test of everything forwarding needs over there. Returns [(ok, text), ...];
		ok is True, False, or None when it could not be checked. Creates nothing."""
		out = []

		def call(path, **params):
			resp = self.session.get(f"{self.base}{path}", params=params, timeout=TIMEOUT)
			resp.raise_for_status()
			return resp.json()

		try:
			user = call("/api/method/frappe.auth.get_logged_user").get("message")
			out.append((True, f"Connected to {self.base} as {user}"))
		except Exception as exc:
			status = getattr(getattr(exc, "response", None), "status_code", None)
			why = "API key or secret is wrong" if status in (401, 403) else "site not reachable or URL wrong"
			return [(False, f"Cannot log in to {self.base} ({why}): {str(exc)[:200]}")]

		try:
			found = self.employees_by_pin()
			out.append((True, f"Can read Employee: {len(found)} Active employee(s) with an Attendance Device ID"))
			if not found:
				out.append((None, "No Active employee there has an Attendance Device ID yet, so every punch would stay Unmatched"))
		except Exception as exc:
			out.append((False, f"Cannot read Employee (give the API user's role Read on Employee): {str(exc)[:150]}"))

		try:
			self._get("Employee Checkin", [["time", ">", "2100-01-01"]], ["employee", "time"])
			out.append((True, "Can read Employee Checkin including its Time"))
		except Exception as exc:
			out.append((False, f"Cannot read Employee Checkin with its Time (needed to skip repeats): {str(exc)[:150]}"))

		try:
			roles = {r["role"] for r in call(
				"/api/method/frappe.client.get_list", doctype="Has Role", parent="User",
				filters=json.dumps({"parent": user}), fields=json.dumps(["role"]), limit_page_length=0,
			).get("message") or []} | {"All"}
			meta = next(d for d in call("/api/method/frappe.desk.form.load.getdoctype", doctype="Employee Checkin")["docs"] if d.get("name") == "Employee Checkin")
			perms = [p for p in meta.get("permissions") or [] if p.get("role") in roles]
			level = cint(next((f.get("permlevel") for f in meta.get("fields") or [] if f.get("fieldname") == "time"), 0))
			mine = ", ".join(sorted(roles - {"All"})) or "the API user's role"
			if any(cint(p.get("create")) and not cint(p.get("permlevel")) for p in perms):
				out.append((True, "Can create Employee Checkin"))
			else:
				out.append((False, f"Cannot create Employee Checkin: give {mine} Create (and Write) at Level 0"))
			if not level or any(cint(p.get("write")) and cint(p.get("permlevel")) == level for p in perms):
				out.append((True, "Can set the Time of a check-in, so punches keep their real time"))
			else:
				out.append((False, (
					f"The Time field of Employee Checkin is on permission Level {level} there and {mine} has no Write on that level. "
					f"Punches would be saved with the CURRENT time instead of the punch time. Fix on that site: Role Permission Manager > "
					f"Employee Checkin > add {mine} at Level {level} with Read and Write."
				)))
		except Exception as exc:
			out.append((None, f"Could not check the create / Time permissions (send one punch and look for 'TIME CHANGED' in ADMS Bridge Log): {str(exc)[:150]}"))
		return out

	def active_employees(self) -> list:
		"""Active employees over there that have an Attendance Device ID (for the machine's user list)."""
		return self._get(
			"Employee", [["status", "=", "Active"], ["attendance_device_id", "is", "set"]], ["name", "employee_name", "attendance_device_id"]
		)

	def pending_machine_commands(self) -> list:
		"""Rows of the other site's "Machine Command" doctype waiting for the machine (v0.12)."""
		return self._get(
			"Machine Command", [["status", "=", "Pending"]], ["name", "employee", "employee_name", "device_pin", "action", "device_sn"]
		)

	def update_machine_command(self, name, values):
		from urllib.parse import quote

		resp = self.session.put(f"{self.base}/api/resource/Machine%20Command/{quote(name)}", json=values, timeout=TIMEOUT)
		resp.raise_for_status()

	def _get(self, doctype, filters, fields):
		resp = self.session.get(
			f"{self.base}/api/resource/{doctype}",
			params={"filters": json.dumps(filters), "fields": json.dumps(fields), "limit_page_length": 0},
			timeout=TIMEOUT,
		)
		resp.raise_for_status()
		return resp.json().get("data") or []

	def employees_by_pin(self) -> dict[str, str]:
		rows = self._get("Employee", [["status", "=", "Active"], ["attendance_device_id", "is", "set"]], ["name", "attendance_device_id"])
		return {normalize_pin(r["attendance_device_id"]): r["name"] for r in rows if r.get("attendance_device_id")}

	def existing_checkins(self, employees, first, last) -> dict[str, list]:
		rows = self._get(
			"Employee Checkin",
			[["employee", "in", sorted(employees)], ["time", "between", [str(first), str(last)]]],
			["employee", "time"],
		)
		found: dict[str, list] = {}
		for r in rows:
			found.setdefault(r["employee"], []).append(get_datetime(r["time"]))
		return found

	def create_checkin(self, employee, when, device_id) -> tuple:
		"""Returns (name of the check-in over there, the time it was actually saved with)."""
		resp = self.session.post(
			f"{self.base}/api/resource/Employee Checkin",
			json={"employee": employee, "time": when.strftime("%Y-%m-%d %H:%M:%S"), "device_id": device_id},
			timeout=TIMEOUT,
		)
		if resp.status_code in (401, 403) or resp.status_code >= 500:
			resp.raise_for_status()  # key or site problem: the whole run is retried later
		if resp.status_code >= 400:
			raise RemoteRefused(f"HTTP {resp.status_code} creating check-in for {employee} at {when}: {resp.text[:300]}")
		data = resp.json().get("data") or {}
		saved = None
		if data.get("time"):
			try:
				saved = get_datetime(data["time"])
			except Exception:
				saved = None
		return data.get("name") or "", saved


@frappe.whitelist()
def test_connection(serial_number: str) -> dict:
	"""Button "Test Connection To Other Site" on a machine row. Uses the SAVED settings; changes nothing anywhere."""
	frappe.only_for("System Manager")
	settings = frappe.get_cached_doc(SETTINGS)
	device = next(
		(r for r in settings.get("devices") or [] if (r.serial_number or "").strip().lower() == (serial_number or "").strip().lower()),
		None,
	)
	if device is None or not (device.get("forward_to_site") or "").strip():
		return {"ok": False, "lines": [[False, "Fill in Forward To Site, API Key and API Secret on this machine's row and save first."]]}
	try:
		lines = RemoteSite(device).check()
	except Exception as exc:
		lines = [(False, f"Test could not run: {str(exc)[:300]}")]
	return {"ok": all(ok is not False for ok, _ in lines), "lines": [list(x) for x in lines]}


def clear_old_queue():
	"""Sent rows are only a receipt: keep them a while for checking, then drop them."""
	frappe.db.delete(QUEUE, {"status": "Sent", "punch_time": ["<", add_days(now_datetime(), -60)]})
