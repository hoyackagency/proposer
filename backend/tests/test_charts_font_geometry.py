"""Real Chromium bounds regressions from rc.3's proof charts."""

import html
import json
import re
from pathlib import Path
from uuid import uuid4

import pytest

from app.services.charts import render
from app.services.design_tokens import font_face_css


pytestmark = pytest.mark.skipif(render.find_chromium() is None, reason="no Chromium")


def _spec(kind):
    common = {"kind": kind, "width": 624, "source": "Hoyack estimate", "caption": "", "alt": "Five milestones"}
    if kind == "pricing_bar":
        names = ["Immediate containment and rescue baseline", "Release-safety setup and critical validation",
                 "Privacy, authorization and dependency remediation", "Billing and sign-in remediation",
                 "Launch acceptance, handover and launch-week coverage"]
        return {**common, "height": 420,
                "title": "Privacy, authorization and dependency remediation and Billing and sign-in remediation "
                         "are each 25% of the $19,600 investment", "total": 19600, "total_label": "$19,600",
                "parts": [{"id": str(i), "label": f"{i}. {name}", "price": price, "share": share,
                           "price_label": f"${price:,}"}
                          for i, (name, price, share) in enumerate(zip(names, [3150, 3850, 4900, 4900, 2800],
                                                                      [16, 20, 25, 25, 14]), 1)]}
    if kind == "investment":
        amounts = [31500, 23803.04, 23803.05, 23803.04, 23803.05, 23803.04, 6984.78]
        names = ["Deposit", *[f"Month {i}" for i in range(1, 6)], "Final"]
        return {**common, "height": 182, "title": "5% of the fee is invoiced at the final invoice", "holdback": True,
                "total": 157500, "total_label": "$157,500", "axis": "weeks", "total_weeks": 23,
                "points": [{"label": name, "week": week, "date": None, "amount": amount,
                            "cumulative": sum(amounts[:i + 1]), "amount_label": f"${amount:,.2f}".removesuffix(".00"),
                            "when_label": "Kickoff" if i == 0 else "Week 23" if i == 6 else name,
                            "trigger": "Monthly invoice" if 0 < i < 6 else name, "share": share}
                           for i, (name, amount, week, share) in enumerate(zip(names, amounts,
                                                                             [0, 4.34, 8.69, 13.04, 17.38, 21.72, 23],
                                                                             [20, 15, 15, 15, 15, 15, 5]))]}
    names = ["Access readiness and onsite discovery kickoff", "Complete inventory, ownership and risk tiering",
             "Policies, review-board charter and monitoring plan", "Vendor due diligence and first governance review cycle",
             "Training, board support and examiner-ready handover"]
    return {**common, "height": 220, "title": "Milestones over time", "axis": "weeks", "total_weeks": 16,
            "bands": [], "bars": [{"id": str(i), "label": f"{i}. {name}", "begin": begin, "end": end,
                                    "hours": hours, "hours_label": str(hours), "weeks_label": f"{end - begin:g}w",
                                    "final": i == 5}
                                   for i, (name, begin, end, hours) in enumerate(zip(names, [0, 1, 5, 9.6, 12.8],
                                                                                 [1, 5, 9.6, 12.8, 16],
                                                                                 [40, 160, 184, 128, 128]), 1)]}


PROBE = """<script>
(async () => {
  await document.fonts.ready;
  for (let n=0; !document.querySelector('svg') && n<100; n++)
    await new Promise(resolve => setTimeout(resolve, 10));
  await document.fonts.ready;
  const box = n => { const r=n.getBoundingClientRect(); return [r.left,r.top,r.right,r.bottom]; };
  const svg = document.querySelector('svg');
  const result = {loaded: document.fonts.check('400 10px "Open Sans"'), svg:svg && box(svg),
    labels:[...document.querySelectorAll('text.label')].map(n => ({text:n.textContent,box:box(n),classes:n.getAttribute('class'),
      spans:[...n.querySelectorAll('tspan')].map(t=>t.textContent)})),
    swatches:[...document.querySelectorAll('rect.swatch')].map(box)};
  const pre=document.createElement('pre'); pre.id='geometry'; pre.textContent=JSON.stringify(result);
  document.body.append(pre);
})();
</script>"""


def _bounds(page_html, directory):
    page = directory / f"geometry-{uuid4().hex}.html"
    page.write_text(page_html.replace("</body>", PROBE + "</body>"), encoding="utf-8")
    try:
        dom = render._chromium(["--dump-dom", page.as_uri()]).stdout.decode()
    finally:
        page.unlink(missing_ok=True)
    found = re.search(r'<pre id="geometry">(.*?)</pre>', dom, re.S)
    assert found, "Chart/font-ready measurement did not finish"
    return json.loads(html.unescape(found.group(1)))


def _overlap(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _word_prefix(printed, original):
    head = printed[:-1]
    return printed == original or (printed.endswith("…") and original.startswith(head)
                                   and (original[len(head):len(head) + 1] == " " or " " not in head))


@pytest.mark.parametrize("kind", ["pricing_bar", "phases", "investment"])
@pytest.mark.parametrize("inline", [False, True], ids=["chart-page", "exported-svg"])
def test_real_chart_labels_fit_after_fonts_load(kind, inline):
    """Inspect actual boxes after Open Sans loads, also when the saved SVG enters a PDF's font environment."""
    directory = Path.home() / ".cache" / "proposer-chart-tests" / "font-geometry"
    directory.mkdir(parents=True, exist_ok=True)
    spec = _spec(kind)
    if inline:
        image = render.render_chart(spec, cache_dir=directory)
        page = f'<html><head><meta charset="utf-8"><style>{font_face_css("data")}</style></head><body>{image.svg}</body></html>'
    else:
        page = render._page(render._prepare(spec))
    result = _bounds(page, directory)
    assert result["loaded"] and result["svg"], result
    left, top, right, bottom = result["svg"]
    for label in result["labels"]:
        a, b, c, d = label["box"]
        assert left - .5 <= a and c <= right + .5 and top - .5 <= b and d <= bottom + .5, label
        assert not any(_overlap(label["box"], swatch) for swatch in result["swatches"]), label
    if kind == "pricing_bar":
        assert len(result["labels"]) == len(spec["parts"])
        for actual, part in zip(result["labels"], spec["parts"]):
            assert actual["spans"][1] == " · " + part["price_label"]
            assert _word_prefix(actual["spans"][0], part["label"]), actual
    if kind == "investment":
        amounts = [a for a in result["labels"] if a["classes"] == "label amount"]
        assert [a["spans"][0] for a in amounts] == [p["amount_label"] for p in spec["points"]]
        labels = [a for a in result["labels"] if a["classes"] == "label"]
        originals = [label for p in spec["points"] for label in (p["when_label"], p["trigger"])]
        assert len(labels) == len(originals)
        assert all(_word_prefix(a["text"], original) for a, original in zip(labels, originals))
        for i, a in enumerate(labels):
            for b in labels[i + 1:]:
                if abs(a["box"][1] - b["box"][1]) < .1:
                    assert b["box"][0] - a["box"][2] >= 2, (a, b)
