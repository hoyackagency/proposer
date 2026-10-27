// The catalog page's phase-gate chevrons (cChevron): one chevron per phase in the house blue ramp, its exit criteria under it, and the
// gate that closes the phase.
(function () {
  const P = window.hoyackPalette, C = window.hoyackCatalog;
  const s = window.CHART_SPEC, fit = window.hoyackFit, svg = window.hoyackChart(s);
  const n = s.phases.length, head = 14, overlap = 10, top = 34, h = 44, span = s.width - 16;
  const w = (span + overlap * (n - 1)) / n;
  s.phases.forEach((p, i) => {
    const x = i * (w - overlap), ramp = Math.min(i, P.ramp.length - 1), on = ramp >= 2 ? "surface" : "ink";
    const d = `M${x},${top} L${x + w - head},${top} L${x + w},${top + h / 2} L${x + w - head},${top + h} L${x},${top + h}` + (i ? ` L${x + head},${top + h / 2} Z` : " Z");
    C.path(svg, d, "chevron", { f: P.ramp[ramp] });
    const cx = x + (i ? head : 0) / 2 + (w - head) / 2;
    C.text(svg, cx, top + (p.weeks ? 19 : 25), p.label, { c: "label", a: "middle", f: on }).call(fit, w - head * 2);
    if (p.weeks) C.text(svg, cx, top + 33, "W" + p.weeks, { c: "label", a: "middle", f: on });
    p.criteria.forEach((c, j) => C.text(svg, x + 6, top + h + 20 + j * 14, "• " + c, { c: "label" }).call(fit, w - head - 12));
    const gw = Math.min(w - head - 8, 150);
    C.rect(svg, x + (w - head - gw) / 2 + 2, top + h + 92, gw, 22, P.light, { rx: 11, st: P.navy, c: "gate" });
    C.text(svg, x + (w - head) / 2 + 2, top + h + 107, p.gate, { c: "label", a: "middle" }).call(fit, gw - 14);
  });
  svg.append("text").attr("class", "source").attr("x", s.width - 16).attr("y", s.height - 4).attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
