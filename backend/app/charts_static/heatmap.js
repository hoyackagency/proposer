(function () {
  const P = window.hoyackPalette;
  const s = window.CHART_SPEC, m = { top: 34, right: 12, bottom: 22, left: 210 };
  const svg = window.hoyackChart(s);
  const w = s.width - m.left - m.right, rowH = 34;
  const x = d3.scaleBand().domain(d3.range(s.months.length)).range([m.left, m.left + w]).padding(0.04);
  const color = d3.scaleLinear().domain([0, 1]).range([P.light, P.blue]);
  const g = svg.append("g");
  s.rows.forEach((row, i) => {
    const y = m.top + i * rowH;
    const lab = g.append("text").attr("class", "label").attr("x", 0).attr("y", y + rowH / 2 + 3).text(`${row.label} · ${row.price}`);
    if (lab.node().getComputedTextLength() > m.left - 8) {  // too wide for one line: team on top, price below
      lab.text(null).attr("y", y + rowH / 2 - 2);
      lab.append("tspan").attr("x", 0).text(row.label);
      lab.append("tspan").attr("x", 0).attr("dy", 12).text(row.price);
    }
    row.cells.forEach((v, j) => {
      g.append("rect").attr("class", "cell").attr("x", x(j)).attr("y", y + 2).attr("width", x.bandwidth())
        .attr("height", rowH - 4).attr("fill", color(v));
      if (x.bandwidth() >= 28) g.append("text").attr("class", "pct").attr("x", x(j) + x.bandwidth() / 2)
        .attr("y", y + rowH / 2 + 3).attr("text-anchor", "middle").attr("fill", v > 0.55 ? "#ffffff" : P.navy)
        .text(`${Math.round(v * 100)}%`);
    });
    if (row.offer) g.append("rect").attr("x", m.left - 2).attr("y", y + 1).attr("width", w + 4).attr("height", rowH - 2)
      .attr("fill", "none").attr("stroke", P.navy).attr("stroke-width", 2);
  });
  const axisY = m.top + s.rows.length * rowH + 12;
  const step = Math.max(Math.ceil(s.months.length / 12), Math.ceil(52 / x.step()));  // "Mmm YYYY" needs ~50 px
  s.months.forEach((mo, j) => { if (j % step === 0) svg.append("text").attr("class", "label")
    .attr("x", x(j) + x.bandwidth() / 2).attr("y", axisY).attr("text-anchor", "middle").text(mo.label); });
  if (s.target_index !== null && s.target_index !== undefined) svg.append("line").attr("x1", x(s.target_index) + x.bandwidth())
    .attr("x2", x(s.target_index) + x.bandwidth()).attr("y1", m.top - 4).attr("y2", axisY - 10).attr("stroke", P.navy)
    .attr("stroke-dasharray", "4 3");
  if (s.target_index !== null && s.target_index !== undefined) svg.append("text").attr("class", "label")
    .attr("x", Math.min(x(s.target_index) + x.bandwidth(), s.width - m.right - 16)).attr("y", m.top - 7)
    .attr("text-anchor", "middle").text("Target");
  // Legend: the colour scale, needed when cells are too narrow for percentages.
  const legend = svg.append("g").attr("class", "legend"), ly = axisY + 12;
  let lx = m.left;
  const word = (t) => { const n = legend.append("text").attr("class", "label").attr("x", lx).attr("y", ly + 8).text(t);
    lx += n.node().getComputedTextLength() + 6; };
  word("Chance of finishing:"); word("0%");
  d3.range(10).forEach(i => { legend.append("rect").attr("x", lx + i * 12).attr("y", ly).attr("width", 12).attr("height", 9)
    .attr("fill", color((i + 0.5) / 10)); });
  lx += 10 * 12 + 6; word("100%");
  svg.append("text").attr("class", "source").attr("x", s.width - m.right).attr("y", s.height - 4)
    .attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
