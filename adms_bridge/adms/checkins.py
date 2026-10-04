"""Turn parsed ADMS punches into HRMS Employee Checkin records."""
import frappe
from frappe.utils import add_to_date, get_datetime, strip_html_tags

from adms_bridge.adms.protocol import STATUS_TO_LOG_TYPE, normalize_pin

LOG_TYPE_FROM_STATUS = "From device status"
MAX_LISTED = 50  # how many unmatched/rejected punches are written out in the log


def active_employees_by_pin() -> dict[str, str]:
	"""{normalized Attendance Device ID: Employee name} for Active employees."""
	rows = frappe.get_all(
		"Employee",
		filters={"status": "Active", "attendance_device_id": ["is", "set"]},
		fields=["name", "attendance_device_id"],
	)
	return {normalize_pin(row.attendance_device_id): row.name for row in rows}


def _existing_checkins(employees: set[str], first, last, window: int) -> dict[str, list]:
	"""All check-ins of these employees around the batch, fetched with ONE query."""
	if not employees:
		return {}
	rows = frappe.get_all(
		"Employee Checkin",
		filters={
			"employee": ["in", sorted(employees)],
			"time": ["between", [add_to_date(first, seconds=-window), add_to_date(last, seconds=window)]],
		},
		fields=["employee", "time"],
		limit_page_length=0,
	)
	found: dict[str, list] = {}
	for row in rows:
		found.setdefault(row.employee, []).append(get_datetime(row.time))
	return found


def import_punches(
	punches, *, device_label, log_type_mode, repeat_seconds, offset_minutes, import_from=None
) -> dict:
	"""Create one Employee Checkin per new punch. Safe to run twice on the same punches.

	- Punches before `import_from` are skipped (a new device re-sends its whole history).
	- A punch within `repeat_seconds` of an existing check-in of the same employee is skipped.
	- Only HRMS validation errors (inactive employee, ...) are absorbed and reported. Anything else
	  (database trouble) propagates, so the caller can refuse the request and the device retries later.
	"""
	window = max(int(repeat_seconds or 0), 0)
	summary = {"created": 0, "repeat": 0, "rejected": 0, "too_old": 0, "unmatched": [], "reasons": []}
	employees = active_employees_by_pin()
	cutoff = get_datetime(import_from) if import_from else None

	ready = []
	for punch in sorted(punches, key=lambda p: p.time):
		when = add_to_date(punch.time, minutes=offset_minutes or 0)
		if cutoff and when < cutoff:
			summary["too_old"] += 1
			continue
		employee = employees.get(normalize_pin(punch.pin))
		if not employee:
			summary["unmatched"].append(f"ID {punch.pin} at {when}")
			continue
		ready.append((punch, employee, when))
	if not ready:
		return summary

	known = _existing_checkins({e for _, e, _ in ready}, ready[0][2], ready[-1][2], window)

	for punch, employee, when in ready:
		seen = known.setdefault(employee, [])
		if any(abs((when - earlier).total_seconds()) <= window for earlier in seen):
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
			seen.append(when)
			summary["created"] += 1
		except frappe.ValidationError as exc:
			frappe.db.rollback(save_point="adms_punch")
			summary["rejected"] += 1
			summary["reasons"].append(f"ID {punch.pin} at {when}: {strip_html_tags(str(exc))}")
	return summary
