"""Run with:  python -m pytest tests   (no Frappe needed)."""
from datetime import datetime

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


def test_handshake_mentions_serial_and_uses_newlines():
	text = protocol.handshake_response("ABC123")
	assert text.startswith("GET OPTION FROM: ABC123\n")
	assert "Realtime=1" in text and "\r" not in text and text.endswith("\n")
