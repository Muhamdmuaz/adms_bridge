"""Exercises the request flow against a tiny fake `frappe`. Skipped when real Frappe is installed.

This checks OUR logic (routing, device allow-list, old and new upload styles, stamps, de-duplication,
start date, responses, commit-before-short-circuit). It does not replace a first run on a real bench.
"""
import importlib
import sys
import types
from datetime import datetime, timedelta

import pytest

try:
	import frappe  # noqa: F401

	pytest.skip("real frappe installed; run bench tests instead", allow_module_level=True)
except ImportError:
	pass

from werkzeug.exceptions import HTTPException
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request


class Row(types.SimpleNamespace):
	def get(self, key, default=None):
		return getattr(self, key, default)


class FakeDB:
	def __init__(self):
		self.checkins, self.logs, self.commits, self.rollbacks, self.queries = [], [], 0, 0, 0
		self.device_rows = []
		self.shift_sync = {"Day": None, "Night": None}  # Shift Types with auto attendance
		self.shift_updates = 0

	def commit(self): self.commits += 1
	def rollback(self, **kw): self.rollbacks += 1
	def savepoint(self, name): pass
	def delete(self, *a, **k): pass
	def has_column(self, doctype, column): return True
	def get_single_value(self, *a): return 7

	def get_value(self, doctype, name, field):
		assert doctype == "ADMS Bridge Device"
		row = next(r for r in self.device_rows if r.name == name)
		return tuple(getattr(row, f, None) for f in field) if isinstance(field, list) else getattr(row, field, None)

	def set_value(self, doctype, name, field, value, update_modified=True):
		if doctype == "Shift Type":
			assert name == {"enable_auto_attendance": 1} and field == "last_sync_of_checkin"
			self.shift_updates += 1
			self.shift_sync = {k: value for k in self.shift_sync}
			return
		assert doctype == "ADMS Bridge Device"
		next(r for r in self.device_rows if r.name == name).__setattr__(field, value)

	def exists(self, doctype, filters):
		assert doctype == "ADMS Bridge Log"
		return any(l["device_sn"] == filters["device_sn"] for l in self.logs)


@pytest.fixture
def env(monkeypatch):
	db = FakeDB()
	device = Row(name="row1", serial_number="SN-1", device_name="front-door", enabled=1, last_stamp=None, last_seen=None, last_handshake=None)
	db.device_rows = [device]
	settings = Row(
		enabled=1, log_type_mode="Leave blank (Shift Type decides)", ignore_repeat_seconds=120,
		time_offset_minutes=0, debug_log_raw=0, import_from=None, trans_flag_style="Text", advance_shift_sync=1, round_rules=[], devices=[device],
	)
	settings.get = lambda k, d=None: getattr(settings, k, d)

	class Doc(types.SimpleNamespace):
		def insert(self, **kw):
			(db.logs if self.doctype == "ADMS Bridge Log" else db.checkins).append(dict(vars(self)))
			return self

	def get_all(doctype, filters=None, fields=None, limit_page_length=None, pluck=None, parent_doctype=None):
		db.queries += 1
		if doctype == "ADMS Bridge Device":
			return [r.last_seen for r in db.device_rows if r.enabled]
		if doctype == "Employee":
			return [Row(name="EMP-0001", attendance_device_id="007"), Row(name="EMP-0002", attendance_device_id="8")]
		assert doctype == "Employee Checkin"
		who = set(filters["employee"][1])
		lo, hi = filters["time"][1]
		return [Row(employee=c["employee"], time=c["time"], adms_raw_time=c.get("adms_raw_time")) for c in db.checkins if c["employee"] in who and lo <= c["time"] <= hi]

	fake = types.ModuleType("frappe")
	fake.local = types.SimpleNamespace(request=None)
	fake.db = db
	fake.session = types.SimpleNamespace(user="Guest")
	fake.set_user = lambda u: setattr(fake.session, "user", u)
	fake.get_cached_doc = lambda name: settings
	fake.clear_document_cache = lambda *a: None
	fake.get_doc = lambda d: Doc(**d)
	fake.get_all = get_all
	fake.ValidationError = type("ValidationError", (Exception,), {})
	utils = types.ModuleType("frappe.utils")
	utils.add_days = lambda d, n: d + timedelta(days=n)
	utils.add_to_date = lambda d, **k: d + timedelta(**{x: v for x, v in k.items() if x in ("seconds", "minutes", "hours", "days")})
	utils.cint = lambda v: int(v or 0)
	clock = types.SimpleNamespace(now=datetime(2026, 10, 5, 9, 0, 0))
	utils.now_datetime = lambda: clock.now
	utils.strip_html_tags = lambda s: s
	utils.get_datetime = lambda v: v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
	fake.utils = utils
	monkeypatch.setitem(sys.modules, "frappe", fake)
	monkeypatch.setitem(sys.modules, "frappe.utils", utils)
	for name in [m for m in sys.modules if m.startswith("adms_bridge.adms.") and m != "adms_bridge.adms.protocol"]:
		monkeypatch.delitem(sys.modules, name)
	handler = importlib.import_module("adms_bridge.adms.handler")
	checkins_module = importlib.import_module("adms_bridge.adms.checkins")
	shifts = {"EMP-0001": "Day", "EMP-0002": "Night"}
	lookups = []

	def fake_shift_lookup(employee, when):
		lookups.append((employee, when))
		return shifts.get(employee)

	checkins_module._shift_type_of = fake_shift_lookup

	def call(method, path_qs, body=""):
		path, _, query = path_qs.partition("?")
		builder = EnvironBuilder(path=path, query_string=query, method=method, data=body.encode(), content_type="text/plain")
		fake.local.request = Request(builder.get_environ())
		with pytest.raises(HTTPException) as caught:
			handler.before_request()
		resp = caught.value.response
		return resp.status_code, resp.get_data(as_text=True)

	return types.SimpleNamespace(call=call, db=db, settings=settings, fake=fake, device=device, handler=handler, clock=clock, shifts=shifts, lookups=lookups)


def test_other_urls_are_left_alone(env):
	env.fake.local.request = Request(EnvironBuilder(path="/app/home").get_environ())
	assert env.handler.before_request() is None


def test_handshake(env):
	status, text = env.call("GET", "/iclock/cdata?SN=SN-1&options=all&pushver=2.4.1&PushOptionsFlag=1")
	assert status == 200 and text.startswith("GET OPTION FROM: SN-1")
	assert "ServerVer=2.4.1" in text and "PushOptions=" in text and "Stamp=0" in text
	assert env.db.commits == 1


def test_new_style_attendance_creates_checkins_once(env):
	body = "7\t2026-10-02 08:55:01\t255\t15\n8\t2026-10-02 08:56:00\t255\t1\n99\t2026-10-02 08:57:00\t255\t1\n"
	assert env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=111", body) == (200, "OK\n")
	assert sorted(c["employee"] for c in env.db.checkins) == ["EMP-0001", "EMP-0002"]  # '007' matched '7'
	assert env.db.checkins[0]["device_id"] == "front-door"
	assert "1 unmatched" in env.db.logs[-1]["summary"]
	assert "ID 99 at 2026-10-02 08:57:00" in env.db.logs[-1]["details"]  # dropped punch is not lost silently
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=111", body)  # device re-sends: no duplicates
	assert len(env.db.checkins) == 2


def test_original_protocol_upload_without_table_parameter(env):
	"""Official PUSH SDK 2.0.1: attendance is POST /iclock/cdata?SN=..&Stamp=.. with no table=."""
	assert env.call("POST", "/iclock/cdata?SN=SN-1&Stamp=555", "7\t2026-10-02 09:00:00\t1\t0\r\n") == (200, "OK\n")
	assert len(env.db.checkins) == 1


def test_operation_log_upload_is_acknowledged_but_not_imported(env):
	assert env.call("POST", "/iclock/cdata?SN=SN-1&OpStamp=9", "USER PIN=7\tName=Ali\n") == (200, "OK\n")
	assert env.call("POST", "/iclock/cdata?SN=SN-1&table=OPERLOG&Stamp=9", "OPLOG 4\t0\n") == (200, "OK\n")
	assert env.call("POST", "/iclock/cdata?SN=SN-1&table=options", "~DeviceName=MB460") == (200, "OK\n")
	assert env.db.checkins == []


def test_stamp_is_remembered_and_returned_in_next_handshake(env):
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=424242", "7\t2026-10-02 09:00:00\t255\t15\n")
	assert env.device.last_stamp == "424242"
	_, text = env.call("GET", "/iclock/cdata?SN=SN-1&options=all")
	assert "ATTLOGStamp=424242" in text.splitlines()


def test_history_before_start_date_is_skipped(env):
	env.settings.import_from = "2026-10-02 00:00:00"
	body = "7\t2026-09-20 09:00:00\t255\t15\n7\t2026-10-02 09:00:00\t255\t15\n"
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", body)
	assert [str(c["time"]) for c in env.db.checkins] == ["2026-10-02 09:00:00"]
	assert "1 before start date" in env.db.logs[-1]["summary"]


def test_large_replay_uses_a_fixed_number_of_queries(env):
	start = datetime(2026, 10, 1, 6, 0, 0)
	body = "".join(f"{pin}\t{(start + timedelta(minutes=10 * i)).strftime('%Y-%m-%d %H:%M:%S')}\t255\t15\n" for i in range(300) for pin in ("7", "8"))
	env.db.queries = 0
	assert env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=9", body)[0] == 200
	assert len(env.db.checkins) == 600
	assert env.db.queries <= 3  # employees + one checkin lookup, independent of batch size


def test_unknown_device_refused_and_logged_once(env):
	assert env.call("GET", "/iclock/cdata?SN=EVIL&options=all") == (403, "UNKNOWN DEVICE\n")
	env.call("GET", "/iclock/cdata?SN=EVIL&options=all")
	assert len([l for l in env.db.logs if l["device_sn"] == "EVIL"]) == 1


def test_heartbeat_ping_registry_and_disabled(env):
	for path in ("/iclock/getrequest?SN=SN-1", "/iclock/ping?SN=SN-1", "/iclock/registry?SN=SN-1"):
		assert env.call("GET", path) == (200, "OK\n")
	env.settings.enabled = 0
	assert env.call("GET", "/iclock/getrequest?SN=SN-1")[0] == 503


def test_heartbeat_moves_shift_sync_point_so_attendance_can_be_created(env):
	"""HRMS ignores a Shift Type whose last_sync_of_checkin is empty, and only marks shifts that ended before it."""
	assert env.db.shift_sync["Day"] is None
	env.call("GET", "/iclock/getrequest?SN=SN-1")
	assert env.device.last_seen == datetime(2026, 10, 5, 9, 0, 0)
	assert env.db.shift_sync == {"Day": datetime(2026, 10, 5, 9, 0, 0), "Night": datetime(2026, 10, 5, 9, 0, 0)}


def test_handshake_alone_does_not_advance_it(env):
	env.call("GET", "/iclock/cdata?SN=SN-1&options=all")
	assert env.device.last_seen is None and env.db.shift_updates == 0
	assert env.device.last_handshake == datetime(2026, 10, 5, 9, 0, 0)


def test_reconnected_device_gets_time_to_upload_its_backlog(env):
	"""After an outage the machine reconnects and sends what it stored. Moving the sync point at once could
	let HRMS mark people Absent before those punches arrive."""
	env.call("GET", "/iclock/cdata?SN=SN-1&options=all")
	env.clock.now += timedelta(seconds=90)
	env.call("GET", "/iclock/getrequest?SN=SN-1")  # heartbeat right after reconnecting
	assert env.db.shift_updates == 0
	env.clock.now += timedelta(seconds=215)  # 305 s after the handshake
	env.call("GET", "/iclock/getrequest?SN=SN-1")
	assert env.db.shift_updates == 1 and env.db.shift_sync["Day"] == datetime(2026, 10, 5, 9, 5, 5)


def test_updates_are_throttled_to_once_a_minute(env):
	env.call("GET", "/iclock/getrequest?SN=SN-1")
	env.clock.now += timedelta(seconds=30)
	env.call("GET", "/iclock/getrequest?SN=SN-1")
	assert env.db.shift_updates == 1
	env.clock.now += timedelta(seconds=31)
	env.call("GET", "/iclock/getrequest?SN=SN-1")
	assert env.db.shift_updates == 2 and env.db.shift_sync["Day"] == datetime(2026, 10, 5, 9, 1, 1)


def test_silent_second_device_holds_attendance_back(env):
	env.db.device_rows.append(Row(name="row2", serial_number="SN-2", device_name="gate", enabled=1, last_stamp=None, last_seen=None, last_handshake=None))
	env.call("GET", "/iclock/getrequest?SN=SN-1")
	assert env.db.shift_updates == 0  # SN-2 never connected: do not mark its people absent
	env.db.device_rows[1].last_seen = datetime(2026, 10, 5, 8, 30, 0)
	env.clock.now += timedelta(minutes=2)
	env.call("GET", "/iclock/getrequest?SN=SN-1")
	assert env.db.shift_sync["Day"] == datetime(2026, 10, 5, 8, 30, 0)  # the oldest of the two


def test_switch_off_leaves_shift_types_alone(env):
	env.settings.advance_shift_sync = 0
	env.call("GET", "/iclock/getrequest?SN=SN-1")
	assert env.device.last_seen is not None and env.db.shift_updates == 0


def test_punch_upload_also_counts_as_alive(env):
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=5", "7\t2026-10-05 08:59:00\t255\t15\n")
	assert env.db.shift_sync["Day"] == datetime(2026, 10, 5, 9, 0, 0)


def _rule(round_to="08:00:00", before=15, after=0, enabled=1, shift_type="Day"):
	return Row(enabled=enabled, round_to=round_to, minutes_before=before, minutes_after=after, shift_type=shift_type)


def test_only_punches_near_a_rule_time_are_rounded_and_the_real_time_is_kept(env):
	env.settings.round_rules = [_rule("08:00:00", before=15)]
	body = "7\t2026-10-05 07:50:10\t255\t15\n7\t2026-10-05 09:30:00\t255\t15\n"
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", body)
	by_raw = {c["adms_raw_time"]: c for c in env.db.checkins}
	assert by_raw[datetime(2026, 10, 5, 7, 50, 10)]["time"] == datetime(2026, 10, 5, 8, 0, 0)
	assert by_raw[datetime(2026, 10, 5, 9, 30, 0)]["time"] == datetime(2026, 10, 5, 9, 30, 0)  # not near any rule: untouched
	assert "1 rounded" in env.db.logs[-1]["summary"]


def test_rounding_follows_the_employees_shift_type(env):
	"""Same clock time, two people: the Day-shift rule rounds only the Day-shift employee."""
	env.settings.round_rules = [_rule("08:00:00", before=15, shift_type="Day")]
	body = "7\t2026-10-05 07:50:00\t255\t15\n8\t2026-10-05 07:50:00\t255\t15\n"
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", body)
	by_employee = {c["employee"]: c["time"] for c in env.db.checkins}
	assert by_employee == {"EMP-0001": datetime(2026, 10, 5, 8, 0, 0), "EMP-0002": datetime(2026, 10, 5, 7, 50, 0)}


def test_employee_without_a_shift_is_never_rounded(env):
	env.settings.round_rules = [_rule("08:00:00", before=15)]
	env.shifts.clear()
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", "7\t2026-10-05 07:50:00\t255\t15\n")
	assert env.db.checkins[0]["time"] == datetime(2026, 10, 5, 7, 50, 0)


def test_rule_without_a_shift_type_applies_to_nobody(env):
	env.settings.round_rules = [_rule("08:00:00", before=15, shift_type="")]
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", "7\t2026-10-05 07:50:00\t255\t15\n")
	assert env.db.checkins[0]["time"] == datetime(2026, 10, 5, 7, 50, 0) and env.lookups == []


def test_shift_lookup_happens_only_for_punches_near_a_rule(env):
	env.settings.round_rules = [_rule("08:00:00", before=15)]
	body = "".join(f"7\t2026-10-05 {10 + i // 6:02d}:{(i % 6) * 10:02d}:00\t255\t15\n" for i in range(30))
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", body)
	assert len(env.db.checkins) == 30 and env.lookups == []
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=2", "7\t2026-10-06 07:50:00\t255\t15\n")
	assert len(env.lookups) == 1


def test_a_resent_rounded_punch_is_not_duplicated(env):
	env.settings.round_rules = [_rule("08:00:00", before=15)]
	body = "7\t2026-10-05 07:50:10\t255\t15\n"
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", body)
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", body)  # machine retries the same punch
	assert len(env.db.checkins) == 1


def test_two_touches_that_round_to_the_same_time_make_one_checkin(env):
	env.settings.round_rules = [_rule("08:00:00", before=15)]
	body = "7\t2026-10-05 07:50:00\t255\t15\n7\t2026-10-05 07:56:00\t255\t15\n"
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", body)
	assert [c["time"] for c in env.db.checkins] == [datetime(2026, 10, 5, 8, 0, 0)]
	assert "1 already recorded" in env.db.logs[-1]["summary"]


def test_disabled_or_empty_rules_change_nothing(env):
	env.settings.round_rules = [_rule("08:00:00", before=15, enabled=0), _rule("08:00:00", before=0, after=0)]
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", "7\t2026-10-05 07:50:10\t255\t15\n")
	assert env.db.checkins[0]["time"] == datetime(2026, 10, 5, 7, 50, 10)


def test_timedelta_valued_time_field_from_a_real_site_works(env):
	env.settings.round_rules = [_rule(timedelta(hours=17), before=0, after=30)]
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", "7\t2026-10-05 17:20:00\t255\t15\n")
	assert env.db.checkins[0]["time"] == datetime(2026, 10, 5, 17, 0, 0)
