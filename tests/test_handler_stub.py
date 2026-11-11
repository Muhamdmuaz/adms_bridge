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
		self.queue = []
		self.commands = []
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

	def set_value(self, doctype, name, field, value=None, update_modified=True):
		if doctype == "ADMS Bridge Forward Queue":
			next(q for q in self.queue if q["name"] == name).update(field)
			return
		if doctype == "ADMS Bridge Device Command":
			next(c for c in self.commands if str(c["name"]) == str(name)).update(field)
			return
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
			target = {"ADMS Bridge Log": db.logs, "ADMS Bridge Forward Queue": db.queue, "ADMS Bridge Device Command": db.commands}.get(self.doctype, db.checkins)
			if self.doctype == "ADMS Bridge Forward Queue":
				self.name = f"Q{len(db.queue) + 1}"
			if self.doctype == "ADMS Bridge Device Command":
				self.name, self.attempts, self.sent_on = len(db.commands) + 1, 0, None
				self.remote_reported = 0
			target.append(dict(vars(self)))
			return self

	def get_all(doctype, filters=None, fields=None, limit_page_length=None, pluck=None, parent_doctype=None, order_by=None):
		db.queries += 1
		if doctype == "ADMS Bridge Device":
			return [Row(last_seen=r.last_seen, forward_to_site=r.get("forward_to_site"), forward_only_unmatched=r.get("forward_only_unmatched")) for r in db.device_rows if r.enabled]
		if doctype == "ADMS Bridge Forward Queue" and "status" in filters:
			wanted = filters["status"][1]
			return [Row(**q) for q in sorted(db.queue, key=lambda q: q["punch_time"]) if q["status"] in wanted]
		if doctype == "ADMS Bridge Forward Queue":
			lo, hi = filters["punch_time"][1]
			return [Row(pin=q["pin"], punch_time=q["punch_time"]) for q in db.queue if q["device_sn"] == filters["device_sn"] and lo <= q["punch_time"] <= hi]
		if doctype == "ADMS Bridge Device Command":
			def keep(c):
				for k, v in filters.items():
					if v == ["is", "set"]:
						if not c.get(k):
							return False
						continue
					want = v[1] if isinstance(v, list) else [v]
					if str(c.get(k)) not in [str(x) for x in want]:
						return False
				return True
			return [Row(**c) for c in db.commands if keep(c)]
		if doctype == "Employee" and filters and filters.get("status") == "Active":
			return [Row(name="EMP-0001", employee_name="Ali", attendance_device_id="007"), Row(name="EMP-0002", employee_name="Bilal", attendance_device_id="8")]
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
	fake.enqueued = []
	fake.enqueue = lambda method, **kw: fake.enqueued.append(method)
	fake.get_traceback = lambda: "tb"
	fake.whitelist = lambda *a, **k: (a[0] if a and callable(a[0]) else (lambda f: f))
	fake.only_for = lambda *a, **k: None
	fake.roles = ["ADMS Bridge Remote"]
	fake.get_roles = lambda *a: list(fake.roles)
	fake.PermissionError = type("PermissionError", (Exception,), {})
	def _throw(msg, *a, **k): raise Exception(msg)
	fake.throw = _throw

	class FakeCache(dict):
		def get_value(self, key): return self.get(key)
		def set_value(self, key, value, expires_in_sec=None): self[key] = value
		def delete_value(self, key): self.pop(key, None)

	fake.cache = FakeCache()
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
		package = sys.modules.get("adms_bridge.adms")
		if package is not None and hasattr(package, name.rsplit(".", 1)[1]):
			monkeypatch.delattr(package, name.rsplit(".", 1)[1])  # `from adms_bridge.adms import x` must see the fresh module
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


# ---- forwarding a machine's punches to another site ----

def _forwarding(env):
	env.device.forward_to_site = "https://cwc.example.com"
	env.device.forward_api_key = "k"
	return env


def test_forwarding_device_queues_punches_instead_of_creating_checkins(env):
	_forwarding(env)
	body = "1001\t2026-10-05 08:01:00\t0\t1\n1002\t2026-10-05 08:03:00\t0\t1\n"
	assert env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=77", body) == (200, "OK\n")
	assert env.db.checkins == []
	assert [(q["pin"], q["punch_time"], q["status"], q["target_site"]) for q in env.db.queue] == [
		("1001", datetime(2026, 10, 5, 8, 1), "Pending", "https://cwc.example.com"),
		("1002", datetime(2026, 10, 5, 8, 3), "Pending", "https://cwc.example.com"),
	]
	assert env.fake.enqueued == ["adms_bridge.adms.forward.process_queue"]
	assert env.device.last_stamp == "77"
	assert env.db.commits >= 1


def test_forwarded_punches_are_queued_once_even_if_resent(env):
	_forwarding(env)
	body = "01001\t2026-10-05 08:01:00\t0\t1\n"
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", body)
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", body)
	assert len(env.db.queue) == 1 and env.db.queue[0]["pin"] == "1001"
	assert env.fake.enqueued == ["adms_bridge.adms.forward.process_queue"]  # nothing new the second time


def test_forwarding_respects_start_date_and_offset(env):
	_forwarding(env)
	env.settings.import_from = datetime(2026, 10, 5, 0, 0)
	env.settings.time_offset_minutes = 60
	body = "5\t2026-10-04 22:00:00\t0\t1\n5\t2026-10-05 08:00:00\t0\t1\n"
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", body)
	assert [q["punch_time"] for q in env.db.queue] == [datetime(2026, 10, 5, 9, 0)]


def test_forwarding_machine_does_not_hold_this_sites_attendance(env):
	from types import SimpleNamespace as NS
	other = Row(name="row2", serial_number="SN-2", device_name="factory", enabled=1, last_stamp=None,
		last_seen=None, last_handshake=None, forward_to_site="https://cwc.example.com")
	env.db.device_rows.append(other)
	env.settings.devices.append(other)
	env.call("GET", "/iclock/getrequest?SN=SN-1")
	assert env.db.shift_sync["Day"] == env.clock.now  # the silent factory machine is ignored


class FakeRemote:
	"""Stands in for the other site's REST API."""
	employees = {"1001": "HR-EMP-1", "1002": "HR-EMP-2"}
	down = False
	saves_now = False
	calls = 0

	def __init__(self, device):
		self.created = FakeRemote.created
		FakeRemote.calls += 1
		if FakeRemote.down:
			raise ConnectionError("site unreachable")

	def employees_by_pin(self):
		return dict(FakeRemote.employees)

	def existing_checkins(self, employees, first, last):
		out = {}
		for emp, t in self.created:
			if emp in employees and first <= t <= last:
				out.setdefault(emp, []).append(t)
		return out

	def active_employees(self):
		return [dict(e) for e in FakeRemote.staff]

	def pending_machine_commands(self):
		return [dict(m) for m in FakeRemote.mc if m["status"] == "Pending"]

	def update_machine_command(self, name, values):
		if FakeRemote.put_down:
			raise ConnectionError("site unreachable")
		next(m for m in FakeRemote.mc if m["name"] == name).update(values)

	def create_checkin(self, employee, when, device_id):
		if employee == "HR-EMP-2" and FakeRemote.refuse_2:
			raise FakeRemote.refused("Employee HR-EMP-2 is not active")
		self.created.append((employee, when))
		if FakeRemote.saves_now:  # the other site replaced the time (no write permission on that field)
			return f"CHK-{len(self.created)}", datetime(2026, 10, 5, 9, 30)
		return f"CHK-{len(self.created)}", when


@pytest.fixture
def remote(env):
	forward = importlib.import_module("adms_bridge.adms.forward")
	FakeRemote.created, FakeRemote.down, FakeRemote.refuse_2, FakeRemote.saves_now = [], False, False, False
	FakeRemote.calls = 0
	FakeRemote.mc, FakeRemote.put_down, FakeRemote.staff = [], False, []
	FakeRemote.employees = {"1001": "HR-EMP-1", "1002": "HR-EMP-2"}
	FakeRemote.refused = forward.RemoteRefused
	forward.RemoteSite = FakeRemote
	_forwarding(env)
	return types.SimpleNamespace(forward=forward, created=FakeRemote.created, cls=FakeRemote)


def _upload(env, body):
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", body)


def test_queue_is_sent_to_the_other_site(env, remote):
	_upload(env, "1001\t2026-10-05 08:01:00\t0\t1\n2\t2026-10-05 08:02:00\t0\t1\n")
	remote.forward.process_queue()
	assert remote.created == [("HR-EMP-1", datetime(2026, 10, 5, 8, 1))]
	q = {x["pin"]: x for x in env.db.queue}
	assert q["1001"]["status"] == "Sent" and q["1001"]["remote_checkin"] == "CHK-1"
	assert q["2"]["status"] == "Unmatched"
	# the ID is added to the employee over there: the next retry (daily, or on saving settings) brings it in
	remote.cls.employees["2"] = "HR-EMP-9"
	remote.forward.process_queue(include_failed=True)
	assert remote.created[-1] == ("HR-EMP-9", datetime(2026, 10, 5, 8, 2)) and q["2"]["status"] == "Sent"
	remote.forward.process_queue()
	assert len(remote.created) == 2  # Sent rows are never sent again


def test_punch_already_on_the_other_site_is_not_doubled(env, remote):
	remote.created.append(("HR-EMP-1", datetime(2026, 10, 5, 8, 0, 30)))
	_upload(env, "1001\t2026-10-05 08:01:00\t0\t1\n")
	remote.forward.process_queue()
	assert len(remote.created) == 1 and env.db.queue[0]["status"] == "Sent"


def test_site_down_keeps_punches_for_the_next_run(env, remote):
	_upload(env, "1001\t2026-10-05 08:01:00\t0\t1\n")
	remote.cls.down = True
	remote.forward.process_queue()
	assert env.db.queue[0]["status"] == "Failed" and remote.created == []
	remote.cls.down = False
	remote.forward.retry_waiting()
	assert env.db.queue[0]["status"] == "Sent" and len(remote.created) == 1


def test_one_refused_checkin_does_not_stop_the_others(env, remote):
	remote.cls.refuse_2 = True
	_upload(env, "1002\t2026-10-05 08:00:00\t0\t1\n1001\t2026-10-05 08:01:00\t0\t1\n")
	remote.forward.process_queue()
	q = {x["pin"]: x for x in env.db.queue}
	assert q["1002"]["status"] == "Failed" and "not active" in q["1002"]["last_error"]
	assert q["1001"]["status"] == "Sent"


# ---- shared machine: only punches that match nobody here go to the other site (v0.7) ----

def _shared(env):
	_forwarding(env)
	env.device.forward_only_unmatched = 1
	return env


def test_shared_machine_keeps_our_people_here_and_forwards_the_rest(env):
	_shared(env)
	body = "7\t2026-10-05 08:00:00\t0\t1\n1001\t2026-10-05 08:01:00\t0\t1\n"
	assert env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=5", body) == (200, "OK\n")
	assert [c["employee"] for c in env.db.checkins] == ["EMP-0001"]  # ID 7 is ours: a check-in here
	assert [(q["pin"], q["status"]) for q in env.db.queue] == [("1001", "Pending")]  # 1001 is nobody here
	assert env.fake.enqueued == ["adms_bridge.adms.forward.process_queue"]
	log = env.db.logs[-1]
	assert "1 created" in log["summary"] and "1 forwarded" in log["summary"] and log["kind"] == "Info"
	assert "sent on to https://cwc.example.com" in log["details"]
	assert env.device.last_stamp == "5"


def test_shared_machine_resend_creates_and_queues_nothing_twice(env):
	_shared(env)
	body = "7\t2026-10-05 08:00:00\t0\t1\n1001\t2026-10-05 08:01:00\t0\t1\n"
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=5", body)
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=5", body)
	assert len(env.db.checkins) == 1 and len(env.db.queue) == 1


def test_shared_machine_forwards_with_offset_and_start_date_applied_once(env):
	_shared(env)
	env.settings.import_from = datetime(2026, 10, 5, 0, 0)
	env.settings.time_offset_minutes = 60
	body = "1001\t2026-10-04 22:00:00\t0\t1\n1001\t2026-10-05 08:00:00\t0\t1\n"
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", body)
	assert [q["punch_time"] for q in env.db.queue] == [datetime(2026, 10, 5, 9, 0)]


def test_shared_machine_forwarded_punches_reach_the_other_site(env, remote):
	env.device.forward_only_unmatched = 1
	_upload(env, "8\t2026-10-05 08:00:00\t0\t1\n1002\t2026-10-05 08:05:00\t0\t1\n")
	remote.forward.process_queue()
	assert [c["employee"] for c in env.db.checkins] == ["EMP-0002"]
	assert remote.created == [("HR-EMP-2", datetime(2026, 10, 5, 8, 5))]


def test_shared_machine_still_counts_for_this_sites_attendance(env):
	other = Row(name="row2", serial_number="SN-2", device_name="factory", enabled=1, last_stamp=None,
		last_seen=None, last_handshake=None, forward_to_site="https://cwc.example.com", forward_only_unmatched=1)
	env.db.device_rows.append(other)
	env.settings.devices.append(other)
	env.call("GET", "/iclock/getrequest?SN=SN-1")
	assert env.db.shift_sync["Day"] is None  # the silent shared machine holds this site back, like any local one


def test_untick_means_whole_machine_is_forwarded_as_before(env):
	_forwarding(env)
	env.device.forward_only_unmatched = 0
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", "7\t2026-10-05 08:00:00\t0\t1\n")
	assert env.db.checkins == [] and [q["pin"] for q in env.db.queue] == ["7"]


def test_plain_machine_still_reports_unmatched_as_not_saved(env):
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG&Stamp=1", "99\t2026-10-05 08:00:00\t0\t1\n")
	assert env.db.queue == [] and env.db.logs[-1]["kind"] == "Warning"
	assert "1 unmatched" in env.db.logs[-1]["summary"] and "NOT saved" in env.db.logs[-1]["details"]


def test_time_replaced_by_the_other_site_is_reported_and_never_resent(env, remote):
	remote.cls.saves_now = True
	_upload(env, "1001\t2026-10-05 08:01:00\t0\t1\n")
	remote.forward.process_queue()
	row = env.db.queue[0]
	assert row["status"] == "Sent" and "TIME CHANGED" in row["last_error"] and row["remote_checkin"] == "CHK-1"
	log = env.db.logs[-1]
	assert log["kind"] == "Warning" and "1 TIME CHANGED" in log["summary"] and "CHK-1" in log["details"]
	remote.forward.process_queue()
	assert len(remote.created) == 1  # not sent a second time


def test_matching_time_is_a_normal_send(env, remote):
	_upload(env, "1001\t2026-10-05 08:01:00\t0\t1\n")
	remote.forward.process_queue()
	assert env.db.queue[0]["status"] == "Sent" and not env.db.queue[0]["last_error"]
	assert env.db.logs[-1]["kind"] == "Info"


# ---- like a local import: one try per punch, no 4-minute loop; retry daily or on saving settings (v0.8) ----

def test_failed_punch_is_not_resent_on_its_own(env, remote):
	_upload(env, "1001\t2026-10-05 08:01:00\t0\t1\n")
	remote.cls.down = True
	logs = len(env.db.logs)
	remote.forward.process_queue()
	assert env.db.queue[0]["status"] == "Failed" and remote.cls.calls == 1 and len(env.db.logs) == logs + 1
	for _ in range(30):
		remote.forward.process_queue()
	assert remote.cls.calls == 1 and env.db.queue[0]["attempts"] == 1 and len(env.db.logs) == logs + 1


def test_new_punch_while_site_down_tries_only_itself_and_is_not_logged_again(env, remote):
	remote.cls.down = True
	_upload(env, "1001\t2026-10-05 08:01:00\t0\t1\n")
	remote.forward.process_queue()
	logs = len(env.db.logs)
	_upload(env, "1002\t2026-10-05 08:05:00\t0\t1\n")
	remote.forward.process_queue()
	q = {x["pin"]: x for x in env.db.queue}
	assert q["1001"]["attempts"] == 1 and q["1002"]["status"] == "Failed"
	assert len([l for l in env.db.logs[logs:] if "failed" in l["summary"]]) == 0  # same failure: logged once


def test_daily_retry_sends_failed_and_unmatched_and_says_it_works_again(env, remote):
	remote.cls.down = True
	_upload(env, "1001\t2026-10-05 08:01:00\t0\t1\n")
	remote.forward.process_queue()
	remote.cls.down = False
	remote.forward.retry_waiting()
	assert env.db.queue[0]["status"] == "Sent" and "works again" in env.db.logs[-1]["summary"]


def test_still_broken_is_logged_again_only_after_hours(env, remote):
	remote.cls.down = True
	_upload(env, "1001\t2026-10-05 08:01:00\t0\t1\n")
	remote.forward.process_queue()
	logs = len(env.db.logs)
	env.clock.now += timedelta(hours=1)
	remote.forward.retry_waiting()
	assert len(env.db.logs) == logs
	env.clock.now += timedelta(hours=6)
	remote.forward.retry_waiting()
	assert len(env.db.logs) == logs + 1 and "tries in a row" in env.db.logs[-1]["summary"]


def test_same_refusal_is_logged_once(env, remote):
	remote.cls.refuse_2 = True
	_upload(env, "1002\t2026-10-05 08:00:00\t0\t1\n")
	remote.forward.process_queue()
	logs = len(env.db.logs)
	remote.forward.retry_waiting()
	assert env.db.queue[0]["status"] == "Failed" and env.db.queue[0]["attempts"] == 2
	assert len(env.db.logs) == logs  # retried quietly


def test_paused_machine_keeps_queuing_but_sends_nothing(env, remote):
	env.device.forward_paused = 1
	_upload(env, "1001\t2026-10-05 08:01:00\t0\t1\n")
	logs = len(env.db.logs)
	remote.forward.process_queue()
	remote.forward.retry_waiting()
	assert env.db.queue[0]["status"] == "Pending" and remote.cls.calls == 0 and len(env.db.logs) == logs
	env.device.forward_paused = 0
	remote.forward.process_queue()
	assert env.db.queue[0]["status"] == "Sent"


# ---- v0.9: users go from the ERP to the machine (getrequest commands) ----

class Emp(Row):
	def __init__(self, before=None, **kw):
		super().__init__(**kw)
		self._before = before
	def get_doc_before_save(self):
		return self._before


def test_no_push_device_means_no_commands(env):
	cmd = env.handler.commands
	cmd.employee_changed(Emp(name="EMP-9", employee_name="Haq Nawaz", attendance_device_id="46", status="Active"))
	assert env.db.commands == []
	status, text = env.call("GET", "/iclock/getrequest?SN=SN-1")
	assert (status, text) == (200, "OK\n")


def test_new_employee_is_sent_to_the_machine_and_confirmed(env):
	env.device.push_employees = 1
	cmd = env.handler.commands
	cmd.employee_changed(Emp(name="EMP-9", employee_name="Haq Nawaz", attendance_device_id="046", status="Active"))
	cmd.employee_changed(Emp(name="EMP-9", employee_name="Haq Nawaz", attendance_device_id="046", status="Active"))  # saved twice
	assert len(env.db.commands) == 1
	status, text = env.call("GET", "/iclock/getrequest?SN=SN-1")
	assert text == "C:1:DATA UPDATE USERINFO PIN=46\tName=Haq Nawaz\tPri=0\tPasswd=\tCard=\tGrp=1\tTZ=0000000100000000\tVerify=0\n"
	assert env.db.commands[0]["status"] == "Sent"
	status, text = env.call("GET", "/iclock/getrequest?SN=SN-1")
	assert text == "OK\n"  # not sent twice while waiting for the answer
	env.call("POST", "/iclock/devicecmd?SN=SN-1", "ID=1&Return=0&CMD=DATA\n")
	assert env.db.commands[0]["status"] == "Done"


def test_unanswered_command_is_resent_then_given_up(env):
	env.device.push_employees = 1
	env.handler.commands.employee_changed(Emp(name="EMP-9", employee_name="X", attendance_device_id="46", status="Active"))
	for _ in range(3):
		assert env.call("GET", "/iclock/getrequest?SN=SN-1")[1].startswith("C:1:")
		env.clock.now += timedelta(minutes=11)
	assert env.call("GET", "/iclock/getrequest?SN=SN-1")[1] == "OK\n"
	assert env.db.commands[0]["status"] == "Failed"


def test_refused_command_is_failed_and_logged(env):
	env.device.push_employees = 1
	env.handler.commands.employee_changed(Emp(name="EMP-9", employee_name="X", attendance_device_id="46", status="Active"))
	env.call("GET", "/iclock/getrequest?SN=SN-1")
	env.call("POST", "/iclock/devicecmd?SN=SN-1", "ID=1&Return=-1002&CMD=DATA\n")
	assert env.db.commands[0]["status"] == "Failed" and "refused" in env.db.logs[-1]["summary"]


def test_rename_and_leaving(env):
	env.device.push_employees = 1
	cmd = env.handler.commands
	old = Row(employee_name="Haq", attendance_device_id="46", status="Active")
	cmd.employee_changed(Emp(before=old, name="EMP-9", employee_name="Haq", attendance_device_id="46", status="Active"))
	assert env.db.commands == []  # nothing changed
	cmd.employee_changed(Emp(before=old, name="EMP-9", employee_name="Haq Nawaz", attendance_device_id="46", status="Active"))
	assert "Name=Haq Nawaz" in env.db.commands[-1]["command"]
	n = len(env.db.commands)
	cmd.employee_changed(Emp(before=old, name="EMP-9", employee_name="Haq", attendance_device_id="46", status="Left"))
	assert len(env.db.commands) == n  # removing is off by default (shared machines keep fingerprints)
	env.device.push_remove_users = 1
	cmd.employee_changed(Emp(before=old, name="EMP-9", employee_name="Haq", attendance_device_id="46", status="Left"))
	assert env.db.commands[-1]["command"] == "DATA DELETE USERINFO PIN=46"


def test_push_all_employees(env):
	env.device.push_employees = 1
	out = env.handler.commands.push_all_employees()
	assert out["queued"] == 2 and {c["pin"] for c in env.db.commands} == {"7", "8"}


# ---- v0.10: retry days option + Test Connection ----

def test_retry_days_zero_means_no_daily_retry_but_saving_settings_still_sends(env, remote):
	env.settings.forward_retry_days = 0
	remote.cls.down = True
	_upload(env, "1001\t2026-10-05 08:01:00\t0\t1\n")
	remote.forward.process_queue()
	remote.cls.down = False
	remote.forward.retry_waiting()
	assert env.db.queue[0]["status"] == "Failed"
	remote.forward.process_queue(include_failed=True)  # what saving the settings does
	assert env.db.queue[0]["status"] == "Sent"


def test_test_connection_reports_what_the_other_site_says(env, remote):
	remote.cls.check = lambda self: [(True, "Connected"), (False, "no Write on Level 1")]
	out = remote.forward.test_connection("SN-1")
	assert out["ok"] is False and out["lines"][1] == [False, "no Write on Level 1"]
	env.device.forward_to_site = ""
	assert remote.forward.test_connection("SN-1")["ok"] is False


# ---- v0.12: the other site's "Machine Command" rows ----

def _mc_env(env, remote):
	env.device.accept_remote_employees = 1
	env.device.remote_poll_minutes = 10
	remote.cls.staff = [{"name": "HR-EMP-00045", "employee_name": "Syed Ahsan Shah", "attendance_device_id": "45"}]
	remote.cls.mc = [
		{"name": "MC-00001", "employee": "HR-EMP-00045", "employee_name": "Syed Ahsan Shah", "device_pin": "45", "action": "Add", "device_sn": "", "status": "Pending"},
		{"name": "MC-00002", "employee": "HR-EMP-00014", "employee_name": "Saeed", "device_pin": "114", "action": "Remove", "device_sn": "", "status": "Pending"},
		{"name": "MC-00003", "employee": "HR-EMP-00099", "employee_name": "X", "device_pin": "8", "action": "Add", "device_sn": "", "status": "Pending"},
	]
	return env.handler.commands


def test_machine_commands_are_taken_once_sent_and_answered(env, remote):
	cmd = _mc_env(env, remote)
	cmd.pull_remote_commands()
	mc = {m["name"]: m for m in remote.cls.mc}
	assert mc["MC-00001"]["status"] == "Sent" and mc["MC-00001"]["device_sn"] == "SN-1"
	assert mc["MC-00003"]["status"] == "Failed" and "belongs to employee EMP-0002" in mc["MC-00003"]["result"]
	assert [c["command"].split("\t")[0] for c in env.db.commands] == [
		"DATA UPDATE USERINFO PIN=45", "DATA DELETE USERINFO PIN=114", "DATA DELETE FINGERTMP PIN=114", "DATA DELETE BIODATA PIN=114"]
	cmd.pull_remote_commands()  # nothing Pending any more there, nothing doubled here
	assert len(env.db.commands) == 4
	text = env.call("GET", "/iclock/getrequest?SN=SN-1")[1]
	assert text.count("C:") == 4
	env.call("POST", "/iclock/devicecmd?SN=SN-1", "ID=1&Return=0&CMD=DATA\nID=2&Return=0&CMD=DATA\nID=3&Return=-1&CMD=DATA\nID=4&Return=-1&CMD=DATA\n")
	assert not any("refused" in l["summary"] for l in env.db.logs)  # optional biometric deletes may fail quietly
	cmd.report_remote()
	assert mc["MC-00001"]["status"] == "Done" and mc["MC-00001"]["result"] == "OK" and mc["MC-00002"]["status"] == "Done"


def test_answer_that_could_not_reach_the_other_site_is_sent_on_the_next_pull(env, remote):
	cmd = _mc_env(env, remote)
	cmd.pull_remote_commands()
	env.call("GET", "/iclock/getrequest?SN=SN-1")
	env.call("POST", "/iclock/devicecmd?SN=SN-1", "ID=1&Return=0&CMD=DATA\n")
	remote.cls.put_down = True
	cmd.report_remote()
	assert remote.cls.mc[0]["status"] == "Sent"
	remote.cls.put_down = False
	cmd.pull_remote_commands()
	assert remote.cls.mc[0]["status"] == "Done"


def test_pull_is_throttled_by_the_machine_polls(env, remote):
	_mc_env(env, remote)
	env.call("GET", "/iclock/getrequest?SN=SN-1")
	env.call("GET", "/iclock/getrequest?SN=SN-1")
	assert env.fake.enqueued.count("adms_bridge.adms.commands.pull_remote_commands") == 1
	env.clock.now += timedelta(minutes=11)
	env.call("GET", "/iclock/getrequest?SN=SN-1")
	assert env.fake.enqueued.count("adms_bridge.adms.commands.pull_remote_commands") == 2


# ---- v0.13: the machine follows the other site's employee list (state based, no doubles) ----

def _sync_env(env, remote, staff, remove=1, limit=None):
	env.device.accept_remote_employees = 1
	env.device.remote_remove_users = remove
	env.device.remote_max_removals = limit
	remote.cls.staff = [{"name": n, "employee_name": nm, "attendance_device_id": pin} for n, nm, pin in staff]
	return env.handler.commands


def _answer_all(env, ret=0):
	text = env.call("GET", "/iclock/getrequest?SN=SN-1")[1]
	ids = [l.split(":")[1] for l in text.splitlines() if l.startswith("C:")]
	env.call("POST", "/iclock/devicecmd?SN=SN-1", "".join(f"ID={i}&Return={ret}&CMD=DATA\n" for i in ids))


def _cmds(env):
	return [c["command"].split("\t")[0].replace("DATA ", "") for c in env.db.commands]


def test_sync_adds_once_however_often_it_runs(env, remote):
	cmd = _sync_env(env, remote, [("E1", "Saeed", "104"), ("E2", "Tariq", "0106")])
	for _ in range(5):
		cmd.pull_remote_commands()
	assert _cmds(env) == ["UPDATE USERINFO PIN=104", "UPDATE USERINFO PIN=106"]
	_answer_all(env)
	cmd.pull_remote_commands()
	assert len(env.db.commands) == 2


def test_sync_renames_and_removes_who_left(env, remote):
	cmd = _sync_env(env, remote, [("E1", "Saeed", "104"), ("E2", "Tariq", "106")])
	cmd.pull_remote_commands(); _answer_all(env)
	remote.cls.staff = [{"name": "E1", "employee_name": "Saeed Ahmad", "attendance_device_id": "104"}]  # E2 deleted / Left
	cmd.pull_remote_commands()
	assert _cmds(env)[2:] == ["UPDATE USERINFO PIN=104", "DELETE USERINFO PIN=106"] and "Name=Saeed Ahmad" in env.db.commands[2]["command"]
	_answer_all(env); cmd.pull_remote_commands()
	assert len(env.db.commands) == 4


def test_sync_never_touches_our_ids_and_warns_once(env, remote):
	cmd = _sync_env(env, remote, [("E1", "X", "8")])
	logs = len(env.db.logs)
	cmd.pull_remote_commands(); cmd.pull_remote_commands()
	assert env.db.commands == [] and len(env.db.logs) == logs + 1 and "already used" in env.db.logs[-1]["summary"]


def test_empty_list_from_the_other_site_removes_nobody(env, remote):
	cmd = _sync_env(env, remote, [("E1", "Saeed", "104")])
	cmd.pull_remote_commands(); _answer_all(env)
	remote.cls.staff = []
	cmd.pull_remote_commands()
	assert len(env.db.commands) == 1 and "nobody was removed" in env.db.logs[-1]["summary"]


def test_bulk_id_change_adds_new_ids_but_holds_the_mass_removal(env, remote):
	old = [(f"E{i}", f"W{i}", str(1000 + i)) for i in range(1, 9)]
	cmd = _sync_env(env, remote, old)
	cmd.pull_remote_commands(); _answer_all(env)
	remote.cls.staff = [{"name": n, "employee_name": nm, "attendance_device_id": str(int(p) - 900)} for n, nm, p in old]
	cmd.pull_remote_commands()
	assert sum("UPDATE" in c for c in _cmds(env)) == 16 and not any("DELETE" in c for c in _cmds(env))
	assert "none were removed" in env.db.logs[-1]["summary"]
	env.device.remote_max_removals = 10  # the owner confirms by raising the limit
	cmd.pull_remote_commands()
	assert sum("DELETE" in c for c in _cmds(env)) == 8


def test_removal_needs_its_tick(env, remote):
	cmd = _sync_env(env, remote, [("E1", "Saeed", "104"), ("E2", "Tariq", "106")], remove=0)
	cmd.pull_remote_commands(); _answer_all(env)
	remote.cls.staff = remote.cls.staff[:1]
	cmd.pull_remote_commands()
	assert len(env.db.commands) == 2


def test_user_removed_by_machine_command_is_not_added_back(env, remote):
	cmd = _sync_env(env, remote, [("E1", "Saeed", "104")])
	cmd.pull_remote_commands(); _answer_all(env)
	remote.cls.mc = [{"name": "MC-1", "employee": "E1", "employee_name": "Saeed", "device_pin": "104", "action": "Remove", "device_sn": "", "status": "Pending"}]
	cmd.pull_remote_commands(); _answer_all(env)
	n = len(env.db.commands)
	cmd.pull_remote_commands()
	assert len(env.db.commands) == n  # still Active there, but taken off on purpose
	remote.cls.mc.append({"name": "MC-2", "employee": "E1", "employee_name": "Saeed", "device_pin": "104", "action": "Add", "device_sn": "", "status": "Pending"})
	cmd.pull_remote_commands()
	assert env.db.commands[-1]["command"].startswith("DATA UPDATE USERINFO PIN=104")


def test_machine_that_keeps_refusing_is_not_asked_forever(env, remote):
	cmd = _sync_env(env, remote, [("E1", "Saeed", "104")])
	for _ in range(6):
		cmd.pull_remote_commands(); _answer_all(env, ret=-1)
	assert len(env.db.commands) == 3


def test_employee_webhook_is_only_a_trigger(env, remote):
	cmd = _sync_env(env, remote, [])
	out = cmd.remote_employee(site="https://other.example.com", employee="E9", attendance_device_id="8", status="Left", event="on_trash")
	assert out == {"queued": True} and env.db.commands == []
