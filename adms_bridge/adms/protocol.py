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
from datetime import datetime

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


def handshake_response(sn: str) -> str:
	"""Answer to GET /iclock/cdata: tells the device how to behave."""
	return (
		"\n".join(
			[
				f"GET OPTION FROM: {sn}",
				"ATTLOGStamp=None",
				"OPERLOGStamp=9999",
				"ATTPHOTOStamp=None",
				"ErrorDelay=30",
				"Delay=10",
				"TransTimes=00:00;14:05",
				"TransInterval=1",
				"TransFlag=TransData AttLog",
				"Realtime=1",
				"Encrypt=None",
			]
		)
		+ "\n"
	)
