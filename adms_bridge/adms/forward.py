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
- The scheduler ticks every ~4 minutes, but a site that fails as a whole (down, key wrong) is left alone for
  5, 10, 20, 40 and then 60 minutes between tries and logged once (again only every few hours), and Unmatched /
  refused punches are retried every 30 minutes, so a problem never turns into a request + log every tick.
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
RETRY_EVERY_MINUTES = 30  # Unmatched / refused punches are tried again this often, not on every tick
WAIT_MINUTES = (5, 10, 20, 40, 60)  # after the other site fails as a whole: wait this long before the next try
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


def kick():
	"""Send soon, in the background, once the current request has committed."""
	frappe.enqueue(
		"adms_bridge.adms.forward.process_queue",
		queue="short",
		enqueue_after_commit=True,
		job_id="adms_bridge_forward",
		deduplicate=True,
	)


def process_queue():
	"""Scheduler / background job: push every waiting punch to its site."""
	now = now_datetime()
	since = add_days(now, -RETRY_DAYS)
	waiting = frappe.get_all(
		QUEUE,
		filters={"status": ["in", ["Pending", "Unmatched", "Failed"]], "punch_time": [">=", since]},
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
		if health.resting(now):
			continue  # the other site failed a moment ago: no request, no log, until its wait is over
		retry = health.retry_due(now)
		due = [r for r in rows if r.status == "Pending" or retry]
		if not due:
			continue
		try:
			_send_device_rows(device, due, window)
		except Exception as exc:  # the other site is down / key wrong: try again after a growing wait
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
					f"Punches stay in ADMS Bridge Forward Queue; nothing is lost. Next try after {health.data['wait_until']} "
					f"(waits grow to {WAIT_MINUTES[-1]} minutes; saving ADMS Bridge Settings tries again at once). "
					f"While it keeps failing this is logged again only every {REMIND_HOURS} hours.\n\n" + frappe.get_traceback(),
				)
		else:
			before = health.worked()
			if before:
				_log("Info", f"Forwarding to {device.forward_to_site} works again after {before} failed tries", sn)
			if retry:
				health.retried(now)
		health.save()
		frappe.db.commit()


def _cache():
	cache = frappe.cache
	return cache if hasattr(cache, "get_value") else cache()


class _Health:
	"""What the other site of one machine did lately, kept in Redis (not the database): when to try next.
	Any change to the machine's row (site, key, secret, a re-save of the settings) starts it fresh."""

	def __init__(self, device):
		self.key = f"adms_bridge:forward:{(device.serial_number or '').strip().lower()}"
		sig = "|".join(str(device.get(f) or "") for f in ("forward_to_site", "forward_api_key", "modified"))
		data = _cache().get_value(self.key) or {}
		self.data = data if isinstance(data, dict) and data.get("sig") == sig else {"sig": sig}

	def resting(self, now) -> bool:
		until = self.data.get("wait_until")
		return bool(until and now < get_datetime(until))

	def retry_due(self, now) -> bool:
		after = self.data.get("retry_after")
		return not after or now >= get_datetime(after)

	def retried(self, now):
		self.data["retry_after"] = add_to_date(now, minutes=RETRY_EVERY_MINUTES)

	def failed(self, now, error) -> bool:
		"""Count one more failure, set the next try. True when this one should be written to the log.
		`error` is the KIND of failure (e.g. "HTTPError 401"), so changing details do not count as new."""
		fails = cint(self.data.get("fails")) + 1
		logged = self.data.get("logged_at")
		tell = (
			fails == 1
			or error != self.data.get("error")
			or not logged
			or now >= add_to_date(get_datetime(logged), hours=REMIND_HOURS)
		)
		self.data.update(
			fails=fails, error=error, wait_until=add_to_date(now, minutes=WAIT_MINUTES[min(fails, len(WAIT_MINUTES)) - 1])
		)
		if tell:
			self.data["logged_at"] = now
		return tell

	def worked(self) -> int:
		"""The site answered: forget the failures. Returns how many there were in a row."""
		before = cint(self.data.get("fails"))
		for k in ("fails", "error", "wait_until", "logged_at"):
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


def clear_old_queue():
	"""Sent rows are only a receipt: keep them a while for checking, then drop them."""
	frappe.db.delete(QUEUE, {"status": "Sent", "punch_time": ["<", add_days(now_datetime(), -60)]})
