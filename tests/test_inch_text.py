"""A size that was saved must come back the same when a form is opened again and saved."""
import ast, pathlib, re

SRC = (pathlib.Path(__file__).parent.parent / "adms_bridge" / "veneer_scan.py").read_text()


def _load():
	ns = {"re": re, "flt": lambda v, p=None: round(float(v or 0), p) if p is not None else float(v or 0)}
	for n in ast.parse(SRC).body:
		if isinstance(n, ast.FunctionDef) and n.name in ("_parse_inch", "_inch_text"):
			exec(ast.get_source_segment(SRC, n), ns)
	return ns


def test_round_trip():
	f = _load()
	for v in [48, 100, 14.5, 13.125, 8.375, 20.7, 33.6, 13.2, 159.75, 0.875, 7.0625, 0.5]:
		assert abs(f["_parse_inch"](f["_inch_text"](v)) - v) < 0.0001, v
		assert abs(f["_parse_inch"](f["_inch_text"](str(v))) - v) < 0.0001, v
	assert f["_inch_text"]("14.5") == "14.5" and f["_inch_text"](45.0) == "45" and f["_inch_text"](100) == "100"


def test_typed_and_worked_out():
	p = _load()["_parse_inch"]
	assert p("1.5") == p("1-4") == p(1.5) == 1.5  # a point is never sutar
	assert p("40-3") == 40.375 and p("40.3") == 40.3 and p("8.375") == 8.375 and p("") == p(None) == 0
