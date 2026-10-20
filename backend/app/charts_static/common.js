// Shared by every chart: one self-contained <svg>. Its styling travels inside it as a <style> scoped to
// svg.hoyack-chart, because the extracted SVG is inlined into documents whose body styles differ.
window.hoyackChart = function (s) {
  const svg = d3.select("#chart").append("svg").attr("xmlns", "http://www.w3.org/2000/svg")
    .attr("class", "hoyack-chart hoyack-chart-" + s.kind)
    .attr("width", s.width).attr("height", s.height).attr("viewBox", `0 0 ${s.width} ${s.height}`)
    .attr("font-family", "Arial, 'Liberation Sans', Helvetica, sans-serif");
  svg.append("title").text(s.title);
  svg.append("desc").text(s.alt);
  const S = "svg.hoyack-chart";
  svg.append("style").text([
    `${S}{display:block;overflow:hidden;font-size:10px;line-height:normal}`,
    `${S} text{font-family:Arial,"Liberation Sans",Helvetica,sans-serif;font-size:10px;font-weight:400;font-style:normal;letter-spacing:normal}`,
    `${S} text.title{font-size:13px;font-weight:700;fill:#111827}`,
    `${S} .axis text,${S} text.label{font-size:10px;fill:#374151}`,
    `${S} .axis path,${S} .axis line,${S} .grid line{stroke:#D1D5DB;stroke-width:1}`,
    `${S} text.source{font-size:9px;fill:#6B7280}`,
    `${S} text.pct{font-size:9px}`,
  ].join(""));
  svg.append("text").attr("class", "title").attr("x", 0).attr("y", 14).text(s.title);
  return svg;
};
// Shorten a label with an ellipsis until its measured width fits (labels are never cut by character count).
window.hoyackFit = function (sel, max) {
  const node = sel.node();
  let text = sel.text();
  while (text.length > 1 && node.getComputedTextLength() > max) { text = text.slice(0, -2).trimEnd() + "…"; sel.text(text); }
};
