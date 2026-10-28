// The catalog page's pricing breakdown (cPricing), redrawn as one stacked 100 % bar: each segment is a milestone's share of the investment.
(function () {
  const P = window.hoyackPalette, C = window.hoyackCatalog;
  const s = window.CHART_SPEC, fit = window.hoyackFit, svg = window.hoyackChart(s);
  const m = { left: 0, right: 16, top: 30, barH: Math.min(72, Math.max(36, 0.25 * s.height)) };
  const total = d3.sum(s.parts, p => p.price) || 1, span = s.width - m.left - m.right;
  const colour = i => P.series[i % P.series.length], dark = i => i % P.series.length < 2;
  let x = m.left;
  s.parts.forEach((p, i) => {
    const w = span * p.price / total;
    C.rect(svg, x, m.top, w, m.barH, colour(i), { rx: 0, st: "surface", sw: 1, c: "segment" });
    if (w >= 36) C.text(svg, x + w / 2, m.top + m.barH / 2 + 4, p.share + "%", { c: "pct", a: "middle", f: dark(i) ? "surface" : "ink" });
    x += w;
  });
  const col = span / 2;   // a two-column legend under the bar
  const legendTop = m.top + m.barH + 24, rows = Math.ceil(s.parts.length / 2);
  const pitch = rows > 1 ? Math.min(28, Math.max(13.5, (s.height - 18 - legendTop) / (rows - 1))) : 0;
  s.parts.forEach((p, i) => {
    const lx = m.left + (i % 2) * col, ly = legendTop + Math.floor(i / 2) * pitch;
    C.rect(svg, lx, ly - 9, 10, 10, colour(i), { rx: 2, c: "swatch" });
    const label = C.text(svg, lx + 16, ly, "", { c: "label" });
    const price = label.append("tspan").text(" · " + p.price_label);
    const width = price.node().getComputedTextLength();
    label.insert("tspan", ":first-child").text(p.label).call(fit, Math.max(0, col - 24 - width));
  });
  svg.append("text").attr("class", "source").attr("x", s.width - 16).attr("y", s.height - 4).attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
