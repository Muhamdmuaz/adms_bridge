"""Serve the ZKTeco ADMS (iclock) endpoints from inside a Frappe site.

ADMS devices call fixed root paths (/iclock/cdata ...), so this runs as a
`before_request` hook: it answers /iclock/* itself and leaves every other URL alone.
"""
import traceback

import frappe
from frappe.utils import add_days, add_to_date, cint, now_datetime
from werkzeug.exceptions import HTTPException
from werkzeug.wrappers import Response

from adms_bridge.adms import protocol
from adms_bridge.adms.checkins import MAX_LISTED, import_punches

PREFIX = "/iclock/"
SETTINGS = "ADMS Bridge Settings"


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

	if action == "cdata":
		if request.method == "GET":
			return protocol.handshake_response(
				sn,
				stamp=(device.get("last_stamp") or "0"),
				trans_flag_style=settings.trans_flag_style or "Text",
				push_options=request.args.get("PushOptionsFlag") == "1",
			), 200
		if _is_attendance_upload(request):
			_receive_attlog(request, settings, device, sn, label)
	return protocol.OK, 200


def _is_attendance_upload(request) -> bool:
	"""Newer firmware says table=ATTLOG; the original protocol sends only Stamp=... for attendance
	and OpStamp=... for operation logs."""
	table = (request.args.get("table") or "").upper()
	if table:
		return table == "ATTLOG"
	return "Stamp" in request.args and "OpStamp" not in request.args


def _receive_attlog(request, settings, device, sn, label):
	punches, bad_lines = protocol.parse_attlog(request.get_data().decode("utf-8", "replace"))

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
		)
	finally:
		frappe.set_user(previous_user)

	# Only now (everything was processed) is it safe to remember how far this device has got.
	stamp = (request.args.get("Stamp") or "").strip()
	if stamp:
		frappe.db.set_value("ADMS Bridge Device", device.name, "last_stamp", stamp, update_modified=False)
		frappe.clear_document_cache(SETTINGS, SETTINGS)

	unmatched = summary["unmatched"]
	problems = bool(summary["rejected"] or unmatched or bad_lines)
	details = []
	if unmatched:
		details.append(
			"No Active employee has this Attendance Device ID, so these punches were NOT saved "
			"(the device considers them delivered):\n" + "\n".join(unmatched[:MAX_LISTED])
		)
	details += summary["reasons"][:MAX_LISTED]
	if bad_lines:
		details.append("Lines that could not be read:\n" + "\n".join(bad_lines[:20]))
	_log(
		"Warning" if problems else "Info",
		f"{len(punches)} punches: {summary['created']} created, {summary['repeat']} already recorded, "
		f"{summary['too_old']} before start date, {summary['rejected']} rejected, {len(unmatched)} unmatched",
		sn,
		"\n".join(details),
	)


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
