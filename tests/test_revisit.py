"""A shopper back for the same product: the site and the app show what changed since THEIR last visit and offer
to follow its price. Only prices checked on the store page are kept and compared (feedback: confirmed prices)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = Path("static/index.html").read_text(encoding="utf-8")


def _revisit_js() -> str:
    start = PAGE.index("// ---------- a shopper coming back to the same product")
    return PAGE[start:PAGE.index("function card(p, i, rank, turn) {")]


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_site_compares_only_checked_prices_from_an_earlier_visit():
    script = """
let mem = {}; const store = {get: (k, d) => mem[k] ?? d, set: (k, v) => { mem[k] = JSON.parse(JSON.stringify(v)); }};
const L = (a, e) => a, fmt = n => n + ' ج', esc = x => String(x), ago = at => 'x';
""" + _revisit_js() + """
const H = 3600e3, t0 = 1.7e12;
const mk = price => ({action: 'search', request: 'إنفينكس نوت ٦٠ برو', results: [
  {url: 'u1', price, checked_at: 1, store: 'B.TECH'}, {url: 'u2', price: 30000, store: 'x'}]});
const out = {};
out.first = markRevisit(mk(24890), t0);
out.sameVisit = markRevisit(mk(24500), t0 + 10 * 60e3);
const later = mk(23900); later.request = 'انفينكس نوت 60 برو';
out.later = markRevisit(later, t0 + 48 * H);
out.redraw = markRevisit(mk(23900), t0 + 48 * H + 60e3);
out.line = sinceLine(out.later.results[0]);
out.box = revisitBox(out.later, 2);
console.log(JSON.stringify(out));
"""
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    out = json.loads(res.stdout)
    assert not out["first"].get("revisit") and "since" not in out["first"]["results"][0]
    assert not out["sameVisit"].get("revisit")  # ten minutes later is the same visit
    later = out["later"]
    assert later["revisit"] is True
    assert later["results"][0]["since"]["price"] == 24500  # the last price that visit saw
    assert "since" not in later["results"][1]  # never checked on its page: nothing kept, nothing compared
    assert out["redraw"]["results"][0]["since"]["price"] == 24500  # stays while redrawn in the same visit
    assert "نزل 600 ج من آخر زيارة ليك" in out["line"]
    assert 'data-follow-best="2:0"' in out["box"] and "تابع سعره" in out["box"]


def test_site_marks_answers_and_shows_the_line_and_box():
    assert "markRevisit(d);" in PAGE
    assert "${sinceLine(p)}" in PAGE and "revisitBox(d, turn)" in PAGE
    assert "[data-follow-best]" in PAGE


def test_app_does_the_same():
    lib = Path("mobile/lib")
    rv = (lib / "revisit.dart").read_text(encoding="utf-8")
    assert "checked_at" in rv and "visitGap = 3600" in rv
    assert "Revisit.instance.mark(d)" in (lib / "screens/search.dart").read_text(encoding="utf-8")
    assert "_revisitBox(all)" in (lib / "screens/search.dart").read_text(encoding="utf-8")
    assert "Revisit.line(p)" in (lib / "widgets/offer_card.dart").read_text(encoding="utf-8")
    assert "Revisit.instance.load()" in (lib.parent / "lib/main.dart").read_text(encoding="utf-8")
    assert re.search(r"seenMax = 400", rv)
