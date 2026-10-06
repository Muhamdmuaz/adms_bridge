"""Run with:  python -m pytest tests   (no Frappe needed)."""
from datetime import datetime, time, timedelta

from adms_bridge.adms import protocol


def test_parses_tab_separated_attlog():
	body = "1\t2026-10-02 08:55:01\t0\t15\t0\t0\t0\t0\t0\t0\t\n12\t2026-10-02 17:02:30\t1\t1\t0\n"
	punches, bad = protocol.parse_attlog(body)
	assert bad == []
	assert [(p.pin, p.status, p.verify) for p in punches] == [("1", 0, 15), ("12", 1, 1)]
	assert punches[0].time == datetime(2026, 10, 2, 8, 55, 1)


def test_status_255_means_no_direction():
	punches, _ = protocol.parse_attlog("5\t2026-10-02 09:00:00\t255\t15\n")
	assert punches[0].status == 255
	assert protocol.STATUS_TO_LOG_TYPE.get(punches[0].status) is None


def test_space_separated_fallback_and_windows_line_endings():
	punches, bad = protocol.parse_attlog("7 2026-10-02 09:00:00 0 1\r\n8 2026/10/02 09:01:00\r\n")
	assert bad == []
	assert [(p.pin, p.time.minute) for p in punches] == [("7", 0), ("8", 1)]


def test_garbage_lines_are_reported_not_fatal():
	punches, bad = protocol.parse_attlog("hello\n\n3\tnot-a-time\t0\n4\t2026-10-02 09:00:00\t0\n")
	assert [p.pin for p in punches] == ["4"]
	assert len(bad) == 2


def test_empty_body():
	assert protocol.parse_attlog("") == ([], [])


def test_pin_normalisation():
	assert protocol.normalize_pin("007") == "7"
	assert protocol.normalize_pin(" 12 ") == "12"
	assert protocol.normalize_pin("000") == "0"
	assert protocol.normalize_pin("EMP-01") == "EMP-01"


def test_handshake_follows_the_official_option_set():
	text = protocol.handshake_response("ABC123")
	lines = text.splitlines()
	assert lines[0] == "GET OPTION FROM: ABC123"
	for wanted in ("Stamp=0", "ATTLOGStamp=0", "Realtime=1", "Encrypt=0", "ServerVer=2.4.1", "TransFlag=TransData AttLog"):
		assert wanted in lines
	assert "\r" not in text and text.endswith("\n")
	assert not any(line.startswith("PushOptions=") for line in lines)


def test_handshake_resumes_from_the_last_stamp():
	lines = protocol.handshake_response("S", stamp="7788").splitlines()
	assert "Stamp=7788" in lines and "ATTLOGStamp=7788" in lines


def test_handshake_digit_style_and_push_options():
	lines = protocol.handshake_response("S", trans_flag_style="Digits", push_options=True).splitlines()
	assert "TransFlag=100000000000" in lines
	assert any(line.startswith("PushOptions=RegDeviceType,") for line in lines)
	assert "TransFlag=TransData AttLog" in protocol.handshake_response("S", trans_flag_style="nonsense")


def _t(h, m, d=2):
	return datetime(2026, 10, d, h, m)


def test_early_punch_is_pulled_up_to_the_start_time_but_other_punches_are_untouched():
	rules = [protocol.RoundRule(time(8, 0), before=15, after=0)]
	assert protocol.snap_punch(_t(7, 50), rules) == _t(8, 0)
	assert protocol.snap_punch(_t(7, 45), rules) == _t(8, 0)  # edge of the window counts
	assert protocol.snap_punch(_t(7, 44), rules) == _t(7, 44)  # too early: left alone
	assert protocol.snap_punch(_t(8, 1), rules) == _t(8, 1)  # late arrival keeps its real time
	assert protocol.snap_punch(_t(13, 30), rules) == _t(13, 30)  # unrelated time: never touched


def test_grace_after_the_time_and_late_out_rule():
	rules = [protocol.RoundRule(time(8, 0), before=0, after=5), protocol.RoundRule(time(17, 0), before=0, after=30)]
	assert protocol.snap_punch(_t(8, 4), rules) == _t(8, 0)
	assert protocol.snap_punch(_t(8, 6), rules) == _t(8, 6)
	assert protocol.snap_punch(_t(17, 20), rules) == _t(17, 0)
	assert protocol.snap_punch(_t(17, 31), rules) == _t(17, 31)
	assert protocol.snap_punch(_t(16, 55), rules) == _t(16, 55)  # leaving early is not rounded by this rule


def test_window_crossing_midnight_and_first_rule_wins():
	rules = [protocol.RoundRule(time(0, 0), before=10, after=10)]
	assert protocol.snap_punch(_t(23, 55), rules) == datetime(2026, 10, 3, 0, 0)
	assert protocol.snap_punch(_t(0, 7), rules) == _t(0, 0)
	overlapping = [protocol.RoundRule(time(8, 0), 20, 0), protocol.RoundRule(time(8, 10), 20, 0)]
	assert protocol.snap_punch(_t(7, 55), overlapping) == _t(8, 0)


def test_no_rules_means_no_change():
	assert protocol.snap_punch(_t(7, 50), []) == _t(7, 50)


def test_time_values_from_frappe_in_every_shape():
	assert protocol.as_time("08:00:00") == time(8, 0)
	assert protocol.as_time("8:30") == time(8, 30)
	assert protocol.as_time(timedelta(hours=17, minutes=5)) == time(17, 5)
	assert protocol.as_time(time(6, 0)) == time(6, 0)
	assert protocol.as_time(datetime(2026, 1, 1, 9, 15)) == time(9, 15)
