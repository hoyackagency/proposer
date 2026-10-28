(function () {
  const P = window.hoyackPalette;
  const s = window.CHART_SPEC, m = { top: 34, right: 84, bottom: 36, left: 230 }, rowH = 30;
  const fit = window.hoyackFit, svg = window.hoyackChart(s), num = d3.format(",.0f");
  const x = d3.scaleLinear().domain([0, Math.max(1, s.total_weeks)]).range([m.left, s.width - m.right]);
  const plotBottom = m.top + s.bars.length * rowH;
  const ticks = x.ticks(Math.min(8, Math.ceil(s.total_weeks))).filter(Number.isInteger);
  // A client blackout or freeze: a shaded column with its label, drawn first so it sits behind the grid and the bars.
  (s.bands || []).forEach(band => {
    const x0 = x(band.start), x1 = x(band.end);
    svg.append("rect").attr("class", "band").attr("x", x0).attr("y", m.top).attr("width", Math.max(1, x1 - x0))
      .attr("height", plotBottom - m.top).attr("fill", P.light);
    svg.append("text").attr("class", "label band-label").attr("x", (x0 + x1) / 2).attr("y", m.top - 4)
      .attr("text-anchor", "middle").text(band.label);
  });
  svg.append("g").attr("class", "grid").selectAll("line").data(ticks).join("line")
    .attr("x1", d => x(d)).attr("x2", d => x(d)).attr("y1", m.top).attr("y2", plotBottom);
  svg.append("g").attr("class", "axis").attr("transform", `translate(0,${plotBottom + 4})`)
    .call(d3.axisBottom(x).tickValues(ticks).tickFormat(num).tickSizeOuter(0)).selectAll("text").attr("font-size", 10);
  svg.append("text").attr("class", "label").attr("x", m.left - 12).attr("y", plotBottom + 18)
    .attr("text-anchor", "end").text("Weeks from kickoff");
  const ramp = P.ramp.length ? P.ramp : [P.blue];
  s.bars.forEach((b, i) => {
    const y = m.top + i * rowH, x0 = x(b.begin), x1 = x(b.end), mid = y + rowH / 2;
    svg.append("text").attr("class", "label").attr("x", m.left - 8).attr("y", mid + 3)
      .attr("text-anchor", "end").text(b.label).call(fit, m.left - 12);
    svg.append("rect").attr("class", "bar").attr("x", x0).attr("y", y + 6).attr("width", Math.max(2, x1 - x0))
      .attr("height", rowH - 12).attr("rx", 2).attr("fill", ramp[Math.min(i, ramp.length - 1)]);
    // The milestone's end: a diamond, the final milestone's larger and in navy (catalog cGantt).
    svg.append("path").attr("class", b.final ? "diamond final" : "diamond")
      .attr("d", d3.symbol(d3.symbolDiamond, b.final ? 90 : 50)())
      .attr("transform", `translate(${x1},${mid})`).attr("fill", b.final ? P.navy : P.blue);
    const hours = svg.append("text").attr("class", "label").attr("x", x1 + 9).attr("y", mid + 3).text(b.hours_label + " h");
    svg.append("text").attr("class", "label duration").attr("x", x1 + 9 + hours.node().getComputedTextLength() + 6)
      .attr("y", mid + 3).text(b.weeks_label);
  });
  svg.append("text").attr("class", "source").attr("x", s.width - m.right).attr("y", s.height - 4)
    .attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
