// The catalog page's pricing breakdown (cPricing), redrawn as one stacked 100 % bar: each segment is a milestone's share of the investment.
(function () {
  const P = window.hoyackPalette, C = window.hoyackCatalog;
  const s = window.CHART_SPEC, fit = window.hoyackFit, svg = window.hoyackChart(s);
  const m = { left: 0, right: 16, top: 30, barH: 36 };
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
  s.parts.forEach((p, i) => {
    const lx = m.left + (i % 2) * col, ly = 90 + Math.floor(i / 2) * 14;
    C.rect(svg, lx, ly - 9, 10, 10, colour(i), { rx: 2, c: "swatch" });
    C.text(svg, lx + 16, ly, p.label + " · " + p.price_label, { c: "label" }).call(fit, col - 24);
  });
  svg.append("text").attr("class", "source").attr("x", s.width - 16).attr("y", s.height - 4).attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
