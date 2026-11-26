/* The charts and the print view of the report pages.
 *
 * Every chart is a <canvas data-chart="chart-main"> plus a
 * <script type="application/json" id="chart-main"> made by Django's
 * json_script (reports/templates/reports/includes/chart.html):
 *   {"type": "line", "labels": [...], "datasets": [{"label", "data"}], "options": {...}}
 * Chart.js picks the colours itself (its Colors plugin), except a chart with
 * one line: it takes the primary colour of the Bootstrap theme.
 *
 * The look follows the bookstore's analytics page (its static/js/analytics.js):
 * smooth lines, the theme's colours for the text and the grid, one tooltip
 * with every series of the hovered day. The two pages show the same numbers
 * and should look like one product.
 */
(function () {
  "use strict";

  // The colours of the Bootstrap theme (light and dark)
  var style = getComputedStyle(document.documentElement);
  var primary = style.getPropertyValue("--bs-primary").trim() || "#0d6efd";
  var secondary = style.getPropertyValue("--bs-secondary-color").trim() || "#6c757d";
  var grid = style.getPropertyValue("--bs-border-color").trim() || "#dee2e6";

  Chart.defaults.color = secondary;
  Chart.defaults.borderColor = grid;
  // A curve instead of a broken line, as in the bookstore
  Chart.defaults.datasets.line.tension = 0.25;

  document.querySelectorAll("canvas[data-chart]").forEach(function (canvas) {
    var source = document.getElementById(canvas.dataset.chart);
    if (!source) {
      return;
    }
    var spec = JSON.parse(source.textContent);
    var isAxisChart = spec.type === "line" || spec.type === "bar";
    if (spec.type === "line" && spec.datasets.length === 1) {
      // Only for one series: a colour set on one dataset of several would
      // switch the Colors plugin off for all of them
      spec.datasets[0].borderColor = primary;
      spec.datasets[0].backgroundColor = primary;
    }
    var options = Object.assign(
      {
        responsive: true,
        // The height comes from the CSS of .chart-box
        maintainAspectRatio: false,
        plugins: { legend: { display: spec.datasets.length > 1 || spec.type === "doughnut" } },
      },
      isAxisChart
        ? {
            // Hover anywhere over a day: one tooltip with all its values
            interaction: { mode: "index", intersect: false },
            scales: { y: { beginAtZero: true } },
          }
        : {},
      spec.options
    );
    new Chart(canvas, { type: spec.type, data: { labels: spec.labels, datasets: spec.datasets }, options: options });
  });

  // ?print=1: the page has every row; open the print dialog once it is drawn
  var script = document.currentScript;
  if (script && script.hasAttribute("data-autoprint")) {
    window.addEventListener("load", function () {
      window.print();
    });
  }
})();
