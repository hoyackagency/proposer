from scripts import rc3_scan
from tests.test_layout_before_after import BODY, fake_pdf

TEXT = """Payment terms: Hoyack will invoice monthly.
Schedule a meeting:
https://calendly.com/hoyack
Schedule a meeting:

2 Overview
Pricing for support has Not Established yet; subject to validation. Brandon's agent pipeline at maximum-thinking.
The client's budget of $55,000 and $55,000 again; Ongoing support (optional).
Notices to Unknown address. ########## and ##########"""


def test_scan_text_counts_every_key() -> None:
    counts = rc3_scan.scan_text(TEXT, budgets=(55000,), phrases=("Upwork client 1020326286",))
    assert counts == {"##########": 2, "Unknown address": 1, "orphan Schedule a meeting:": 1, "not established": 1,
                      "subject to validation": 1, "agent pipeline": 1, "maximum-thinking": 1, "Brandon's": 1,
                      "Payment terms:": 1, "Ongoing support": 1, "budget $55,000": 2, "Upwork client 1020326286": 0}
    assert rc3_scan.ZERO_KEYS == ("##########", "Unknown address", "orphan Schedule a meeting:")


def test_scan_text_joins_wrapped_phrases() -> None:
    assert rc3_scan.scan_text("subject to\nvalidation and Unknown\naddress")["subject to validation"] == 1
    assert rc3_scan.scan_text("Schedule a meeting: https://calendly.com/hoyack")["orphan Schedule a meeting:"] == 0


def test_scan_pdf_reads_the_text_layer(tmp_path) -> None:
    pdf = tmp_path / "x.pdf"
    fake_pdf(pdf, [[(0.75, 1.0, BODY, False, "Cover")], [(0.75, 1.0, BODY, False, "Notices to Unknown address ##########")]])
    counts = rc3_scan.scan_pdf(pdf)
    assert counts["Unknown address"] == 1 and counts["##########"] == 1


SPECS = [{"kind": "phases", "title": "Plan", "rows": [{"label": "Discovery and scope"}, {"label": "Implementation"},
                                                        {"label": "launch readiness"}, {"label": "critical validation step"},
                                                        {"label": "leadership is 33%"}, {"label": "R&D budget"},
                                                        {"label": "Pilot rollout"}]}]


def svg(*texts: str) -> str:
    return "<html><figure><svg>" + "".join(f'<text x="1">{t}</text>' for t in texts) + "</svg></figure></html>"


def test_whole_word_cuts_and_exact_labels_pass() -> None:
    html = svg("Discovery and scope", "Discovery and…", "Implementa…", "0", "12", "R&amp;D budget",
               "<tspan>Pilot</tspan> <tspan>rollout</tspan>", "Plan")
    assert rc3_scan.label_cuts(html, SPECS) == []


def test_mid_word_and_unmarked_cuts_are_reported() -> None:
    cuts = rc3_scan.label_cuts(svg("launc", "critical val", "leadersh is 33%", "Discovery and sco…"), SPECS)
    assert cuts == ["'launc': cut without an ellipsis (label 'launch readiness')",
                    "'critical val': cut without an ellipsis (label 'critical validation step')",
                    "'leadersh is 33%': cut without an ellipsis (label 'leadership is 33%')",
                    "'Discovery and sco…': cut mid-word (label 'Discovery and scope')"]


def test_numbered_titles_are_reported() -> None:
    assert rc3_scan.label_cuts(svg(), [{"kind": "phases", "title": "1. Discovery"}]) == ["numbered title '1. Discovery'"]


def test_png_labels_require_the_separate_visual_read():
    # PNG pixels have no SVG text layer: an empty result cannot certify their labels.
    assert rc3_scan.label_cuts('<html><img src="data:image/png;base64,AAAA"></html>', SPECS) == []


def test_cli_reports_zero_key_failures_and_html_cuts(tmp_path, capsys):
    import json

    pdf = tmp_path / "x.pdf"
    fake_pdf(pdf, [[(0.75, 1.0, BODY, False, "Unknown address")]])
    assert rc3_scan.main([str(pdf), "--budget", "55000", "--phrase", "QA:"]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["scan"]["Unknown address"] == 1 and output["scan"]["QA:"] == 0
    html, specs = tmp_path / "x.html", tmp_path / "specs.json"
    html.write_text(svg("launc"))
    specs.write_text(json.dumps(SPECS))
    assert rc3_scan.main(["--html", str(html), "--specs", str(specs)]) == 1
    assert json.loads(capsys.readouterr().out)["cuts"]
    html.write_text(svg("launch readiness"))
    assert rc3_scan.main(["--html", str(html), "--specs", str(specs)]) == 0
