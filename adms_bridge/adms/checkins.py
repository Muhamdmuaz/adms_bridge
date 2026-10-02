"""Turn parsed ADMS punches into HRMS Employee Checkin records."""
import frappe
from frappe.utils import add_to_date, strip_html_tags

from adms_bridge.adms.protocol import STATUS_TO_LOG_TYPE, normalize_pin

LOG_TYPE_FROM_STATUS = "From device status"


def active_employees_by_pin() -> dict[str, str]:
	"""{normalized Attendance Device ID: Employee name} for Active employees."""
	rows = frappe.get_all(
		"Employee",
		filters={"status": "Active", "attendance_device_id": ["is", "set"]},
		fields=["name", "attendance_device_id"],
	)
	return {normalize_pin(row.attendance_device_id): row.name for row in rows}


def _already_recorded(employee: str, when, window_seconds: int) -> bool:
	window = max(int(window_seconds or 0), 0)
	return bool(
		frappe.db.exists(
			"Employee Checkin",
			{
				"employee": employee,
				"time": ["between", [add_to_date(when, seconds=-window), add_to_date(when, seconds=window)]],
			},
		)
	)


def import_punches(punches, *, device_label, log_type_mode, repeat_seconds, offset_minutes) -> dict:
	"""Create one Employee Checkin per new punch. Safe to run twice on the same punches.

	Only HRMS validation errors (inactive employee, strict shift without log type...) are
	absorbed and reported. Anything else (database trouble) propagates so the caller can
	refuse the request and the device retries later - no punch is lost.
	"""
	employees = active_employees_by_pin()
	summary = {"created": 0, "repeat": 0, "rejected": 0, "unknown_pins": set(), "reasons": []}

	for punch in sorted(punches, key=lambda p: p.time):
		employee = employees.get(normalize_pin(punch.pin))
		if not employee:
			summary["unknown_pins"].add(punch.pin)
			continue

		when = add_to_date(punch.time, minutes=offset_minutes or 0)
		if _already_recorded(employee, when, repeat_seconds):
			summary["repeat"] += 1
			continue

		log_type = STATUS_TO_LOG_TYPE.get(punch.status) if log_type_mode == LOG_TYPE_FROM_STATUS else None
		frappe.db.savepoint("adms_punch")
		try:
			frappe.get_doc(
				{
					"doctype": "Employee Checkin",
					"employee": employee,
					"time": when,
					"log_type": log_type,
					"device_id": device_label,
				}
			).insert(ignore_permissions=True)
			summary["created"] += 1
		except frappe.ValidationError as exc:
			frappe.db.rollback(save_point="adms_punch")
			summary["rejected"] += 1
			summary["reasons"].append(f"ID {punch.pin} at {when}: {strip_html_tags(str(exc))}")
	return summary
