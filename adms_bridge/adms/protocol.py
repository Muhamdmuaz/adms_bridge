"""ZKTeco ADMS ("iclock" push) protocol helpers.

Pure Python, no Frappe imports, so it can be unit-tested anywhere.

What a device does once "Cloud Server Settings" points at a server:
  GET  /iclock/cdata?SN=<serial>&options=all   handshake, expects option text
  POST /iclock/cdata?SN=<serial>&table=ATTLOG  attendance lines, expects "OK"
  GET  /iclock/getrequest?SN=<serial>          "any commands for me?", expects "OK"
  POST /iclock/devicecmd?SN=<serial>           command results, expects "OK"
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta

OK = "OK\n"

# Device punch state: 0 check-in, 1 check-out, 4 overtime-in, 5 overtime-out, 255 = not recorded
STATUS_TO_LOG_TYPE = {0: "IN", 4: "IN", 1: "OUT", 5: "OUT"}

_TIME_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S")
_LOOSE_LINE = re.compile(
	r"^(\S+)\s+(\d{4}[-/]\d{2}[-/]\d{2}\s+\d{2}:\d{2}:\d{2})(?:\s+(\d+))?(?:\s+(\d+))?"
)


@dataclass(frozen=True)
class Punch:
	pin: str  # the user ID shown on the machine
	time: datetime  # device clock, naive
	status: int | None = None
	verify: int | None = None  # 1 finger, 15 face, 3 password, 4 card ...


@dataclass(frozen=True)
class RoundRule:
	"""Punches of employees on `shift_type`, from `before` minutes ahead of `round_to` up to `after` minutes
	behind it, become exactly `round_to`."""

	round_to: time
	before: int = 0
	after: int = 0
	shift_type: str = ""


def as_time(value) -> time:
	"""Frappe hands back Time fields as time, timedelta or text depending on where they come from."""
	if isinstance(value, datetime):
		return value.time()
	if isinstance(value, time):
		return value
	if isinstance(value, timedelta):
		return (datetime.min + value).time()
	text = str(value).strip()
	for fmt in ("%H:%M:%S.%f", "%H:%M:%S", "%H:%M"):
		try:
			return datetime.strptime(text, fmt).time()
		except ValueError:
			continue
	raise ValueError(f"not a time of day: {value!r}")


_UNKNOWN = object()


def snap_punch(when: datetime, rules, shift_of=None) -> datetime:
	"""Return the rounded punch time. Only punches that fall inside a rule's window AND belong to the rule's
	shift change; the first matching rule wins.

	`shift_of(when)` returns the name of the shift the punch belongs to for this employee. It is only called
	when a punch is inside some rule's window, and at most once, because looking a shift up costs queries.
	"""
	shift = _UNKNOWN
	for rule in rules:
		for day in (0, -1, 1):  # also catches windows that cross midnight
			target = datetime.combine(when.date() + timedelta(days=day), rule.round_to)
			if not (target - timedelta(minutes=rule.before) <= when <= target + timedelta(minutes=rule.after)):
				continue
			if shift is _UNKNOWN:
				shift = shift_of(when) if shift_of else None
			if rule.shift_type and shift == rule.shift_type:
				return target
			break  # window hit, wrong shift: try the next rule
	return when


def _to_int(value) -> int | None:
	try:
		return int(value)
	except (TypeError, ValueError):
		return None


def _parse_time(text: str) -> datetime | None:
	for fmt in _TIME_FORMATS:
		try:
			return datetime.strptime(text.strip(), fmt)
		except ValueError:
			continue
	return None


def parse_attlog(body: str) -> tuple[list[Punch], list[str]]:
	"""Parse the body of POST ...table=ATTLOG.

	Normal lines are tab separated: PIN, Time, Status, Verify, Workcode, ...
	Returns (punches, lines_that_could_not_be_read).
	"""
	punches: list[Punch] = []
	bad: list[str] = []
	for raw in body.replace("\r", "").split("\n"):
		line = raw.strip()
		if not line:
			continue
		parts = line.split("\t")
		when = _parse_time(parts[1]) if len(parts) >= 2 else None
		if when:
			pin = parts[0].strip()
			status = _to_int(parts[2]) if len(parts) > 2 else None
			verify = _to_int(parts[3]) if len(parts) > 3 else None
		elif match := _LOOSE_LINE.match(line):  # firmware that separates with spaces
			pin, when = match.group(1), _parse_time(match.group(2))
			status, verify = _to_int(match.group(3)), _to_int(match.group(4))
		else:
			bad.append(line)
			continue
		if not pin or when is None:
			bad.append(line)
			continue
		punches.append(Punch(pin=pin, time=when, status=status, verify=verify))
	return punches, bad


def normalize_pin(pin) -> str:
	"""'007' and '7' are the same person; non-numeric IDs are kept as they are."""
	pin = str(pin).strip()
	return (pin.lstrip("0") or "0") if pin.isdigit() else pin


TRANS_FLAGS = {
	# Attendance only. Text form is what most ADMS servers send; digit form is the 12-position mask
	# some newer firmware documents (position 1 = attendance records).
	"Text": "TransData AttLog",
	"Digits": "100000000000",
}

PUSH_OPTIONS = (
	"RegDeviceType,FingerFunOn,FaceFunOn,FPVersion,FaceVersion,NetworkType,"
	"HardwareId3,HardwareId5,HardwareId56,LicenseStatus3,LicenseStatus5,LicenseStatus56"
)


def handshake_response(
	sn: str,
	*,
	stamp: str = "0",
	trans_flag_style: str = "Text",
	push_options: bool = False,
) -> str:
	"""Answer to GET /iclock/cdata?options=all: tells the device how to behave.

	`stamp` is the last attendance Stamp this server acknowledged for the device, so a reconnecting
	device resumes after it instead of re-sending its whole history.
	"""
	lines = [
		f"GET OPTION FROM: {sn}",
		f"Stamp={stamp}",
		"OpStamp=0",
		f"ATTLOGStamp={stamp}",
		"OPERLOGStamp=0",
		"ATTPHOTOStamp=0",
		"ErrorDelay=60",
		"Delay=30",
		"TransTimes=00:00;14:05",
		"TransInterval=1",
		f"TransFlag={TRANS_FLAGS.get(trans_flag_style, TRANS_FLAGS['Text'])}",
		"Realtime=1",
		"Encrypt=0",
		"ServerVer=2.4.1",
		"PushProtVer=2.4.1",
	]
	if push_options:  # device sent PushOptionsFlag=1
		lines.append(f"PushOptions={PUSH_OPTIONS}")
	return "\n".join(lines) + "\n"
