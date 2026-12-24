// One bar per team size: its length is the weeks the work takes, with the weeks and the price written beside it. No odds.
(function () {
  const P = window.hoyackPalette, fit = window.hoyackFit, s = window.CHART_SPEC;
  const svg = window.hoyackChart(s), left = 210, right = s.width - 170, top = 34, rowH = 34;
  const x = d3.scaleLinear().domain([0, d3.max(s.rows, r => r.weeks) || 1]).range([left, right]);
  s.rows.forEach((r, i) => {
    const y = top + i * rowH, end = Math.max(left + 2, x(r.weeks));
    svg.append("text").attr("class", "label").attr("x", left - 8).attr("y", y + 16).attr("text-anchor", "end").text(r.label).call(fit, left - 12);
    svg.append("rect").attr("x", left).attr("y", y + 3).attr("width", end - left).attr("height", 18).attr("rx", 2).attr("fill", r.chosen ? P.navy : P.blue);
    svg.append("text").attr("class", "label").attr("x", end + 7).attr("y", y + 16).text(r.weeks_label + ", " + r.price_label)
      .style("font-weight", r.chosen ? 700 : 400);
  });
  svg.append("line").attr("class", "baseline").attr("x1", left).attr("x2", left).attr("y1", top).attr("y2", top + s.rows.length * rowH - 8)
    .attr("stroke", P.axis).attr("stroke-width", 1);
  svg.append("text").attr("class", "source").attr("x", s.width - 16).attr("y", s.height - 4).attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
