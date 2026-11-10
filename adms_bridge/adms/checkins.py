"""Turn parsed ADMS punches into HRMS Employee Checkin records."""
import frappe
from frappe.utils import add_to_date, get_datetime, strip_html_tags

from adms_bridge.adms.protocol import STATUS_TO_LOG_TYPE, normalize_pin, snap_punch

LOG_TYPE_FROM_STATUS = "From device status"
MAX_LISTED = 50  # how many unmatched/rejected punches are written out in the log
RAW_FIELD = "adms_raw_time"  # custom field on Employee Checkin: the punch exactly as the machine recorded it


def active_employees_by_pin() -> dict[str, str]:
	"""{normalized Attendance Device ID: Employee name} for Active employees."""
	rows = frappe.get_all(
		"Employee",
		filters={"status": "Active", "attendance_device_id": ["is", "set"]},
		fields=["name", "attendance_device_id"],
	)
	return {normalize_pin(row.attendance_device_id): row.name for row in rows}


def _existing_checkins(employees, first, last, reach: int, with_raw: bool) -> dict[str, list]:
	"""(raw time, stored time) of these employees' check-ins around the batch, fetched with ONE query."""
	if not employees:
		return {}
	rows = frappe.get_all(
		"Employee Checkin",
		filters={
			"employee": ["in", sorted(employees)],
			"time": ["between", [add_to_date(first, seconds=-reach), add_to_date(last, seconds=reach)]],
		},
		fields=["employee", "time"] + ([RAW_FIELD] if with_raw else []),
		limit_page_length=0,
	)
	found: dict[str, list] = {}
	for row in rows:
		stored = get_datetime(row.time)
		raw = get_datetime(row.get(RAW_FIELD)) if with_raw and row.get(RAW_FIELD) else stored
		found.setdefault(row.employee, []).append((raw, stored))
	return found


def _shift_type_of(employee: str, when) -> str | None:
	"""Name of the Shift Type this employee's punch belongs to (HRMS's own rule, incl. Default Shift)."""
	from hrms.hr.doctype.shift_assignment.shift_assignment import get_actual_start_end_datetime_of_shift

	timings = get_actual_start_end_datetime_of_shift(employee, when, True)
	return timings.shift_type.name if timings else None


def import_punches(
	punches,
	*,
	device_label,
	log_type_mode,
	repeat_seconds,
	offset_minutes,
	import_from=None,
	round_rules=(),
) -> dict:
	"""Create one Employee Checkin per new punch. Safe to run twice on the same punches.

	- Punches before `import_from` are skipped (a new device re-sends its whole history).
	- Punches that fall inside a rounding rule's window, for an employee on that rule's Shift Type, are stored
	  at the rule's exact time; the real punch time is kept in `adms_raw_time`. Every other punch is untouched.
	- A punch within `repeat_seconds` of an existing check-in of the same employee is skipped
	  (compared on the real punch times, so a re-sent punch is recognised even after rounding).
	- Punches whose ID matches no Active employee are listed in `unmatched` (text) and `unmatched_punches`
	  (the original punch objects, so a caller can send them on to another site).
	- Only HRMS validation errors (inactive employee, ...) are absorbed and reported. Anything else
	  (database trouble) propagates, so the caller can refuse the request and the device retries later.
	"""
	window = max(int(repeat_seconds or 0), 0)
	summary = {
		"created": 0, "repeat": 0, "rejected": 0, "too_old": 0, "rounded": 0,
		"unmatched": [], "unmatched_punches": [], "reasons": [],
	}
	employees = active_employees_by_pin()
	cutoff = get_datetime(import_from) if import_from else None
	with_raw = bool(frappe.db.has_column("Employee Checkin", RAW_FIELD))
	reach = window + max([0] + [max(r.before, r.after) * 60 for r in round_rules])

	ready = []
	for punch in sorted(punches, key=lambda p: p.time):
		raw = add_to_date(punch.time, minutes=offset_minutes or 0)
		if cutoff and raw < cutoff:
			summary["too_old"] += 1
			continue
		employee = employees.get(normalize_pin(punch.pin))
		if not employee:
			summary["unmatched"].append(f"ID {punch.pin} at {raw}")
			summary["unmatched_punches"].append(punch)  # as received (offset not applied), for forwarding
			continue
		ready.append((punch, employee, raw, snap_punch(raw, round_rules, lambda t, e=employee: _shift_type_of(e, t))))
	if not ready:
		return summary

	times = [raw for _, _, raw, _ in ready]
	known = _existing_checkins({e for _, e, _, _ in ready}, min(times), max(times), reach, with_raw)

	for punch, employee, raw, when in ready:
		seen = known.setdefault(employee, [])
		if any(abs((raw - e_raw).total_seconds()) <= window or when == e_time for e_raw, e_time in seen):
			summary["repeat"] += 1
			continue

		log_type = STATUS_TO_LOG_TYPE.get(punch.status) if log_type_mode == LOG_TYPE_FROM_STATUS else None
		doc = {
			"doctype": "Employee Checkin",
			"employee": employee,
			"time": when,
			"log_type": log_type,
			"device_id": device_label,
		}
		if with_raw:
			doc[RAW_FIELD] = raw
		frappe.db.savepoint("adms_punch")
		try:
			frappe.get_doc(doc).insert(ignore_permissions=True)
			seen.append((raw, when))
			summary["created"] += 1
			summary["rounded"] += int(when != raw)
		except frappe.ValidationError as exc:
			frappe.db.rollback(save_point="adms_punch")
			summary["rejected"] += 1
			summary["reasons"].append(f"ID {punch.pin} at {when}: {strip_html_tags(str(exc))}")
	return summary
