import importlib.util
import pathlib

P = pathlib.Path(__file__).resolve().parents[1] / "adms_bridge" / "rate_history.py"
spec = importlib.util.spec_from_file_location("rate_history", P)
rh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rh)
V = rh.vocabulary(["Walnut Burl 0.6mm", "Red Oak Straight 0.6mm", "Tiger Ebony (AF) 0.6mm"])
WANT = {"walnut burl", "maple", "shesham"}


def row(cust, text, rate, qty=5.5, uom="SQFT", date="2026-01-01"):
	return {"customer": cust, "customer_name": cust, "date": date, "invoice": "X", "project": None, "item": "Face Making", "text": text,
		"qty": qty, "uom": uom, "rate": rate, "net_rate": rate}


def test_spellings_are_the_same_wood():
	for t in ("Walnut Burl + Maple + Sheehsam", "Shesham + Walnut Burl + Maple", "Veneer Walnut Burl+ Mapple + Sheesham",
			"Drawers - European Walnut Burl, maple aur shesham"):
		assert rh.woods(t, V) == WANT, t


def test_different_woods_stay_apart():
	assert rh.woods("Walnut Flower", V) == rh.woods("Walnut", V) != rh.woods("Walnut Burl", V)
	assert rh.woods("Red Oak", V) != rh.woods("White Oak", V)
	assert rh.woods("Mahogany Crotch", V) == rh.woods("Mohagony Crotch 0.6mm", V)
	assert rh.woods("Office Marquetry Wall Sides Top 20 x 20", V) == frozenset()


def test_wrong_units_on_old_bills():
	assert rh.unit_of("No's", 10.083, ["22 x 22 x 3 = 10.083"]) == "sqft"
	assert rh.unit_of("SQFT", 2, ["42 x 42"]) == "piece"
	assert rh.unit_of("SQFT", 32, ["8 x 4 = 32"]) == "sqft"
	assert rh.unit_of("No's", 6, ["18.5 inches"]) == "piece"


def test_customer_first_and_others_once():
	rows = [row("A", "Walnut Burl + Maple + Sapelli", 1550), row("Fazi", "Sapelli + Maple + Walnut Burl + Shesham", 1750),
		row("B", "Shesham + Maple + Walnut Burl", 1400), row("B", "Shesham + Maple + Walnut Burl", 900),
		row("Fazi", "Shesham + Walnut Burl + Maple", 1150), row("C", "Teak", 500)]
	r = rh.build(rows, "Fazi", "Walnut Burl + Maple + Shesham", V)
	assert [(x["rate"], x["exact"]) for x in r["own"]] == [(1750, False), (1150, True)] and r["own_match"]
	assert [(x["customer_name"], x["rate"]) for x in r["same"]] == [("B", 1400)]
	assert [x["customer_name"] for x in r["similar"]] == ["A"]
	r = rh.build(rows, "C", "Walnut Burl", V)
	assert r["own"][0]["rate"] == 500 and not r["own_match"]


def test_kind_of_work_and_design_level():
	assert rh.work_type("Face Making + Laser + Presing") == "face+laser+pressing"
	assert rh.work_type("Face Making") == "face" and rh.work_type("Pressing Service") == "pressing" and rh.work_type("Top Pressing") == ""
	w = "Walnut Burl + Maple"
	rows = [dict(row("A", w, 700), item="Round Top"), dict(row("B", w, 600), item="Face Making"),
		dict(row("C", w, 900), item="Face Making + Pressing", level="Asaan"), dict(row("D", w, 1300), item="Face Making + Pressing", level="Mushkil"),
		dict(row("Fazi", w, 1000), item="Face Making + Laser + Pressing")]
	r = rh.build(rows, "Fazi", w, V, work="Face Making + Pressing", level="Mushkil")
	assert [x["customer_name"] for x in r["same"]] == ["D", "C", "A"] and r["same"][2]["no_type"]  # face only: left out
	assert r["own"] == []
	assert len(rh.build(rows, "Fazi", w, V)["same"]) == 4


def test_piece_bills_are_shown_per_sqft():
	area = lambda q, *t, uom="No's", cf=1: round(rh.area_of(q, uom, cf, list(t)), 2)
	assert area(3, "Sapelli + Maple", "29 x 21 x 3") == 12.69  # all the pieces
	assert area(2, "23 x 7.5 x 4 (Side Drawers)", "23 x 7.5 x 2 (Center Drawers)") == 7.19  # 2 sets, all drawers listed
	assert area(7, "Walnut + Maple", "29.75 x 15.75") == 22.78  # one piece, times 7
	assert area(2, "42 x 42", uom="SQFT") == 24.5
	assert area(6, "Top Round (Border 2.5 inches Zebrano)", "18.5 inches") == 14.26
	assert area(2, "6 x 11 x 2", cf=0.638889) == 1.28  # kept by the scan form
	assert area(80, "80 Rips") == 0
	b = lambda *a, **k: rh.build([row("Q", *a, **k)], "Q", "Sapelli + Maple", V)["own"][0]
	x = b("Sapelli + Maple<br>29 x 21 x 3", 4500, qty=3, uom="No's")
	assert (x["unit"], x["rate"], x["piece_rate"], x["sqft"]) == ("sqft", 1064, 4500, 12.69) and x["net_rate"] == 0
	assert b("Sapelli + Maple", 4500, qty=3, uom="No's")["unit"] == "piece"  # no size: stays as billed
	assert b("Sapelli + Maple<br>23.5 x 23.5", 42000, qty=1, uom="No's")["unit"] == "piece"
	assert rh.unit_of("RFT", 123.125, ["24.625 x 60"]) == "rft"
