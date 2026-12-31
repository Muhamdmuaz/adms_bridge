"""Purane rate: what past bills charged for the same veneer - for this customer and for others.

Plain functions (no frappe) so they can be tested alone; veneer_scan.rate_history reads the bills and calls build().
Woods are read out of the free text of bill lines, where one wood is spelled many ways (Sheesham, Sheehsam, Mapple).
"""
import difflib
import html
import re

# one spelling per wood word; the words of the ERP's own veneer items are added to these at run time
SPECIES = ("walnut", "maple", "shesham", "sapelli", "mohagony", "padouk", "beech", "oak", "ash", "teak", "ebony", "mappa",
	"zebrano", "anigre", "wenge", "cherry", "rosewood", "bamboo", "larch", "imbuya", "bocote", "ziricote", "eucalyptus")
ALIAS = {"mahogany": "mohagony", "mahagony": "mohagony", "mohogany": "mohagony", "sheesham": "shesham", "spali": "sapelli",
	"sapali": "sapelli", "sapele": "sapelli", "padok": "padouk", "padauk": "padouk", "beach": "beech", "anigray": "anigre",
	"anegre": "anigre", "mapa": "mappa", "bural": "burl", "burrl": "burl"}
FIGURE = ("burl", "crotch")
SHADE = ("red", "white", "smoked", "silver", "olive", "tiger", "yellow", "gray")
NOT_WOOD = set(FIGURE) | set(SHADE) | {"dye", "dyed", "black", "veneer", "straight", "flower", "rough", "short", "length", "quater",
	"beam", "super", "golden", "figured", "european", "african", "amara", "amber", "burma", "santos", "wood", "pommele", "test",
	"plain", "waste", "batch", "pine", "gum"}
_ROUND = re.compile(r"\s*(\d+(?:\.\d+)?)\s*(?:inch|\")", re.I)
_SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*[x*]\s*(\d+(?:\.\d+)?)(?:\s*[x*]\s*(\d+(?:\.\d+)?))?", re.I)


def text_lines(desc):
	t = html.unescape(re.sub(r"<[^>]+>", "\n", desc or "")).replace("\xa0", " ")
	return [re.sub(r"\s+", " ", x).strip() for x in t.splitlines() if x.strip()]


def vocabulary(names=()):
	words = set(SPECIES)
	for n in names:
		for w in re.findall(r"[a-z]{4,}", (n or "").lower()):
			if ALIAS.get(w, w) not in NOT_WOOD:
				words.add(ALIAS.get(w, w))
	return words


def _word(w, vocab):
	w = ALIAS.get(w, w)
	if w in vocab or w in FIGURE or w in SHADE:
		return w
	if len(w) < 5:
		return None
	near = [x for x in difflib.get_close_matches(w, vocab, 3, 0.8) if x[0] == w[0]]
	return near[0] if near else None


def woods(text, vocab):
	"""'Walnut Burl + Mapple + Sheehsam' -> {'walnut burl', 'maple', 'shesham'}. Cut (straight / flower) does not matter;
	burl and crotch do, and so does red / white oak."""
	out, shade, prev = [], "", ""
	for raw in re.findall(r"[a-z]+|[^a-z\s]", (text or "").lower()):
		if raw in ("dye", "dyed"):
			out.append("dye")
			prev = ""
			continue
		w = _word(raw, vocab) if raw.isalpha() else None
		if w in SHADE:
			shade, prev = w + " ", ""
		elif w in FIGURE:
			if prev and out:
				out[-1] = "{0} {1}".format(out[-1], w)
			prev = ""
		elif w:
			out.append(shade + w)
			shade, prev = "", w
		else:
			shade, prev = "", ""
	return frozenset(out)


def unit_of(uom, qty, lines):
	"""'sqft', 'piece' or 'rft'. Older bills sometimes carry the wrong unit: 10.083 No's is sqft; 2 SQFT of 42 x 42 is pieces."""
	qty = float(qty or 0)
	whole = abs(qty - round(qty)) < 0.001
	if (uom or "").upper() == "RFT":
		return "rft"
	if (uom or "").upper() != "SQFT":
		return "piece" if whole else "sqft"
	area = 0
	for t in lines:
		m = _SIZE.search(t)
		if m:
			area += float(m.group(1)) * float(m.group(2)) * float(m.group(3) or 1) / 144
	return "piece" if whole and area > 2 * qty else "sqft"


def area_of(qty, uom, cf, lines):
	"""SQFT made on a line that was billed by the piece, from its sizes; 0 when the bill does not tell.
	'29 x 21 x 3' gives all the pieces; '22 x 22' is one piece, times the qty; '18.5 inches' is a round, taken as its square."""
	qty, cf = float(qty or 0), float(cf or 1)
	if (uom or "").upper() != "SQFT" and abs(cf - 1) > 0.000001:
		return qty * cf  # the scan form keeps the sqft here
	area, pcs, told = 0, 0, False
	for t in lines:
		for m in _SIZE.finditer(t):
			n = float(m.group(3) or 1)
			told = told or bool(m.group(3))
			area += float(m.group(1)) * float(m.group(2)) * n / 144
			pcs += n
	if not area:
		m = next((m for m in (_ROUND.match(t) for t in lines) if m), None)
		area = float(m.group(1)) ** 2 / 144 if m else 0
	return area if told and pcs >= qty else area * qty


def work_type(item):
	"""'Face Making + Laser + Presing' -> 'face+laser+pressing'. '' when the bill does not say: older bills carry the name of
	the piece made (Top Pressing, Round Top) whatever was done to it."""
	t = (item or "").lower()
	if "face making" in t:
		return "+".join(k for k, w in (("face", "face"), ("laser", "laser"), ("pressing", "pres")) if w in t)
	if t.strip() in ("pressing", "pressing service"):
		return "pressing"
	return "laser" if t.startswith("laser") else ""


def likeness(want, have):
	"""1 = the same woods, 0.5 and more = mostly the same, else 0."""
	if not want or not have:
		return 0
	j = len(want & have) / len(want | have)
	return j if j >= 0.5 else 0


def build(rows, customer, wood, vocab, limit=5, work=None, level=None):
	"""rows: past bill lines, newest first ({customer, customer_name, date, invoice, project, item, text, qty, uom, rate, net_rate}).
	-> {own, own_match, same, similar}: this customer's lines; the same woods for others; nearly the same woods for others.
	Others are listed once each, with their latest rate. work: only this kind of work, and old lines that do not say theirs
	(after the ones that do, for others). level: lines of this design level come first."""
	want, wtype = woods(wood, vocab), work_type(work)
	rows = [dict(r, wtype=work_type(r["item"])) for r in rows]
	if wtype:
		rows = [r for r in rows if r["wtype"] in (wtype, "")]
	if level:
		rows.sort(key=lambda r: r.get("level") != level)
	mine_first = [r for r in rows if customer and r["customer"] == customer]
	others = [r for r in rows if not (customer and r["customer"] == customer)]
	if wtype:
		others.sort(key=lambda r: not r["wtype"])
	rows = mine_first + others
	own, own_any, same, similar, seen = [], [], [], [], set()
	for r in rows:
		lines = text_lines(r["text"])
		body = [x for x in lines if not _SIZE.search(x) or woods(x, vocab)]
		have = woods("\n".join(lines), vocab) or woods(r["item"], vocab)
		like = likeness(want, have)
		mine = bool(customer) and r["customer"] == customer
		if not mine and not like:
			continue
		label = next((x for x in body if woods(x, vocab)), "") or (body[0] if body else r["item"])
		label = _SIZE.split(label)[0].strip(" =-:") or r["item"]
		sizes = [m.group(0) for m in (_SIZE.search(x) for x in lines) if m]
		rate, net = float(r["rate"] or 0), float(r.get("net_rate") or 0)
		unit, piece_rate, sqft = unit_of(r["uom"], r["qty"], lines), 0, 0
		if unit == "piece":
			# charged by the piece: shown per sqft so it can be compared, with the bill's own rate beside it
			sqft = area_of(r["qty"], r["uom"], r.get("conversion_factor"), lines)
			per = rate * float(r["qty"] or 0) / sqft if sqft else 0
			if 0 < per <= 5000:  # more than that is not face making / pressing (a finished table, say)
				unit, piece_rate, rate, net = "sqft", rate, round(per), net * per / rate if rate else 0
		out = {"customer_name": r["customer_name"], "date": str(r["date"]), "invoice": r["invoice"], "project": r["project"] or "",
			"item": r["item"], "wood": label, "sizes": sizes[:3], "more": max(len(sizes) - 3, 0), "qty": float(r["qty"] or 0),
			"unit": unit, "rate": rate, "net_rate": round(net) if 0 < net < rate * 0.99 else 0,
			"piece_rate": piece_rate, "sqft": round(sqft, 2) if piece_rate else 0,
			"exact": like == 1, "row": r.get("row_name"), "level": r.get("level") or "", "image": r.get("image") or "",
			"no_type": bool(work) and not r["wtype"]}
		if mine:
			(own if like else own_any).append(out)
		elif r["customer"] not in seen or like == 1:
			key = (r["customer"], like == 1)
			if key in seen:
				continue
			seen.update({key, r["customer"]})
			(same if like == 1 else similar).append(out)
	names = {x["customer_name"] for x in same[:limit]}
	similar = [x for x in similar if x["customer_name"] not in names]
	return {"own": (own or own_any)[:limit], "own_match": bool(own), "same": same[:limit], "similar": similar[:limit]}
