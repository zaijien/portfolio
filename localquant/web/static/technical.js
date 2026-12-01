"use strict";

const form = document.getElementById("query");
const result = document.getElementById("result");
const statusLine = document.getElementById("status");
const chart = document.getElementById("chart");
const submit = document.getElementById("run");
let snapshot = null;
let snapshotSource = null;

const number = value => value == null ? "—" : value.toFixed(2);
const percent = value => value == null ? "—" : `${(value * 100).toFixed(2)}%`;
const points = value => value == null ? "—" : `${(value * 100).toFixed(2)} 个百分点`;

function drawChart() {
  if (result.hidden || !snapshot) return;
  const bars = snapshot.inputs.stock.bars.filter(bar => bar.volume > 0);
  chart.hidden = !bars.length;
  document.getElementById("chart-missing").hidden = bars.length > 0;
  if (bars.length) drawMarketBars(chart, bars, snapshot.sessions);
}

function show(data) {
  snapshot = data;
  const stock = data.result.series.stock;
  const market = data.result.series.benchmark;
  const relative = data.result.stock_minus_benchmark_return;
  const a = stock.metrics, b = market.metrics;
  document.getElementById("title").textContent = `${data.stock_code}  · 日线价格与成交量`;
  document.getElementById("coverage").textContent =
    `纳入 ${data.sessions[0]} 至 ${data.sessions.at(-1)} 的 ${data.sessions.length} 个交易日`;
  const rows = [
    ["5 日涨跌", percent(a.close_returns["5"]), percent(b.close_returns["5"]), points(relative["5"])],
    ["20 日涨跌", percent(a.close_returns["20"]), percent(b.close_returns["20"]), points(relative["20"])],
    ...[5, 20, 60].map(period => [`SMA ${period}`, number(a.sma[period]), number(b.sma[period]), "—"]),
    ["RSI 14", number(a.rsi_14), number(b.rsi_14), "—"],
    ["MACD 快慢线差", number(a.macd_12_26_9.line), number(b.macd_12_26_9.line), "—"],
    ["MACD 信号线", number(a.macd_12_26_9.signal), number(b.macd_12_26_9.signal), "—"],
    ["MACD 柱", number(a.macd_12_26_9.histogram), number(b.macd_12_26_9.histogram), "—"],
    ["近 5 日 / 此前 15 日成交量", number(a.volume_5_vs_prior_15), number(b.volume_5_vs_prior_15), "—"],
  ];
  const table = document.getElementById("metrics");
  table.replaceChildren(...rows.map(([label, ...values]) => {
    const row = document.createElement("tr");
    const heading = document.createElement("th");
    heading.scope = "row";
    heading.textContent = label;
    row.append(heading);
    for (const value of values) row.insertCell().textContent = value;
    return row;
  }));
  const sources = document.getElementById("sources");
  sources.replaceChildren();
  for (const [name, key, coverage] of [["个股", "stock", stock], ["上证指数", "benchmark", market]]) {
    const item = document.createElement("p");
    const dates = [["缺行", coverage.missing_dates], ["零成交", coverage.zero_volume_dates],
      ["成交量未知", coverage.unknown_volume_dates]]
      .filter(([, days]) => days.length).map(([label, days]) => `${label} ${days.join("、")}`);
    item.textContent = `${name} · 连续可用 ${coverage.trailing_usable_sessions} 日 · ${dates.join(" · ") || "窗口内无缺口"} · ${data.inputs[key].source?.cache_file ?? "无缓存文件"}`;
    sources.append(item);
  }
  const provenance = document.createElement("p");
  provenance.textContent = `当前缓存重建，历史可得时间待核验。快照指纹 ${data.sha256}`;
  sources.append(provenance);
  result.hidden = false;
  drawChart();
}

form.addEventListener("submit", async event => {
  event.preventDefault();
  if (submit.disabled) return;
  const values = new FormData(form);
  const params = new URLSearchParams({stock: values.get("stock"), start: values.get("start"),
    as_of: `${values.get("as_of")}+08:00`});
  submit.disabled = true;
  result.hidden = true;
  snapshotSource = null;
  statusLine.classList.remove("error");
  statusLine.textContent = "正在读取本地日线…";
  try {
    const response = await fetch(`/api/market/daily-technical?${params}`);
    const source = await response.text();
    const payload = JSON.parse(source);
    if (!response.ok) throw new Error(payload.error || "技术快照生成失败");
    show(payload);
    snapshotSource = source;
    statusLine.textContent = Object.values(payload.result.series).every(item => item.status === "complete")
      ? "已生成快照。" : "已生成快照，部分行情不可用。";
  } catch (error) {
    statusLine.classList.add("error");
    statusLine.textContent = error.message;
  } finally {
    submit.disabled = false;
  }
});

document.getElementById("download").addEventListener("click", () => {
  if (!snapshotSource) return;
  const url = URL.createObjectURL(new Blob([snapshotSource], {type: "application/json"}));
  const link = document.createElement("a");
  link.href = url;
  link.download = `technical-${snapshot.stock_code}-${snapshot.as_of.slice(0, 10)}.json`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});

new ResizeObserver(drawChart).observe(chart.parentElement);
