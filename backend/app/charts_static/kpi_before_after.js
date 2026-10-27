// The catalog page's before/after bars (cKPI): per measure, the figure today above the target, with the assumption printed under them.
(function () {
  const P = window.hoyackPalette, C = window.hoyackCatalog;
  const s = window.CHART_SPEC, m = { top: 40, right: 110, left: 230 }, rowH = 30;
  const fit = window.hoyackFit, svg = window.hoyackChart(s);
  const max = d3.max(s.bars, b => Math.max(b.current, b.target)) || 1;
  const x = d3.scaleLinear().domain([0, max]).range([m.left, s.width - m.right]);
  C.legend(svg, s.width - 16, 28, [["Now", P.light, P.navy], ["Target", P.blue]], { a: "end" });
  s.bars.forEach((b, i) => {
    const y = m.top + i * rowH;
    C.text(svg, m.left - 8, y + rowH / 2 + 3, b.label, { c: "label", a: "end" }).call(fit, m.left - 12);
    [["now", b.current, b.current_label, y + 4], ["target", b.target, b.target_label, y + 16]].forEach(([which, value, label, by]) => {
      C.rect(svg, m.left, by, Math.max(2, x(value) - m.left), 10, which === "now" ? P.light : P.blue, { rx: 2, st: which === "now" ? P.navy : null, c: "bar " + which });
      C.text(svg, x(value) + 5, by + 9, label, { c: "label" });
    });
  });
  C.text(svg, 0, s.height - 20, s.assumption, { c: "label" }).call(fit, s.width - 32);
  svg.append("text").attr("class", "source").attr("x", s.width - 16).attr("y", s.height - 4).attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
