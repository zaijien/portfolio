const target = document.getElementById("result");
const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const percent = value => value == null ? "—" : `${(value * 100).toFixed(2)}%`;
const metric = value => value == null ? "—" : value.toFixed(2);
const names = {market:"市场",industry:"行业",theme:"主题"};
const armNames = {baseline:"基准组",industry_trend:"板块走势组",industry_sentiment:"板块情绪组"};

function view(title, row) {
  const groups = Object.values(row.groups);
  return `<section><h2>${title}</h2><p>${esc(row.trade_date)} · 保存于 ${esc(row.captured_at)}
    ${row.planned_execution ? ` · 计划执行 ${esc(row.planned_execution)}` : ""}
    ${row.quote_source ? ` · 行情来源 ${esc(row.quote_source)}` : ""}</p>
    <div class="scroll"><table><thead><tr><th>板块</th><th>覆盖率</th><th>涨 / 跌 / 平</th><th>5 日相对强弱</th><th>成交额倍数</th><th>情绪分</th><th>成分来源</th></tr></thead>
    <tbody>${groups.map(group => `<tr><td>${esc(names[group.kind])} · ${esc(group.label)}</td><td>${percent(group.coverage)}</td>
      <td>${group.up} / ${group.down} / ${group.flat}</td><td>${percent(group.relative_strength_5d)}</td><td>${metric(group.turnover_ratio)}</td>
      <td>${metric(group.sentiment)}</td><td>${esc(group.membership_source)}</td></tr>`).join("")}</tbody></table></div>
    ${row.arms ? `<h3>冻结时选股结果</h3><ul>${Object.entries(row.arms).map(([key,arm]) =>
      `<li>${esc(armNames[key])} · ${arm.status === "ready" ? esc(arm.selected.join("、")) : `缺少板块数据（${esc(arm.missing_codes.join("、"))}）`}</li>`).join("")}</ul>` : ""}
    </section>`;
}

function comparison(title, report) {
  const details = report.status === "complete" ? `<div class="scroll"><table><thead><tr>
    <th>对照组</th><th>入选</th><th>扣费后收益</th><th>最大回撤</th><th>买入金额占初始资金</th><th>交易费用</th>
    </tr></thead><tbody>${Object.entries(report.arms).map(([name, arm]) => `<tr>
      <td>${esc(armNames[name])}</td><td>${esc(arm.selected.join("、"))}</td>
      <td>${percent(arm.metrics.net_return)}</td><td>${percent(arm.metrics.max_drawdown)}</td>
      <td>${percent(arm.metrics.turnover)}</td><td>${metric(arm.metrics.fees)} 元</td>
    </tr>`).join("")}</tbody></table></div>` : `<p>${esc(report.reason)}</p>`;
  return `<section><h2>${title}</h2><p>决策日 ${esc(report.trade_date)}，${esc(report.first_fill_date)} 开盘模拟成交，
    ${esc(report.valuation_date)} 收盘估值。</p>${details}</section>`;
}

function forward(data) {
  if (!data) return "";
  const rosters = data.rosters || {};
  const status = {closed:"休市", failed:"失败", blocked:"阻断", busy:"已有任务运行", collected:"采集成功",
    already_collected:"截面已保存", finished:"日终处理完成"};
  const operations = data.operations.map(entry => `<li>${esc(entry.started_at)} ·
    ${entry.action === "collect" ? "盘后采集" : "日终处理"} · ${esc(status[entry.status] || entry.status)}
    ${entry.reason ? ` · ${esc(entry.reason)}` : ""}</li>`).join("");
  return `<section><h2>前瞻研究</h2><p>已实收交易日截面 ${data.archived_sessions} 份，需连续 20 个交易日预热后才能生成合格周度决策。</p>
    ${operations ? `<details><summary>最近采集与运行记录</summary><ul>${operations}</ul></details>` : ""}
    <details><summary>审核并登记新实验</summary>
    <p>初始资金每组 100,000 元。18:00 封存，下一交易日开盘模拟。单边滑点 0.1%，佣金 0.025% 且单笔最低 5 元。</p>
    <form id="forward-plan">
      <label>正式测试结束日期<input name="end_on" type="date" required></label>
      <p>到期后封存结果。审查 Agent 只在封存后复核漏洞与失效证据。</p>
      <label>地产候选股票<input name="property" placeholder="逗号分隔"></label>
      <label>AI 候选股票<input name="ai" placeholder="逗号分隔"></label>
      <details><summary>可用股票代码</summary><p>地产 · ${esc(rosters["000006"]?.join("、"))}</p><p>AI · ${esc(rosters["930713"]?.join("、"))}</p></details>
      <div class="fields">
        <label>动量回看交易日<select name="lookback"><option>5</option><option>10</option><option selected>20</option></select></label>
        <label>目标持股数<input name="top_n" type="number" min="1" max="5" value="2" required></label>
        <label>公告权重<input name="announcement" type="number" min="0.001" max="0.05" step="0.001" value="0.03" required></label>
        <label>板块走势权重<input name="trend" type="number" min="0" max="2" step="0.01" value="1" required></label>
        <label>板块走势增量上限<input name="cap" type="number" min="0.001" max="0.25" step="0.001" value="0.05" required></label>
        <label>板块情绪权重<input name="mood" type="number" min="0.001" max="0.05" step="0.001" value="0.02" required></label>
      </div>
      <label style="display:block"><input name="gate" type="checkbox" checked> 大盘同期走弱时目标为空仓</label>
      <button type="submit">确认参数并登记</button><p class="error" id="forward-error" role="alert"></p>
    </form></details></section>` + data.studies.map(study => {
      const ledger = study.ledger;
      const names = Object.keys(study.config.sector.assignment);
      const preview = ledger?.status === "provisional" ? " · 含待核验估值" : "";
      const reviewStatus = {
        locked: "整轮结束并封存后可审查",
        sealed: study.coverage_status === "complete" ? "已封存" : "已封存 · 数据或样本不完整",
        integrity_error: "封存记录或审查报告校验失败",
        aborted: study.abort_reason,
        needs_end_date: "旧版登记缺少结束日期，需重新登记正式测试",
      }[study.review_status];
      const review = study.review;
      const rows = Object.entries(ledger?.arms || {}).map(([name, arm]) => `<tr><td>${esc(armNames[name])}</td>
        <td>${esc(Object.entries(arm.last.positions).map(([code, shares]) => `${code} × ${shares}`).join("、") || "空仓")}</td>
        <td>${metric(arm.last.cash)}</td><td>${metric(arm.last.value)}</td><td>${percent(arm.metrics.net_return)}</td>
        <td>${percent(arm.metrics.max_drawdown)}</td><td>${percent(arm.metrics.turnover)}</td><td>${metric(arm.metrics.fees)}</td></tr>`).join("");
      return `<section><h2>实验 ${esc(study.id.slice(0, 8))}${preview}</h2>
        <p>${study.config.end_on ? `测试结束日期 ${esc(study.config.end_on)} · ` : ""}${esc(reviewStatus)}</p>
        <p>${esc(names.join("、"))} · 回看 ${study.config.baseline.lookback} 日 · 目标 ${study.config.baseline.top_n} 只</p>
        <p>有效周 ${ledger?.eligible_weeks ?? 0}/12 · C 对 B 改变选股 ${ledger?.changed_weeks ?? 0}/6
          ${ledger?.assessment_ready ? " · 可做阶段性评估" : study.review_status === "aborted" ? "" : " · 继续积累样本"}</p>
        ${study.last_decision?.reason ? `<p>${esc(study.last_decision.date)} 跳过 · ${esc(study.last_decision.reason)}</p>` : ""}
        ${ledger?.missing_session ? `<p>待补行情 · ${esc(ledger.missing_session)}</p>` : ""}
        ${study.review_status === "sealed" ? `<p><a href="/api/sentiment/sealed/${esc(study.id)}" download>下载本轮封存证据</a></p>` : ""}
        ${review ? `<details><summary>封存后审查报告</summary><p>${esc(review.summary)}</p><ul>
          ${review.findings.map(row => `<li><strong>${esc(row.title)}</strong><p>证据 ${esc(row.evidence_ids.join("、"))}</p>
            <p>复核步骤 ${esc(row.reproduction)}</p><p>影响 ${esc(row.impact)}</p></li>`).join("")}</ul></details>` : ""}
        <details><summary>登记参数</summary><p>公告权重 ${study.config.baseline.announcement_weight}，板块走势权重
        ${study.config.sector.relative_strength_weight}（限幅 ±${study.config.sector.relative_strength_cap}），
        板块情绪权重 ${study.config.sector.sentiment_weight}。大盘过滤 ${study.config.baseline.use_market_gate ? "开启" : "关闭"}。</p></details>
        ${rows ? `<p>净值截至 ${esc(ledger.through)}。日历或估值缺口另行标明。</p>
        <canvas data-study="${esc(study.id)}" role="img" aria-label="三组组合净值对照"></canvas>
        <div class="scroll"><table><thead><tr><th>对照组</th><th>持仓（股）</th><th>现金</th><th>净值</th><th>收益</th><th>回撤</th><th>累计成交额 / 初始资金</th><th>费用</th></tr></thead><tbody>${rows}</tbody></table></div>` : ""}
      </section>`;
    }).join("");
}

function netValueChart(canvas, arms) {
  const sets = Object.values(arms).map(arm => arm.equity);
  const all = sets.flat().map(point => point.value);
  if (!all.length || !canvas.clientWidth) return;
  const width = canvas.clientWidth, height = 170, ratio = window.devicePixelRatio || 1;
  canvas.width = width * ratio;
  canvas.height = height * ratio;
  const ctx = canvas.getContext("2d");
  ctx.scale(ratio, ratio);
  const lo = Math.min(...all), hi = Math.max(...all);
  const span = hi - lo || 1;
  sets.forEach((series, index) => {
    const color = ["#355b7a", "#a55a16", "#087947"][index];
    ctx.fillStyle = color;
    ctx.fillText(Object.values(armNames)[index], 12 + index * 105, 15);
    ctx.strokeStyle = color;
    ctx.lineWidth = 2;
    ctx.beginPath();
    series.forEach((point, i) => {
      const x = 12 + i * (width - 24) / Math.max(1, series.length - 1);
      const y = 28 + (hi - point.value) / span * (height - 40);
      if (i) ctx.lineTo(x, y); else ctx.moveTo(x, y);
    });
    ctx.stroke();
  });
}

function load() {
return fetch("/api/sentiment/latest").then(response => {
  if (!response.ok) throw Error("读取快照失败");
  return response.json();
}).then(data => {
  target.innerHTML = forward(data.forward) + (data.prospective ? view("最近真实前瞻快照", data.prospective) :
    "<section><h2>前瞻验证</h2><p>尚无真实前瞻快照。等交易日盘后采集当日截面，并积累同口径预热数据。</p></section>") +
    (data.preview ? view(data.preview.data_kind === "real_current_roster" ?
      "真实行情回看 · 按本次取得的成分名单" : "预演快照 · 不计入前瞻样本", data.preview) : "") +
    (data.evaluations?.prospective ? comparison("已结算的前瞻样本", data.evaluations.prospective) : "") +
    (data.evaluations?.preview ? comparison("三组组合回看 · 不计入前瞻样本", data.evaluations.preview) : "");
  target.querySelectorAll("canvas[data-study]").forEach(canvas => {
    const study = data.forward.studies.find(item => item.id === canvas.dataset.study);
    netValueChart(canvas, study.ledger.arms);
  });
  target.querySelector("#forward-plan")?.addEventListener("submit", async event => {
    event.preventDefault();
    const form = event.currentTarget;
    const fields = new FormData(form);
    const button = form.querySelector("button");
    const error = form.querySelector("#forward-error");
    button.disabled = true;
    try {
      const assignment = {};
      for (const [field, group] of [["property", "000006"], ["ai", "930713"]]) {
        for (const code of fields.get(field).split(/[\s,，、;；]+/).filter(Boolean)) {
          if (!/^\d{6}$/.test(code) || assignment[code]) throw Error("请输入不重复的六位股票代码");
          assignment[code] = group;
        }
      }
      const top_n = Number(fields.get("top_n")), sentiment_weight = Number(fields.get("mood"));
      const response = await fetch("/api/sentiment/register", {method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({end_on:fields.get("end_on"),sector:{assignment,top_n,relative_strength_weight:Number(fields.get("trend")),
          relative_strength_cap:Number(fields.get("cap")),sentiment_weight},
          baseline:{top_n,lookback:Number(fields.get("lookback")),announcement_weight:Number(fields.get("announcement")),
            use_market_gate:fields.has("gate"),sentiment_weight}})});
      const record = await response.json();
      if (!response.ok) throw Error(record.error);
      await load();
    } catch (exc) {
      error.textContent = exc.message;
    } finally {
      button.disabled = false;
    }
  });
}).catch(error => { target.textContent = error.message; });
}

load();
