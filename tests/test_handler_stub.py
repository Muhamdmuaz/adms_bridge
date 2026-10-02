"""Exercises the request flow against a tiny fake `frappe`. Skipped when real Frappe is installed.

This checks OUR logic (routing, device allow-list, parsing, responses, commit-before-short-circuit).
It does not replace a first run on a real bench - see README.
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
		self.checkins, self.logs, self.commits, self.rollbacks = [], [], 0, 0

	def commit(self): self.commits += 1
	def rollback(self, **kw): self.rollbacks += 1
	def savepoint(self, name): pass
	def delete(self, *a, **k): pass
	def get_single_value(self, *a): return 7

	def exists(self, doctype, filters):
		if doctype == "ADMS Bridge Log":
			return any(l["device_sn"] == filters["device_sn"] for l in self.logs)
		lo, hi = filters["time"][1]
		return any(c["employee"] == filters["employee"] and lo <= c["time"] <= hi for c in self.checkins)


@pytest.fixture
def env(monkeypatch):
	db = FakeDB()
	settings = Row(
		enabled=1, log_type_mode="Leave blank (Shift Type decides)", ignore_repeat_seconds=120,
		time_offset_minutes=0, debug_log_raw=0,
		devices=[Row(serial_number="SN-1", device_name="front-door", enabled=1)],
	)
	settings.get = lambda k, d=None: getattr(settings, k, d)

	class Doc(types.SimpleNamespace):
		def insert(self, **kw):
			target = db.logs if self.doctype == "ADMS Bridge Log" else db.checkins
			target.append(dict(vars(self)))
			return self

	fake = types.ModuleType("frappe")
	fake.local = types.SimpleNamespace(request=None)
	fake.db = db
	fake.session = types.SimpleNamespace(user="Guest")
	fake.set_user = lambda u: setattr(fake.session, "user", u)
	fake.get_cached_doc = lambda name: settings
	fake.get_doc = lambda d: Doc(**d)
	fake.get_all = lambda *a, **k: [Row(name="EMP-0001", attendance_device_id="007"), Row(name="EMP-0002", attendance_device_id="8")]
	fake.ValidationError = type("ValidationError", (Exception,), {})
	utils = types.ModuleType("frappe.utils")
	utils.add_days = lambda d, n: d + timedelta(days=n)
	utils.add_to_date = lambda d, **k: d + timedelta(**{("minutes" if x == "minutes" else x): v for x, v in k.items() if x in ("seconds", "minutes", "hours")})
	utils.cint = lambda v: int(v or 0)
	utils.now_datetime = datetime.now
	utils.strip_html_tags = lambda s: s
	fake.utils = utils
	monkeypatch.setitem(sys.modules, "frappe", fake)
	monkeypatch.setitem(sys.modules, "frappe.utils", utils)
	for name in [m for m in sys.modules if m.startswith("adms_bridge.adms.") and m != "adms_bridge.adms.protocol"]:
		monkeypatch.delitem(sys.modules, name)
	handler = importlib.import_module("adms_bridge.adms.handler")

	def call(method, path_qs, body=""):
		builder = EnvironBuilder(path=path_qs.split("?")[0], query_string=path_qs.split("?")[1] if "?" in path_qs else "", method=method, data=body.encode(), content_type="text/plain")
		request = Request(builder.get_environ())
		fake.local.request = request
		with pytest.raises(HTTPException) as caught:
			handler.before_request()
		resp = caught.value.response
		return resp.status_code, resp.get_data(as_text=True)

	return types.SimpleNamespace(call=call, db=db, settings=settings, fake=fake)


def test_other_urls_are_left_alone(env):
	handler = importlib.import_module("adms_bridge.adms.handler")
	env.fake.local.request = Request(EnvironBuilder(path="/app/home").get_environ())
	assert handler.before_request() is None


def test_handshake(env):
	status, text = env.call("GET", "/iclock/cdata?SN=SN-1&options=all")
	assert status == 200 and text.startswith("GET OPTION FROM: SN-1")
	assert env.db.commits == 1


def test_attendance_creates_checkins_once(env):
	body = "7\t2026-10-02 08:55:01\t255\t15\n8\t2026-10-02 08:56:00\t255\t1\n99\t2026-10-02 08:57:00\t255\t1\n"
	status, text = env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG", body)
	assert (status, text) == (200, "OK\n")
	assert sorted(c["employee"] for c in env.db.checkins) == ["EMP-0001", "EMP-0002"]  # '007' matched '7'
	assert env.db.checkins[0]["device_id"] == "front-door"
	assert "1 unknown IDs" in env.db.logs[-1]["summary"]
	env.call("POST", "/iclock/cdata?SN=SN-1&table=ATTLOG", body)  # device re-sends: no duplicates
	assert len(env.db.checkins) == 2


def test_unknown_device_refused_and_logged_once(env):
	assert env.call("GET", "/iclock/cdata?SN=EVIL&options=all") == (403, "UNKNOWN DEVICE\n")
	env.call("GET", "/iclock/cdata?SN=EVIL&options=all")
	assert len([l for l in env.db.logs if l["device_sn"] == "EVIL"]) == 1


def test_getrequest_and_disabled(env):
	assert env.call("GET", "/iclock/getrequest?SN=SN-1") == (200, "OK\n")
	env.settings.enabled = 0
	assert env.call("GET", "/iclock/getrequest?SN=SN-1")[0] == 503
