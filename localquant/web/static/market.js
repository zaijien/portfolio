/* Event chart. Saved and replay bars are presented independently. */

function drawMarketBars(canvas, bars, sessions = bars.map(bar => bar.date)) {
  const width = Math.max(280, canvas.clientWidth);
  const height = canvas.clientHeight;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = width * ratio;
  canvas.height = height * ratio;
  const ctx = canvas.getContext("2d");
  ctx.scale(ratio, ratio);
  const axis = 54, right = width - 12, priceTop = 12, priceBottom = height - 95;
  const volumeTop = height - 69, volumeBottom = height - 24;
  const high = Math.max(...bars.map(bar => bar.high));
  const low = Math.min(...bars.map(bar => bar.low));
  const padding = Math.max((high - low) * 0.08, high * 0.002);
  const min = low - padding, max = high + padding;
  const spacing = (right - axis) / sessions.length;
  const positions = new Map(sessions.map((date, index) => [date, index]));
  const candleWidth = Math.min(16, spacing * 0.55);
  const volumeMax = Math.max(1, ...bars.map(bar => bar.volume ?? 0));
  const y = value => priceBottom - (value - min) * (priceBottom - priceTop) / (max - min);
  const x = index => axis + (index + 0.5) * spacing;
  ctx.font = "11px system-ui";
  ctx.textBaseline = "middle";
  for (let line = 0; line <= 4; line++) {
    const value = min + (max - min) * line / 4;
    const row = y(value);
    ctx.strokeStyle = "#d0d7de";
    ctx.beginPath();
    ctx.moveTo(axis, row);
    ctx.lineTo(right, row);
    ctx.stroke();
    ctx.fillStyle = "#57606a";
    ctx.fillText(value.toFixed(2), 3, row);
  }
  ctx.fillText("成交量", 3, volumeTop + 8);
  bars.forEach(bar => {
    const center = x(positions.get(bar.date));
    const color = bar.close >= bar.open ? "#b42336" : "#15804f";
    ctx.strokeStyle = ctx.fillStyle = color;
    ctx.beginPath();
    ctx.moveTo(center, y(bar.low));
    ctx.lineTo(center, y(bar.high));
    ctx.stroke();
    ctx.fillRect(center - candleWidth / 2, y(Math.max(bar.open, bar.close)), candleWidth,
      Math.max(1.2, Math.abs(y(bar.open) - y(bar.close))));
    if (bar.volume !== null) {
      const barHeight = bar.volume * (volumeBottom - volumeTop) / volumeMax;
      ctx.globalAlpha = 0.55;
      ctx.fillRect(center - candleWidth / 2, volumeBottom - barHeight, candleWidth, barHeight);
      ctx.globalAlpha = 1;
    }
  });
  ctx.fillStyle = "#57606a";
  ctx.fillText(sessions[0], axis, height - 8);
  if (sessions.length > 1) {
    ctx.textAlign = "right";
    ctx.fillText(sessions.at(-1), right, height - 8);
  }
}

function marketBarsMarkup(bars, description) {
  if (!bars.length) return '<p class="empty">本机暂无此区间行情。</p>';
  return `<p class="muted">日线 · 不复权 · 红涨绿跌 · ${bars.length} 根</p>
    <canvas class="market-chart" role="img" aria-label="${esc(description)}"></canvas>
    <details class="market-table">
      <summary>查看逐日价格与成交量</summary>
      <table><thead><tr><th>日期</th><th>开</th><th>高</th><th>低</th><th>收</th><th>成交量（原始单位）</th></tr></thead>
      <tbody>${bars.map(bar => `<tr>${["date", "open", "high", "low", "close", "volume"]
        .map(key => `<td>${esc(bar[key] ?? "—")}</td>`).join("")}</tr>`).join("")}</tbody></table>
    </details>`;
}

function marketMetrics(series, name) {
  const m = series.metrics;
  const percent = value => value == null ? "—" : `${value > 0 ? "+" : ""}${(value * 100).toFixed(2)}%`;
  return `<div><strong>${name}</strong> · 近5日 ${percent(m.return_5d)} · 近20日 ${percent(m.return_20d)}
    · 近5日均量 / 此前15日均量 ${m.volume_5_vs_15 == null ? "—" : m.volume_5_vs_15.toFixed(2) + " 倍"}</div>`;
}

async function mountMarketPanel(panel, url) {
  let data;
  try {
    data = await getJson(url);
  } catch (error) {
    if (panel.isConnected) panel.querySelector("p").textContent = `行情加载失败：${error.message}`;
    return;
  }
  if (!panel.isConnected) return;
  const {snapshot, replay} = data;
  panel.innerHTML = `<h2>公告前市场与事后回放</h2>
    <div class="market-actions" aria-label="行情视图">
      <button type="button" data-view="snapshot">公告前快照</button>
      <button type="button" data-view="replay">事后回放</button>
    </div><div class="market-content"></div>`;
  const buttons = [...panel.querySelectorAll("button[data-view]")];
  const content = panel.querySelector(".market-content");
  function render(view) {
    buttons.forEach(button => {
      const active = button.dataset.view === view;
      button.classList.toggle("primary", active);
      button.setAttribute("aria-pressed", String(active));
    });
    if (view === "snapshot") {
      if (!snapshot) {
        content.innerHTML = '<p class="empty">该轮预测尚无已保存的公告前快照。</p>';
        if (data.snapshot_missing_reason) content.querySelector("p").textContent = data.snapshot_missing_reason;
        return;
      }
      content.innerHTML = `<p class="muted">固定快照 · ${snapshot.kind === "reconstructed" ? "由历史缓存重建" : "在分析时保存"}
        · 公告 ${esc(snapshot.publication_date)} · 日线截至 ${esc(snapshot.last_eligible_session)}</p>
        ${snapshot.used_in_prediction === false ? '<p class="muted">这轮预测未使用该快照。</p>' : ""}
        <div class="market-metrics">${marketMetrics(snapshot.stock, "个股")}${marketMetrics(snapshot.benchmark, "上证指数")}</div>
        ${snapshot.stock.missing_dates.length ? '<p class="muted">区间有缺失交易日，未计算完整的快照指标。</p>' : ""}
        ${marketBarsMarkup(snapshot.stock.bars, "公告前个股日线 K 线及成交量")}`;
    } else {
      const status = {complete:"已覆盖预测窗口", partial:"仅覆盖部分预测窗口", missing:"暂无本机行情", pending:"预测窗口内尚无已收盘交易日",
        unavailable:"该轮没有可核验的预测窗口"};
      content.innerHTML = `<p class="muted">事后行情 · ${esc(status[replay.status] || "状态未知")}
        ${replay.start ? ` · ${esc(replay.start)} 至 ${esc(replay.end)}` : ""}</p>
        ${marketBarsMarkup(replay.bars, "预测窗口内个股日线 K 线及成交量")}`;
    }
    const canvas = content.querySelector("canvas");
    if (canvas) drawMarketBars(canvas, view === "snapshot" ? snapshot.stock.bars : replay.bars);
  }
  buttons.forEach(button => button.addEventListener("click", () => render(button.dataset.view)));
  render("snapshot");
}
