"""Serve the ZKTeco ADMS (iclock) endpoints from inside a Frappe site.

ADMS devices call fixed root paths (/iclock/cdata ...), so this runs as a
`before_request` hook: it answers /iclock/* itself and leaves every other URL alone.
"""
import traceback

import frappe
from frappe.utils import add_days, add_to_date, cint, get_datetime, now_datetime
from werkzeug.exceptions import HTTPException
from werkzeug.wrappers import Response

from adms_bridge.adms import commands, forward, protocol
from adms_bridge.adms.checkins import MAX_LISTED, import_punches

PREFIX = "/iclock/"
SETTINGS = "ADMS Bridge Settings"
SEEN_EVERY = 60  # seconds between "this device is alive" updates
SETTLE_AFTER_HANDSHAKE = 300  # a freshly reconnected device may still be uploading its backlog


def before_request():
	request = getattr(frappe.local, "request", None)
	if request is None or not request.path.startswith(PREFIX):
		return

	try:
		body, status = _serve(request)
	except Exception:
		frappe.db.rollback()
		_log("Problem", "Unhandled error while serving device", details=traceback.format_exc())
		body, status = "ERROR\n", 500

	# Short-circuiting with a response makes Frappe roll the transaction back, so commit first.
	frappe.db.commit()
	raise HTTPException(response=Response(body, status=status, mimetype="text/plain"))


def _serve(request) -> tuple[str, int]:
	settings = frappe.get_cached_doc(SETTINGS)
	sn = (request.args.get("SN") or request.args.get("sn") or "").strip()
	action = request.path[len(PREFIX) :].strip("/").lower()  # cdata, getrequest, devicecmd ...

	if not cint(settings.enabled):
		return "DISABLED\n", 503

	device = _find_device(settings, sn)
	if device is None:
		_warn_unknown_device(sn, request)
		return "UNKNOWN DEVICE\n", 403
	label = device.device_name or sn

	if cint(settings.debug_log_raw) and action != "getrequest":
		_log("Info", f"{request.method} {request.path} ({action})", sn, _raw(request))

	if action == "cdata" and request.method == "GET":
		# A handshake means the device has just (re)connected and may still have a backlog to send,
		# so it does not count as proof that every punch has arrived yet.
		frappe.db.set_value("ADMS Bridge Device", device.name, "last_handshake", now_datetime(), update_modified=False)
		return protocol.handshake_response(
			sn,
			stamp=(device.get("last_stamp") or "0"),
			trans_flag_style=settings.trans_flag_style or "Text",
			push_options=request.args.get("PushOptionsFlag") == "1",
		), 200

	if action == "cdata" and _is_attendance_upload(request):
		_receive_attlog(request, settings, device, sn, label)

	_touch_device(settings, device)  # only reached after the upload (if any) was fully processed

	if action == "getrequest":  # "any commands for me?": users to add / remove (v0.9)
		commands.maybe_pull(device)  # the other site's Machine Commands, now and then (v0.12)
		return commands.pending_for(device.serial_number.strip()) or protocol.OK, 200
	if action == "devicecmd" and request.method == "POST":
		result = commands.record_results(device.serial_number.strip(), request.get_data(as_text=True) or "")
		if result["failed"]:
			_log("Warning", f"Machine refused {result['failed']} user command(s)", sn, request.get_data(as_text=True)[:2000])
	return protocol.OK, 200


def _touch_device(settings, device):
	"""Remember when the device was last heard from, and move the Shift Types' sync point forward.

	HRMS only turns check-ins into Attendance for shifts that ended BEFORE a Shift Type's
	`last_sync_of_checkin`, and does nothing at all while it is empty. The official biometric sync
	tool keeps it current after every pull; with push there is no pull, so we do it here.
	"""
	now = now_datetime()
	seen, handshake = frappe.db.get_value("ADMS Bridge Device", device.name, ["last_seen", "last_handshake"])
	if handshake and (now - get_datetime(handshake)).total_seconds() < SETTLE_AFTER_HANDSHAKE:
		return  # just reconnected: wait until its backlog has had time to arrive
	if seen and (now - get_datetime(seen)).total_seconds() < SEEN_EVERY:
		return
	frappe.db.set_value("ADMS Bridge Device", device.name, "last_seen", now, update_modified=False)
	if cint(settings.advance_shift_sync):
		_advance_shift_sync()


def _advance_shift_sync():
	"""Sync point = the oldest 'last heard from' among the enabled devices that bring in this site's punches, so a silent device
	(offline, or never connected) holds attendance back instead of marking its people absent."""
	rows = frappe.get_all(
		"ADMS Bridge Device",
		filters={"parent": SETTINGS, "parenttype": SETTINGS, "enabled": 1},
		fields=["last_seen", "forward_to_site", "forward_only_unmatched"],
		parent_doctype=SETTINGS,
	)
	# A machine whose punches go to another site says nothing about THIS site's attendance.
	# A shared machine (only unmatched punches forwarded) still carries this site's people, so it counts.
	seen = [
		row.last_seen
		for row in rows
		if not (row.get("forward_to_site") or "").strip() or cint(row.get("forward_only_unmatched"))
	]
	if not seen or any(value is None for value in seen):
		return
	frappe.db.set_value(
		"Shift Type",
		{"enable_auto_attendance": 1},
		"last_sync_of_checkin",
		min(get_datetime(value) for value in seen),
		update_modified=False,
	)


def _is_attendance_upload(request) -> bool:
	"""Newer firmware says table=ATTLOG; the original protocol sends only Stamp=... for attendance
	and OpStamp=... for operation logs."""
	table = (request.args.get("table") or "").upper()
	if table:
		return table == "ATTLOG"
	return "Stamp" in request.args and "OpStamp" not in request.args


def _receive_attlog(request, settings, device, sn, label):
	punches, bad_lines = protocol.parse_attlog(request.get_data().decode("utf-8", "replace"))

	forward_to = (device.get("forward_to_site") or "").strip()
	if forward_to and not cint(device.get("forward_only_unmatched")):
		_queue_for_forwarding(request, settings, device, sn, punches, bad_lines)
		return

	previous_user = frappe.session.user
	frappe.set_user("Administrator")
	try:
		summary = import_punches(
			punches,
			device_label=label,
			log_type_mode=settings.log_type_mode,
			repeat_seconds=cint(settings.ignore_repeat_seconds),
			offset_minutes=cint(settings.time_offset_minutes),
			import_from=settings.import_from,
			round_rules=_round_rules(settings),
		)
	finally:
		frappe.set_user(previous_user)

	# Shared machine: whoever is nobody here belongs to the other site. Queued in this same transaction,
	# before the stamp is remembered, so a crash makes the machine re-send and nothing is lost.
	forwarded = None
	if forward_to and summary["unmatched_punches"]:
		forwarded = forward.enqueue_punches(
			summary["unmatched_punches"],
			device=device,
			offset_minutes=cint(settings.time_offset_minutes),
			import_from=settings.import_from,
		)
		if forwarded["queued"]:
			forward.kick()

	# Only now (everything was processed) is it safe to remember how far this device has got.
	_remember_stamp(request, device)

	unmatched = summary["unmatched"]
	problems = bool(summary["rejected"] or (unmatched and not forward_to) or bad_lines)
	details = []
	if unmatched and forward_to:
		details.append(
			f"No Active employee here has this Attendance Device ID, so these punches were sent on to {forward_to} "
			"(see ADMS Bridge Forward Queue):\n" + "\n".join(unmatched[:MAX_LISTED])
		)
	elif unmatched:
		details.append(
			"No Active employee has this Attendance Device ID, so these punches were NOT saved "
			"(the device considers them delivered):\n" + "\n".join(unmatched[:MAX_LISTED])
		)
	details += summary["reasons"][:MAX_LISTED]
	if bad_lines:
		details.append("Lines that could not be read:\n" + "\n".join(bad_lines[:20]))
	_log(
		"Warning" if problems else "Info",
		f"{len(punches)} punches: {summary['created']} created ({summary['rounded']} rounded), {summary['repeat']} already recorded, "
		f"{summary['too_old']} before start date, {summary['rejected']} rejected, "
		+ (f"{forwarded['queued']} forwarded" if forwarded is not None else f"{len(unmatched)} unmatched"),
		sn,
		"\n".join(details),
	)


def _queue_for_forwarding(request, settings, device, sn, punches, bad_lines):
	"""This machine belongs to another site: keep its punches in the forward queue, never as local check-ins."""
	summary = forward.enqueue_punches(
		punches, device=device, offset_minutes=cint(settings.time_offset_minutes), import_from=settings.import_from
	)
	_remember_stamp(request, device)
	if summary["queued"]:
		forward.kick()
	_log(
		"Warning" if bad_lines else "Info",
		f"{len(punches)} punches for {device.forward_to_site}: {summary['queued']} queued, "
		f"{summary['repeat']} already queued, {summary['too_old']} before start date",
		sn,
		("Lines that could not be read:\n" + "\n".join(bad_lines[:20])) if bad_lines else "",
	)


def _remember_stamp(request, device):
	stamp = (request.args.get("Stamp") or "").strip()
	if stamp:
		frappe.db.set_value("ADMS Bridge Device", device.name, "last_stamp", stamp, update_modified=False)
		frappe.clear_document_cache(SETTINGS, SETTINGS)


def _round_rules(settings):
	rules = []
	for row in settings.get("round_rules") or []:
		before, after = cint(row.minutes_before), cint(row.minutes_after)
		# A rule without a Shift Type applies to nobody: rounding is only ever done for a named shift.
		if cint(row.enabled) and row.shift_type and row.round_to is not None and (before or after):
			rules.append(protocol.RoundRule(protocol.as_time(row.round_to), before, after, row.shift_type))
	return rules


def _find_device(settings, sn):
	wanted = sn.lower()
	for row in settings.get("devices") or []:
		if wanted and (row.serial_number or "").strip().lower() == wanted and cint(row.enabled):
			return row
	return None


def _warn_unknown_device(sn, request):
	"""Log at most once an hour per serial number, so a misconfigured device cannot flood the log."""
	recent = frappe.db.exists(
		"ADMS Bridge Log",
		{"device_sn": sn, "kind": "Warning", "creation": [">", add_to_date(now_datetime(), hours=-1)]},
	)
	if not recent:
		_log(
			"Warning",
			f"Refused device with serial number '{sn or '(none)'}'",
			sn,
			"Add this serial number under ADMS Bridge Settings > Devices.\n\n" + _raw(request),
		)


def _raw(request) -> str:
	body = request.get_data().decode("utf-8", "replace")
	return (
		f"{request.method} {request.full_path}\n"
		f"Content-Type: {request.content_type}\n"
		f"Remote: {request.remote_addr}\n\n"
		f"{body[:3000]}"
	)


def _log(kind, summary, sn="", details=""):
	frappe.get_doc(
		{
			"doctype": "ADMS Bridge Log",
			"kind": kind,
			"device_sn": sn,
			"summary": summary[:140],
			"details": details,
		}
	).insert(ignore_permissions=True)


def clear_old_logs():
	days = cint(frappe.db.get_single_value(SETTINGS, "log_retention_days")) or 7
	frappe.db.delete("ADMS Bridge Log", {"creation": ["<", add_days(now_datetime(), -days)]})
