(function () {
  const s = window.CHART_SPEC, m = { top: 34, right: 56, bottom: 22, left: 200 }, rowH = 26;
  const svg = window.hoyackChart(s), num = d3.format(",.0f");
  const max = d3.max(s.bars, b => b.hours) || 1;
  const x = d3.scaleLinear().domain([0, max]).range([m.left, s.width - m.right]);
  const plotBottom = m.top + s.bars.length * rowH;
  svg.append("line").attr("class", "baseline").attr("x1", m.left).attr("x2", m.left).attr("y1", m.top).attr("y2", plotBottom)
    .attr("stroke", "#D1D5DB").attr("stroke-width", 1);
  s.bars.forEach((b, i) => {
    const y = m.top + i * rowH, x1 = x(b.hours);
    svg.append("text").attr("class", "label").attr("x", m.left - 8).attr("y", y + rowH / 2 + 3)
      .attr("text-anchor", "end").text(b.label.length > 34 ? b.label.slice(0, 33) + "…" : b.label);
    svg.append("rect").attr("class", "bar").attr("x", m.left).attr("y", y + 5).attr("width", Math.max(2, x1 - m.left))
      .attr("height", rowH - 10).attr("rx", 2).attr("fill", "#4463F4");
    svg.append("text").attr("class", "label").attr("x", x1 + 5).attr("y", y + rowH / 2 + 3).text(num(b.hours) + " h");
  });
  svg.append("text").attr("class", "source").attr("x", s.width - 16).attr("y", s.height - 4)
    .attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
