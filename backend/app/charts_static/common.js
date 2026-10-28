// Shared by every chart: one self-contained <svg>. Its styling travels inside it as a <style> scoped to
// svg.hoyack-chart, because the extracted SVG is inlined into documents whose body styles differ.
const T = window.CHART_THEME || {};
const FONT = T.font || "Arial, 'Liberation Sans', Helvetica, sans-serif";
const TITLE = T.title || "#111827", LABEL = T.label || "#374151", AXIS = T.axis || "#D1D5DB", SOURCE = T.source || "#6B7280";
const SERIES = T.series || [];
window.hoyackPalette = { blue: SERIES[0] || "#4463F4", navy: SERIES[1] || "#111827", light: T.series_light || "#EEF1FE",
  axis: AXIS, source: SOURCE, ink: TITLE,
  // The theme's five series (only two were reachable before), the catalog page's status colours and its sequential blue ramp.
  series: SERIES.length ? SERIES : ["#4463F4", "#111827"], status: T.status || {}, ramp: T.ramp || [] };
window.hoyackChart = function (s) {
  // A long title arrives as two lines and a height already grown by the extra line (render._prepare).
  const lines = s.title_lines || [s.title], extra = (lines.length - 1) * 15;
  const svg = d3.select("#chart").append("svg").attr("xmlns", "http://www.w3.org/2000/svg")
    .attr("class", "hoyack-chart hoyack-chart-" + s.kind)
    .attr("width", s.width).attr("height", s.height).attr("viewBox", `0 0 ${s.width} ${s.height}`)
    .attr("font-family", FONT);
  svg.append("title").text(s.title);
  svg.append("desc").text(s.alt);
  const S = "svg.hoyack-chart";
  svg.append("style").text([
    `${S}{display:block;overflow:hidden;font-size:10px;line-height:normal}`,
    `${S} text{font-family:${FONT};font-size:10px;font-weight:400;font-style:normal;letter-spacing:normal}`,
    `${S} text.title{font-size:13px;font-weight:700;fill:${TITLE}}`,
    `${S} .axis text,${S} text.label{font-size:10px;fill:${LABEL}}`,
    `${S} .axis path,${S} .axis line,${S} .grid line{stroke:${AXIS};stroke-width:1}`,
    `${S} text.source{font-size:10px;fill:${SOURCE}}`,
    `${S} text.pct{font-size:10px}`,
  ].join(""));
  const title = svg.append("text").attr("class", "title").attr("x", 0).attr("y", 14);
  if (lines.length === 1) title.text(lines[0]);
  else lines.forEach((line, i) => title.append("tspan").attr("x", 0).attr("dy", i ? 15 : 0).text(line));
  if (!extra) return svg;
  s.height -= extra;   // the kind script lays out against the original height, inside a group below the extra title line
  return svg.append("g").attr("transform", "translate(0," + extra + ")");
};
// Fit whole words plus an ellipsis; only a single over-long word may be cut by characters.
window.hoyackFit = function (sel, max) {
  const node = sel.node();
  const words = sel.text().split(" ");
  let text = words.join(" ");
  while (words.length > 1 && node.getComputedTextLength() > max) {
    words.pop();
    text = words.join(" ") + "…";
    sel.text(text);
  }
  // Only a single word wider than its box may be shortened by characters.
  let word = words[0];
  while (word.length && node.getComputedTextLength() > max) {
    word = word.slice(0, -1);
    sel.text(word + "…");
  }
};
