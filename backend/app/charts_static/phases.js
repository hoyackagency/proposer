(function () {
  const P = window.hoyackPalette;
  const s = window.CHART_SPEC, m = { top: 34, right: 64, bottom: 36, left: 230 }, rowH = 30;
  const fit = window.hoyackFit, svg = window.hoyackChart(s), num = d3.format(",.0f");
  const x = d3.scaleLinear().domain([0, Math.max(1, s.total_weeks)]).range([m.left, s.width - m.right]);
  const plotBottom = m.top + s.bars.length * rowH;
  const ticks = x.ticks(Math.min(8, Math.ceil(s.total_weeks))).filter(Number.isInteger);
  svg.append("g").attr("class", "grid").selectAll("line").data(ticks).join("line")
    .attr("x1", d => x(d)).attr("x2", d => x(d)).attr("y1", m.top).attr("y2", plotBottom);
  svg.append("g").attr("class", "axis").attr("transform", `translate(0,${plotBottom + 4})`)
    .call(d3.axisBottom(x).tickValues(ticks).tickFormat(num).tickSizeOuter(0)).selectAll("text").attr("font-size", 10);
  svg.append("text").attr("class", "label").attr("x", m.left - 12).attr("y", plotBottom + 18)
    .attr("text-anchor", "end").text("Weeks from kickoff");
  s.bars.forEach((b, i) => {
    const y = m.top + i * rowH, x0 = x(b.begin), x1 = x(b.end);
    svg.append("text").attr("class", "label").attr("x", m.left - 8).attr("y", y + rowH / 2 + 3)
      .attr("text-anchor", "end").text(b.label).call(fit, m.left - 12);
    svg.append("rect").attr("class", "bar").attr("x", x0).attr("y", y + 6).attr("width", Math.max(2, x1 - x0))
      .attr("height", rowH - 12).attr("rx", 2).attr("fill", P.blue);
    svg.append("text").attr("class", "label").attr("x", x1 + 5).attr("y", y + rowH / 2 + 3)
      .text(b.hours_label + " h");
  });
  svg.append("text").attr("class", "source").attr("x", s.width - m.right).attr("y", s.height - 4)
    .attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
