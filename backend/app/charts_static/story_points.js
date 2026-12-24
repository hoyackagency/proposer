(function () {
  const P = window.hoyackPalette;
  const s = window.CHART_SPEC, both = s.blocks.some(b => b.hours_label);   // without hours: points only
  const m = { top: both ? 58 : 32, right: 66, bottom: 24, left: 230 }, rowH = both ? 42 : 26;
  const fit = window.hoyackFit, svg = window.hoyackChart(s);
  const maxPoints = d3.max(s.blocks, b => b.story_points) || 1;
  const maxHours = d3.max(s.blocks, b => b.hours) || 1;
  const right = s.width - m.right;
  const pointsX = d3.scaleLinear().domain([0, maxPoints]).range([m.left, right]);
  const hoursX = d3.scaleLinear().domain([0, maxHours]).range([m.left, right]);
  const plotBottom = m.top + s.blocks.length * rowH;

  if (both) {
  svg.append("rect").attr("x", m.left).attr("y", 28).attr("width", 12).attr("height", 10).attr("fill", P.blue);
  svg.append("text").attr("class", "label").attr("x", m.left + 18).attr("y", 37).text("Story points");
  svg.append("rect").attr("x", m.left + 112).attr("y", 28).attr("width", 12).attr("height", 10).attr("fill", P.navy);
  svg.append("text").attr("class", "label").attr("x", m.left + 130).attr("y", 37).text("Hours");
  }
  svg.append("line").attr("class", "baseline").attr("x1", m.left).attr("x2", m.left)
    .attr("y1", m.top).attr("y2", plotBottom).attr("stroke", P.axis).attr("stroke-width", 1);

  s.blocks.forEach((b, i) => {
    const y = m.top + i * rowH;
    svg.append("text").attr("class", "label").attr("x", m.left - 8).attr("y", y + (both ? 22 : 14))
      .attr("text-anchor", "end").text(b.label).call(fit, m.left - 12);
    svg.append("rect").attr("class", "bar story-points").attr("x", m.left).attr("y", y + 3)
      .attr("width", Math.max(2, pointsX(b.story_points) - m.left)).attr("height", 13).attr("rx", 2).attr("fill", P.blue);
    svg.append("text").attr("class", "label").attr("x", pointsX(b.story_points) + 5).attr("y", y + 14)
      .text(b.story_points_label);
    if (!both) return;
    svg.append("rect").attr("class", "bar hours").attr("x", m.left).attr("y", y + 22)
      .attr("width", Math.max(2, hoursX(b.hours) - m.left)).attr("height", 13).attr("rx", 2).attr("fill", P.navy);
    svg.append("text").attr("class", "label").attr("x", hoursX(b.hours) + 5).attr("y", y + 33).text(b.hours_label);
  });
  svg.append("text").attr("class", "source").attr("x", s.width - 16).attr("y", s.height - 4)
    .attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
