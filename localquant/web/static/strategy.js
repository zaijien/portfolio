const form = document.getElementById("new-job");
const panel = document.getElementById("job");
const historyList = document.getElementById("history");
const historySearch = document.getElementById("history-search");
const createView = document.getElementById("create-view");
const api = "/api/strategy/jobs";
const statuses = {
  preparing:"准备计划", awaiting_approval:"待审核参数", queued:"等待运行",
  running:"回测中", reviewing:"生成解读", completed:"已完成", failed:"失败", interrupted:"已中断",
  data_blocked:"数据未齐"
};
const stages = {
  data:"检查本地行情并补齐缺失日线", plan:"Agent 正在拟定计划", announcement_replay:"查找公告原文并重建历史信号",
  historical_roster:"核对并补采历史证券名单", exp001_preflight:"核对 EXP-001 行情、名单与预登记条件",
  market:"第 1 / 3 组 · 只看行情", announcement:"第 2 / 3 组 · 行情加公告",
  sentiment:"第 3 / 3 组 · 行情加公告和情绪", review:"汇总回测结果"
};
const arms = {market:"只看行情", announcement:"行情加公告", sentiment:"行情加公告和情绪", market_sentiment:"行情加行业情绪"};
const dataModes = {recorded_in_time:"带实际可用时间记录", historically_reconstructed:"历史重建"};
const dailyLabels = {sma_cross:"双均线", boll_bands:"布林带"};
const signalLabels = {up:"快线上穿慢线", down:"快线下穿慢线",
  below_lower:"收盘低于下轨", above_upper:"收盘高于上轨"};
const reasons = {
  no_stock_market_data:"所选股票均缺少行情",
  no_point_in_time_announcement_signals:"缺调仓当时可用的公告信号",
  no_point_in_time_sentiment_signals:"缺带可用时间戳的情绪信号",
  previous_arm_unavailable:"上一对照组缺少可比结果",
  no_additional_signal_used_at_rebalance:"调仓时没有可用的新增信号",
};
const active = new Set(["preparing","queued","running","reviewing"]);
const currentId = () => location.hash.slice(1);
const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const pct = value => `${(value * 100).toFixed(2)}%`;
const cash = value => Number(value).toLocaleString("zh-CN", {maximumFractionDigits:2});
const list = entries => `<dl>${entries.map(([k,v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>`;
let timer;
let parentId = null;
let recentJobs = [];
let redrawCharts = () => {};

async function request(url, payload) {
  const result = await fetch(url, payload === undefined ? {} : {
    method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(payload)
  });
  const data = await result.json();
  if (!result.ok) throw new Error(data.error || "请求失败");
  return data;
}

async function refreshHistory() {
  const {jobs, defaults} = await request(api);
  if (!form.elements.start.value) form.elements.start.value = defaults.start || "";
  if (!form.elements.end.value) form.elements.end.value = defaults.end || "";
  validateSetup();
  recentJobs = jobs;
  renderHistory();
}

function modeLabel(mode) {
  if (mode === "exp001_preflight") return "EXP-001 · 横截面动量";
  if (mode === "all_a_momentum") return "沪深北全 A 动量";
  if (mode === "historical_momentum") return "历史候选池动量";
  return dailyLabels[mode] || ({market_only:"纯行情", announcement_only:"行情与公告",
    sentiment_only:"行情与行业情绪", all_signals:"行情、公告与情绪（四组）"}[mode] || "历史三组对照");
}

const usesAnnouncements = mode => ["standard", "announcement_only", "all_signals"].includes(mode ?? "standard");
const usesSentiment = mode => ["standard", "sentiment_only", "all_signals"].includes(mode ?? "standard");

function selectedComparison() {
  const {comparison, use_announcements, use_sentiment} = form.elements;
  if (comparison.value !== "market_only") return comparison.value;
  if (use_announcements.checked) return use_sentiment.checked ? "all_signals" : "announcement_only";
  return use_sentiment.checked ? "sentiment_only" : "market_only";
}

function renderHistory() {
  const query = historySearch.value.trim().toLowerCase();
  const shown = recentJobs.filter(job => [job.request.stocks.join("、"), job.request.goal,
    modeLabel(job.request.comparison), statuses[job.status]].join(" ").toLowerCase().includes(query));
  historyList.innerHTML = shown.map(job => `<li><a href="#${esc(job.id)}" ${job.id === currentId() ? 'aria-current="true"' : ""}>
    <span class="history-row"><span class="history-stock">${esc(job.request.stocks.join("、"))}</span>
    <span class="rail-status" data-status="${esc(job.status)}">${esc(statuses[job.status])}</span></span>
    <div class="history-meta">${esc(modeLabel(job.request.comparison))} · ${esc(job.created_at.slice(0,16).replace("T"," "))}</div>
    </a></li>`).join("") || `<li class="small">${query ? "没有匹配的任务" : "暂无任务"}</li>`;
}

function updateComparison() {
  coveragePanel.hidden = true;
  const mode = selectedComparison();
  const daily = Object.hasOwn(dailyLabels, mode);
  const historical = mode === "historical_momentum";
  const allA = mode === "all_a_momentum";
  document.getElementById("stock-setting").hidden = allA;
  form.elements.stocks.disabled = allA;
  document.getElementById("all-a-setting").hidden = !allA;
  document.getElementById("all-a-st-setting").hidden = !allA;
  document.getElementById("all-a-cutoff-setting").hidden = !allA;
  form.elements.all_a_decision_cutoff.disabled = !allA;
  form.elements.all_a_dataset.disabled = !allA;
  form.elements.all_a_dataset.required = allA;
  document.getElementById("validation-setting").hidden = allA;
  coverageButton.textContent = allA ? "检查三市历史证据" : "检查本地行情";
  form.elements.announcement_mode.disabled = !usesAnnouncements(mode);
  form.elements.sentiment_dataset.required = ["sentiment_only", "all_signals"].includes(mode);
  form.elements.sentiment_dataset.disabled = !usesSentiment(mode);
  document.getElementById("signal-settings").hidden = daily || historical || allA;
  document.getElementById("action-setting").hidden = !historical;
  form.elements.action_dataset.disabled = !historical;
  document.getElementById("qualification-note").textContent = allA
    ? "按三市资料逐日核对名单、行情和规则。缺少证据会在报告中列出。" : historical
    ? "当前名单由历史交易日 API 回溯，尚缺当时发布版本证明。可探索；严格验证将显示证据不足。"
    : "严格检查信号的实际可用时间。正式历史验证仍依赖行情和股票池证据。";
  document.getElementById("signal-toggles").hidden = mode === "standard";
  document.getElementById("announcement-setting").hidden = !usesAnnouncements(mode);
  document.getElementById("sentiment-setting").hidden = !usesSentiment(mode);
  document.getElementById("strategy-note").textContent = allA
    ? "合格股前 20%，等权持有，每 20 个交易日调仓。" : historical
    ? "在登记的候选范围内按上一交易日历史名单重建股票池，比较 20、60、120 日。"
    : daily
    ? "仅支持一只沪市股票，按日线收盘生成信号。"
    : mode === "sentiment_only" ? "对比行情基准与行业情绪的增量，需要选择情绪数据集。"
      : mode === "market_only" ? "单股判断走势，股票池按价格动量排名。"
        : "各组共用股票、区间和撮合规则。";
  document.getElementById("stock-note").textContent = daily
    ? "输入一只沪市股票的六位代码。" : "多只股票可用逗号或空格分隔。";
  validateSetup();
}

const stockCodes = text => text.split(/[\s,，、;；]+/).filter(Boolean);

function validateSetup() {
  const {stocks, start, end, comparison} = form.elements;
  const codes = stockCodes(stocks.value);
  let error = "";
  if (codes.some(code => !/^[0-9]{6}$/.test(code))) error = "股票代码须为六位数字。";
  else if (codes.length > 30) error = "股票池最多支持 30 只股票。";
  else if (Object.hasOwn(dailyLabels, comparison.value) && codes.length > 1) error = "所选日线策略只支持一只沪市股票。";
  else if (comparison.value === "historical_momentum" && codes.length < 2) error = "历史池动量需要至少两只股票。";
  else if (new Set(codes).size !== codes.length) error = "股票代码不能重复。";
  stocks.setCustomValidity(error);
  end.setCustomValidity(start.value && end.value && start.value >= end.value ? "结束日期须晚于开始日期。" : "");
}

async function refreshDatasets() {
  const status = document.getElementById("sentiment-status");
  try {
    const datasets = await request("/api/strategy/sentiment-datasets");
    const field = form.elements.sentiment_dataset;
    const selected = field.value;
    field.replaceChildren(new Option("未选择", ""), ...datasets.map(item =>
      new Option(`${item.name} · ${dataModes[item.mode]}`, item.id)));
    if (datasets.some(item => item.id === selected)) field.value = selected;
    status.textContent = datasets.length ? "独立情绪对照须选择数据集。" : "当前没有已登记的情绪数据集。";
  } catch (exc) {
    status.textContent = exc.message;
  }
}

async function refreshActionDatasets() {
  const field = form.elements.action_dataset;
  try {
    const names = await request("/api/strategy/action-datasets");
    const selected = field.value;
    field.replaceChildren(new Option("未选择（缺资料时会阻断）", ""), ...names.map(name => new Option(name, name)));
    if (names.includes(selected)) field.value = selected;
  } catch {
    field.replaceChildren(new Option("公司行为资料读取失败", ""));
  }
}

function stageLabel(job, phase) {
  if (phase === "all_a_read") return "读取历史证据包";
  if (phase === "all_a_check") return "检查三市的历史覆盖";
  if (phase === "all_a_freeze") return "封存回测输入和版本";
  if (phase?.startsWith("all_a_quotes_")) return `准备 ${phase.slice("all_a_quotes_".length)} 日线`;
  if (job.request.comparison === "all_a_momentum" && phase === "market") return "计算动量策略与同池等权基准";
  if (job.request.comparison === "historical_momentum" && phase === "market") return "回测 20、60、120 日动量";
  if (phase === "sma") return "计算均线信号与模拟成交";
  if (phase === "boll") return "计算布林带信号与模拟成交";
  if (["market_only", "announcement_only", "all_signals"].includes(job.request.comparison)) {
    return arms[phase] || (phase === "plan" ? "准备研究规则" : phase === "review" ? "整理回测结果" : stages[phase]) || phase;
  }
  if (job.request.comparison === "sentiment_only") {
    if (phase === "market") return "第 1 / 2 组 · 只看行情";
    if (phase === "market_sentiment") return "第 2 / 2 组 · 行情加行业情绪";
  }
  return stages[phase] || phase;
}

function errorAt(target, value) {
  target.textContent = value;
  target.hidden = !value;
}

const coverageButton = document.getElementById("check-quote-coverage");
const coveragePanel = document.getElementById("quote-coverage");
const quoteScope = () => {
  const {stocks, start, end} = form.elements;
  if (selectedComparison() === "all_a_momentum") return {stocks:[], start:start.value, end:end.value,
    comparison:selectedComparison(), all_a_dataset:form.elements.all_a_dataset.value,
    all_a_exclude_st:form.elements.all_a_exclude_st.checked,
    all_a_decision_cutoff:form.elements.all_a_decision_cutoff.value};
  return {stocks:stockCodes(stocks.value), start:start.value, end:end.value, comparison:selectedComparison()};
};

function renderAllACoverage(result) {
  const issues = result.issues ?? [];
  const issueNames = {
    calendar_uncovered:"日历缺失", calendar_alignment_unverified:"三市日历未对齐",
    calendar_availability_unverified:"日历发布时间待核", insufficient_sessions:"交易日不足",
    full_universe_coverage_unverified:"全市场成员尚未核验", roster_unavailable:"当日名单缺失或晚于截止",
    trading_status_unverified:"交易状态待核", valuation_quote_unverified:"估值行情待核",
    warmup_quote_unverified:"预热行情待核", corporate_actions_uncovered:"公司行为覆盖待核",
    quote_status_conflict:"行情与状态冲突", quote_source_conflict:"行情来源冲突",
    quote_provider_mapping_unavailable:"行情代码映射待核", quote_capture_unverified:"行情采集凭据待核",
    quote_download_segment_failed:"行情分段下载失败", quote_download_failed:"行情下载失败",
    ledger_or_corporate_action_unusable:"账本或公司行为证据不可用", no_eligible_decisions:"无合格调仓"
  };
  const counts = result.issue_counts ?? Object.fromEntries([...new Set(issues.map(row => row.check))]
    .map(check => [check, issues.filter(row => row.check === check).length]));
  const markets = Object.entries(result.markets ?? {});
  const names = {SSE:"沪市", SZSE:"深市", BSE:"北交所"};
  const source = (url, label) => {
    try {
      const parsed = new URL(url);
      return parsed.protocol === "https:" && !parsed.username && !parsed.password
        ? `<a href="${esc(parsed.href)}" target="_blank" rel="noopener noreferrer">${label}</a>` : "";
    } catch {
      return "";
    }
  };
  return `<p>${result.status === "ready" ? "历史预检通过" : "回测资料待补齐"}${result.scope === "sample" ? " · 样本数据" : ""}</p>
    ${markets.length ? `<div class="table-wrap"><table aria-label="三市历史覆盖"><thead><tr>
    <th>市场</th><th>日历</th><th>按时可得名单</th><th>证券资料</th><th>来源</th></tr></thead><tbody>
    ${markets.map(([market, row]) => `<tr><th scope="row">${esc(names[market] ?? market)}</th>
      <td>${row.calendar_covers_range ? "区间已覆盖" : "区间未覆盖"}<br>预热 ${esc(row.warmup_sessions)} 日</td>
      <td>${esc(row.timely_rosters)} / ${esc(row.expected_sessions)} 日
      ${row.missing_roster_sessions.length ? `<details><summary>缺失日期</summary><p>${esc(row.missing_roster_sessions.join("、"))}</p></details>` : ""}</td>
      <td>${esc(row.securities)} 只 · 行情 ${esc(row.securities_with_quotes)} · 开盘 ${esc(row.securities_with_openings)}
      <br>状态 ${esc(row.securities_with_status)} · 公司行为 ${esc(row.securities_with_action_coverage)}</td>
      <td>${[source(row.calendar_source, "日历"), source(row.review_source, "名单核验")].filter(Boolean).join(" · ") || "待核验"}</td>
    </tr>`).join("")}</tbody></table></div>` : ""}
    ${Object.keys(counts).length ? `<details><summary>数据问题 ${Object.values(counts).reduce((a, b) => a + b, 0)} 项</summary>
    <p>${esc(Object.entries(counts).map(([check, count]) => `${issueNames[check] ?? check} ${count}`).join(" · "))}</p>
    <ul>${issues.slice(0, 30).map(item => `<li>${esc([item.date, item.market, item.security, issueNames[item.check] ?? item.check, item.reason].filter(Boolean).join(" · "))}</li>`).join("")}</ul>
    </details>` : ""}
    ${result.frozen ? `<details><summary>冻结版本</summary><p class="small task-goal">${esc(result.frozen.engine)} · SHA-256 ${esc(result.frozen.sha256)}</p></details>` : ""}`;
}

async function refreshAllADatasets() {
  const select = form.elements.all_a_dataset;
  try {
    const names = await request("/api/strategy/all-a-datasets");
    if (names.length) select.replaceChildren(new Option("选择历史证据包", ""), ...names.map(name => new Option(name, name)));
  } catch (error) {
    select.replaceChildren(new Option(error.message, ""));
  }
}

function renderQuoteCoverage(result) {
  const stocks = Object.entries(result.stocks);
  const rows = result.market ? [["上证指数", result.market], ...stocks] : stocks;
  const status = {ready:"本地行情齐全", partial:"部分股票行情有缺口", blocked:"现有本地行情不足以运行"};
  const total = result.research_sessions + result.warmup_sessions;
  return `<p><strong>${esc(status[result.status])}</strong>
    · 回测期 ${result.research_sessions} 个交易日 · 预热期 ${result.warmup_sessions} 个交易日</p>
    <p class="small">本次只查本地缓存。建任务时仍可尝试补齐行情。</p>
    <ul>${rows.map(([label, row]) => `<li>${esc(label)} · ${row.available}/${total} 日有行情
      ${row.missing_dates.length ? `<details><summary>缺少 ${row.missing_dates.length} 日${row.conflict_dates.length
        ? `，其中来源冲突 ${row.conflict_dates.length} 日` : ""}</summary>
        <p>${esc(row.missing_dates.join("、"))}</p>
        ${row.confirmed_suspensions?.length ? `<p>已确认停牌 · ${esc(row.confirmed_suspensions.join("、"))}</p>` : ""}
        ${row.conflict_dates.length ? `<p>来源冲突 · ${esc(row.conflict_dates.join("、"))}</p>` : ""}</details>` : ""}</li>`
    ).join("")}</ul>`;
}

coverageButton.addEventListener("click", async () => {
  validateSetup();
  const allA = selectedComparison() === "all_a_momentum";
  const fields = allA ? ["all_a_dataset", "all_a_decision_cutoff", "start", "end"] : ["stocks", "start", "end"];
  if (fields.some(name => !form.elements[name].reportValidity())) return;
  const scope = quoteScope();
  const key = JSON.stringify(scope);
  coverageButton.disabled = true;
  coveragePanel.hidden = false;
  coveragePanel.textContent = allA ? "正在检查三市本地历史资料…" : "正在读取本地行情…";
  try {
    const result = await request(`/api/strategy/${allA ? "all-a-coverage" : "quote-coverage"}`, scope);
    if (JSON.stringify(quoteScope()) === key) coveragePanel.innerHTML = allA ? renderAllACoverage(result) : renderQuoteCoverage(result);
  } catch (exc) {
    if (JSON.stringify(quoteScope()) === key) coveragePanel.textContent = exc.message;
  } finally {
    coverageButton.disabled = false;
  }
});

form.addEventListener("submit", async event => {
  event.preventDefault();
  const values = new FormData(form);
  const button = form.querySelector('button[type="submit"]');
  const error = document.getElementById("create-error");
  button.disabled = true;
  errorAt(error, "");
  try {
    const job = await request(api, {
      stocks:stockCodes(values.get("stocks") || ""), goal:values.get("goal"),
      start:values.get("start"), end:values.get("end"), initial_cash:Number(values.get("initial_cash")),
      parent_id:parentId, announcement_mode:values.get("announcement_mode") || "recorded_in_time",
      comparison:selectedComparison(), sentiment_dataset:values.get("sentiment_dataset") || null,
      failure_condition:values.get("failure_condition"),
      validation_mode:selectedComparison() === "all_a_momentum" ? "strict" : values.get("validation_mode"),
      action_dataset:values.get("action_dataset") || null,
      all_a_dataset:values.get("all_a_dataset") || null,
      all_a_exclude_st:form.elements.all_a_exclude_st.checked,
      all_a_decision_cutoff:values.get("all_a_decision_cutoff") || "15:00"
    });
    parentId = null;
    location.hash = job.id;
  } catch (exc) {
    errorAt(error, exc.message);
  } finally {
    button.disabled = false;
  }
});

function strategyRules(rules) {
  return list([
    ["回看周期", `${rules.lookback} 个交易日`], ["目标持股数", rules.top_n],
    ["大盘过滤", rules.use_market_gate ? "开启" : "关闭"],
    ["公告权重", rules.announcement_weight], ["情绪权重", rules.sentiment_weight]
  ]);
}

function replayEvidence(job, report) {
  if (job.coverage?.announcement_mode !== "historically_reconstructed") return "";
  const replay = job.coverage.announcements;
  const uses = report?.arms.announcement?.decisions || [];
  const applied = new Set(uses.flatMap(decision => decision.applied_signal_ids));
  const exclusions = {
    missing_minute_timestamp:"缺分钟级公开时间", revised_document:"修订版公告",
    unverified_document:"缺原文或指纹", outside_weekly_execution_window:"未进入有效调仓窗口",
    model_call_limit:"超出本轮重建数量", model_unavailable:"模型调用未完成",
    document_or_evidence_invalid:"原文下载或引文校验失败", duplicate_document:"重复原文"
  };
  const excludedCounts = {};
  for (const event of replay.excluded) excludedCounts[event.reason] = (excludedCounts[event.reason] || 0) + 1;
  const providers = Object.entries(replay.provider_lookup || {});
  return `<section><h2>公告信号 · 历史重放</h2>
    <p>检查 ${replay.source_events} 条公告，重建 ${replay.eligible_signals} 条信号。按公开后 ${replay.simulated_latency_minutes} 分钟模拟可用，预测窗口为公告后 ${replay.forecast_horizon_sessions} 个交易日。</p>
    ${report ? `<p>实际进入公告组评分的重建信号 ${applied.size} 条，涉及 ${uses.filter(decision => decision.applied_signal_ids.length).length} 次调仓。</p>` : ""}
    <p class="small">这些信号由今天的模型重建，仍可能受到事后知识影响，结论仅用于历史研究。</p>
    ${providers.length ? `<p>东方财富检索 ${providers.map(([code, check]) => `${esc(code)} · ${check.candidates} 条候选${check.status === "search_failed" ? "（查询有中断）" : ""}`).join("，")}</p>` : ""}
    ${replay.excluded.length ? `<p class="small">未纳入：${Object.entries(excludedCounts)
      .map(([reason,count]) => `${exclusions[reason] || esc(reason)} ${count} 条`).join("、")}</p>` : ""}
    ${replay.audit.length ? `<details><summary>公开时间、模拟可用时间与公告证据</summary>
    <div class="table-wrap"><table><thead><tr><th>股票</th><th>公开时间</th><th>模拟可用时间</th><th>方向与原文</th></tr></thead>
    <tbody>${replay.audit.map(item => `<tr><td>${esc(item.stock_code)}</td><td>${esc(item.published_at)}</td><td>${esc(item.simulated_available_at)}</td>
      <td>${({up:"涨",flat:"平",down:"跌"})[item.direction]} · <a href="${report?.announcement_archive
        ? `${api}/${job.id}/announcements/${encodeURIComponent(item.pdf_sha256)}.pdf`
        : `/api/events/${encodeURIComponent(item.event_id)}/original`}" target="_blank" rel="noopener">原文</a><p>${esc(item.quote)}</p></td></tr>`).join("")}</tbody></table></div>
    </details>` : ""}</section>`;
}

function execution(job, data, {daily = false} = {}) {
  const rate = value => `${Number((value * 100).toPrecision(10))}%`;
  return `<details open><summary>程序固定执行口径</summary>${list([
    ["调仓", `${data.schedule} ${data.decision_time}（${data.timezone}）；${data.execution}`],
    ["仓位", `${data.position_sizing}，每手 ${data.lot_size} 股`],
    ...(!daily ? [
    ["单股门槛", data.positive_score_required ? "得分高于 0 才持仓" : "多股按得分排名"],
    ["大盘过滤阈值", `启用时，上证指数同期涨幅低于 ${rate(data.market_gate_min_return)} 则目标空仓`],
    ["信号窗口", `首轮回看 ${data.first_signal_lookback_days} 个自然日，随后取上次决策以来可用的信号`],
    ["信号加权", "行情分加上权重 × 附加信号分。公告分为上涨概率减下跌概率，缺概率按涨平跌记 1、0、−1；情绪取输入分数"]
    ] : []),
    ["滑点", `单边 ${rate(data.slippage.rate)}，买入上调、卖出下调`],
    ["佣金", `双向 ${rate(data.commission.rate)}，单笔最低 ${data.commission.min_cny} 元`],
    ["过户费", `双向，${data.transfer_fee.effective_from} 起 ${rate(data.transfer_fee.after)}，此前 ${rate(data.transfer_fee.before)}`],
    ["印花税", `卖出单边，${data.stamp_duty.effective_from} 起 ${rate(data.stamp_duty.after)}，此前 ${rate(data.stamp_duty.before)}`],
    ["模拟涨跌停", Object.entries(data.price_limits).map(([code,limit]) => `${code} ${rate(limit)}`).join("、")],
    ...(data.price_limit_rule ? [["历史涨跌停口径", data.price_limit_rule]] : []),
    ["成交与估值", "缺开盘价或前收参考价时拦截。开盘涨停拦截买入、跌停拦截卖出。按可用现金和费用缩量。日线不复权，末日按收盘估值。"],
    ["交易日历", job.coverage?.calendar_version]
  ])}</details>`;
}

function evidence(job) {
  const rows = Object.entries(job.evidence || {}).flatMap(([code, events]) => events.map(row => {
    const id = encodeURIComponent(row.event_id);
    return `<tr><td>${esc(code)}</td><td>${esc(row.publish_date)}</td>
      <td>${row.predictions} 条分析</td><td><a href="/#/event/${id}" target="_blank" rel="noopener">事件和证据</a> ·
      <a href="/api/events/${id}/original" target="_blank" rel="noopener">原文</a></td></tr>`;
  }));
  return `<section><h2>数据库复核</h2>${rows.length ? `<p class="small">每只股票最多显示近期 8 条区间内公告。分析记录供复核，回测按可用时间筛选。</p>
    <div class="table-wrap"><table><thead><tr><th>股票</th><th>发布日期</th><th>已存分析</th><th>来源</th></tr></thead><tbody>${rows.join("")}</tbody></table></div>`
    : '<p class="small">区间内没有匹配的公告记录。</p>'}</section>`;
}

function reviewForm(job) {
  const rules = job.copied_rules || job.proposed_plan.rules;
  return `<section><h2>审核研究计划</h2><p>${esc(job.proposed_plan.hypothesis)}</p>
    <details><summary>查看研究原案</summary>${strategyRules(job.proposed_plan.rules)}</details>
    ${job.copied_rules ? '<p class="small">表单预填了上一轮确认的参数。</p>' : ""}
    ${execution(job, job.execution)}
    <form id="approval">
      <div class="fields">
        <label>回看交易日<select name="lookback">${[5,10,20].map(n => `<option ${n === rules.lookback ? "selected" : ""}>${n}</option>`).join("")}</select></label>
        <label>目标持股数<input type="number" required name="top_n" value="${rules.top_n}" min="1" max="${Math.min(5,job.request.stocks.length)}"></label>
        ${!usesAnnouncements(job.request.comparison)
          ? `<input type="hidden" name="announcement_weight" value="${rules.announcement_weight}">`
          : `<label>公告权重<input type="number" required name="announcement_weight" step="any" max="0.05" min="0" value="${rules.announcement_weight}"></label>`}
        ${usesSentiment(job.request.comparison)
          ? `<label>情绪权重<input type="number" required name="sentiment_weight" step="any" max="0.05" min="0" value="${rules.sentiment_weight}"></label>`
          : `<input type="hidden" name="sentiment_weight" value="${rules.sentiment_weight}">`}
      </div>
      <label style="display:block"><input type="checkbox" name="use_market_gate" ${rules.use_market_gate ? "checked" : ""}> 启用大盘过滤</label>
      <button type="submit" class="primary">确认参数并开始回测</button>
      <p id="approval-error" class="error" role="alert" hidden></p>
    </form></section>`;
}

function historicalApproval(job) {
  const rules = job.copied_rules || job.proposed_plan.rules;
  return `<section data-review-section="rules"><h2>核对历史池动量计划</h2>
    <p>使用上一交易日的证券名单，在登记候选范围内动态排名。三组回看 20、60、120 个交易日。</p>
    <form id="approval"><div class="fields historical-fields">
      <label>目标持股数<input name="top_n" type="number" min="1" max="${Math.min(5,job.request.stocks.length)}" value="${rules.top_n}" required></label>
      <label>最短上市日数（自然日）<input name="minimum_listing_days" type="number" min="0" max="3650" value="${rules.minimum_listing_days}" required></label>
      <label>板块<select name="board_filter">${[["all","沪市主板与科创板"],["main","沪市主板"],["star","科创板"]].map(([code,label]) => `<option value="${code}" ${code === rules.board_filter ? "selected" : ""}>${label}</option>`).join("")}</select></label>
      <label>分红税口径<select name="tax_policy"><option value="individual_cash_dividend" ${rules.tax_policy !== "gross" ? "selected" : ""}>个人现金分红税模拟</option><option value="gross" ${rules.tax_policy === "gross" ? "selected" : ""}>税前分红（探索口径）</option></select></label>
    </div><div class="historical-filters">
      <label><input name="exclude_st" type="checkbox" ${rules.exclude_st ? "checked" : ""}> 排除历史风险警示股</label>
      <label><input name="use_market_gate" type="checkbox" ${rules.use_market_gate ? "checked" : ""}> 启用大盘过滤</label>
    </div><button type="submit" class="primary">确认参数并运行</button>
    <p id="approval-error" class="error" role="alert" hidden></p></form></section>`;
}

function historicalResults(job, report) {
  const outcome = report.historical_momentum;
  const rows = Object.entries(outcome.arms || {});
  const pool = Object.values(outcome.historical_pool || {});
  const issues = outcome.issues || [];
  const resultLabels = {complete:"已完成", provisional:"估值待核", failed:"失败", blocked:"已阻断"};
  return `<section data-review-section="performance"><h2>历史股票池回测</h2>
    <p>${outcome.status === "data_blocked" ? "数据不足，研究已阻断" :
      outcome.pool_qualification === "reviewed_historical_roster_restricted_scope"
        ? "历史名单经复核 · 研究范围为登记的候选证券" : "探索结果 · 历史版本及候选范围仍待核验"}</p>
    ${outcome.pool_qualification === "restricted_scope_day_scoped_reconstruction" ? '<p class="small">名单采用历史交易日日末可用性假设，当前仅支持探索。缺少当时已经公开的证据时，严格验证会阻断。</p>' : ""}
    ${issues.length ? `<details open><summary>数据与资格问题（${issues.length}）</summary><pre>${esc(JSON.stringify(issues,null,2))}</pre></details>` : ""}
    ${rows.length ? `<div class="table-wrap"><table><thead><tr><th>回看</th><th>状态</th><th>净收益/暂估</th><th>最大回撤</th><th>相对基准</th></tr></thead><tbody>
      ${rows.map(([period,row]) => `<tr><td>${esc(period)} 日</td><td>${esc(resultLabels[row.status] || row.status)}${row.tax?.policy === "gross" ? " · 税前分红" : row.tax ? " · 现金分红税模拟" : ""}
        ${row.tax?.limitations?.length ? '<p class="small">部分公司行为税务待核</p>' : ""}</td><td>${row.metrics ? `${row.unresolved_exit ? "含未结算暂估 " : ""}${pct(row.metrics.net_return)}` : "—"}
        ${row.unresolved_exit && row.metrics?.net_return_excluding_unsettled != null ? `<p class="small">剔除未结算估值 ${pct(row.metrics.net_return_excluding_unsettled)}</p>` : ""}</td>
        <td>${row.metrics?.risk_by_valuation ? `<strong>${pct(row.metrics.risk_by_valuation.excluding_unsettled.max_drawdown)}</strong><p class="small">剔除未结算估值</p><p class="small">含暂估 ${pct(row.metrics.risk_by_valuation.including_unsettled.max_drawdown)}</p>`
          : row.metrics ? `${pct(row.metrics.max_drawdown)} <p class="small">旧版含暂估口径</p>` : "—"}</td>
        <td>${row.metrics?.excess_vs_pool != null ? pct(row.metrics.excess_vs_pool) : "待核"}</td></tr>`).join("")}</tbody></table></div>` : ""}
    <p><a href="${api}/${job.id}/report" download>下载完整报告</a></p></section>
    <section data-review-section="trades"><h2>股票池、订单和退出依据</h2>
    <details><summary>历史名单（${pool.length} 个日期）</summary><div class="table-wrap"><table><thead><tr><th>决策日期</th><th>名单日期</th><th>候选</th><th>来源状态</th></tr></thead><tbody>
    ${pool.map(row => `<tr><td>${esc(row.date)}</td><td>${esc(row.roster_date)}</td><td>${esc(row.eligible.join("、"))}
      ${Object.keys(row.excluded || {}).length ? `<p class="small">未入池：${esc(Object.keys(row.excluded).join("、"))}</p>` : ""}</td>
      <td>${esc(row.source_status)}${row.source_sha256 ? `<p class="small" title="${esc(row.source_sha256)}">${esc(row.source_sha256.slice(0,12))}</p>` : ""}</td></tr>`).join("")}
    </tbody></table></div></details>
    ${rows.map(([period,row]) => `<details><summary>${esc(period)} 日 · 决策与账本</summary><pre>${esc(JSON.stringify({
      decisions:row.decisions,orders:row.orders,retirement:row.retirement_records,unresolved_exit:row.unresolved_exit,tax:row.tax,
      unsettled_positions:row.equity?.at(-1)?.unsettled_positions,
      risk_by_valuation:row.metrics?.risk_by_valuation
    },null,2))}</pre></details>`).join("")}</section>`;
}

function gaps(report) {
  const sessions = report.frozen_inputs.days;
  function ranges(missing) {
    const groups = [];
    const missingSet = new Set(missing);
    let start = null, end = null;
    for (const day of sessions) {
      if (missingSet.has(day)) {
        start ||= day;
        end = day;
      } else if (start) {
        groups.push(start === end ? start : `${start} 至 ${end}`);
        start = null;
      }
    }
    if (start) groups.push(start === end ? start : `${start} 至 ${end}`);
    return groups.join("、");
  }
  const rows = Object.entries(report.coverage.stocks).filter(([,info]) => info.missing_dates.length);
  return `<section data-review-section="gaps"><h2>行情缺口</h2>${rows.length ? `<p class="small">缺口包括指标预热期，可能影响各组的选股或模拟成交。各组能否比较见上方结果。</p>
    <div class="table-wrap"><table><thead><tr><th>股票</th><th>缺少交易日</th><th>缺失区间</th></tr></thead><tbody>${rows.map(([code,info]) =>
      `<tr><td>${esc(code)}</td><td>${info.missing_dates.length}</td><td>${esc(ranges(info.missing_dates))}
        ${info.conflict_dates?.length ? `<p class="small">行情来源冲突 · ${esc(ranges(info.conflict_dates))}</p>` : ""}
        ${info.confirmed_suspensions?.length ? `<p class="small">已确认停牌 · ${esc(ranges(info.confirmed_suspensions))}</p>` : ""}
        ${info.download_error ? `<p class="small">${esc(info.download_error)}</p>` : ""}</td></tr>`).join("")}</tbody></table></div>`
    : '<p>所选股票在本次读取区间内无行情缺口。</p>'}</section>`;
}

function strategyCard(report) {
  const rules = report.plan.rules;
  const settings = report.execution_parameters;
  const threshold = pct(settings.market_gate_min_return);
  const selection = settings.positive_score_required
    ? "单股得分必须大于 0 才入选。"
    : `按得分从高到低选前 ${rules.top_n} 只，同分按股票代码排序。`;
  const filtered = rules.use_market_gate
    ? `上证指数近 ${rules.lookback} 个交易日收益低于 ${threshold} 时，目标为全部空仓。`
    : "本轮大盘过滤关闭。";
  return `<section data-review-section="rules"><h2>本轮实际执行的策略</h2>
    <p>周度动量调仓。每周最后一个交易日收盘计算，下一交易日开盘模拟执行。</p>
    ${list([
      ["计算得分", `个股近 ${rules.lookback} 个交易日收盘价涨跌幅。附加组会按已确认的权重加入当时可用的公告或情绪信号。`],
      ["买入或加仓", `${selection} 以组合净值按 ${rules.top_n} 份分配目标资金，按决策日收盘价和每手 ${settings.lot_size} 股向下取整。目标高于现有持仓时买入差额。`],
      ["卖出或减仓", `${filtered} 个股落选时卖出，仍入选但目标持仓减少时卖出差额。`],
      ["固定止盈止损", "本轮未设置按持仓涨跌幅触发的止盈止损。"]
    ])}</section>`;
}

function orderTrigger(report, decision, order, previous) {
  if (!decision) return ["缺少对应的决策记录", ""];
  if (Object.hasOwn(dailyLabels, report.comparison)) {
    return [signalLabels[decision.signal],
            `决策 ${decision.as_of.slice(0, 10)} · 原持仓 ${previous} 股`];
  }
  const settings = report.execution_parameters;
  const target = decision.targets[order.code] ?? 0;
  const score = decision.scores[order.code];
  let reason;
  if (marketGateTriggered(report, decision)) {
    reason = `大盘过滤触发 · 上证指数同期 ${decisionPct(decision.index_return)}，低于 ${pct(settings.market_gate_min_return)}`;
  } else if (target > 0) {
    reason = order.side === "buy" ? (previous > 0 ? "入选并加仓" : "入选并建仓") : "继续入选，目标仓位减少";
  } else if (Object.hasOwn(decision.targets, order.code)) {
    reason = "入选，资金取整后的目标不足一手";
  } else if (score == null) {
    reason = "本次缺少可计算得分的个股行情";
  } else {
    reason = settings.positive_score_required && score <= 0 ? "单股得分未过 0" : "得分排名落选";
  }
  const context = [`决策 ${decision.as_of.slice(0, 10)}`, `持仓 ${previous} → 目标 ${target} 股`];
  if (score != null) context.push(`得分 ${decisionPct(score)}`);
  return [reason, context.join(" · ")];
}

function decisionPct(value) {
  if (value == null) return "—";
  return value !== 0 && Math.abs(value) < 0.00005 ? `${Number((value * 100).toPrecision(4))}%` : pct(value);
}

function marketGateTriggered(report, decision) {
  return report.plan.rules.use_market_gate && decision.index_return != null &&
    decision.index_return < report.execution_parameters.market_gate_min_return;
}

function applyFill(holdings, order) {
  if (order.status !== "simulated_fill") return;
  const previous = holdings.get(order.code) || 0;
  const quantity = previous + (order.side === "buy" ? order.quantity : -order.quantity);
  if (quantity) holdings.set(order.code, quantity);
  else holdings.delete(order.code);
}

const orderBlocks = {limit_up:"开盘涨停", limit_down:"开盘跌停",
                     missing_open_or_previous_close:"缺开盘价或昨收", insufficient_cash:"可用现金不足"};

function weeklyDecisionTable(report, arm) {
  if (!arm.decisions.length) return "";
  const ordersByDate = new Map();
  for (const order of arm.orders) {
    if (!ordersByDate.has(order.date)) ordersByDate.set(order.date, []);
    ordersByDate.get(order.date).push(order);
  }
  const holdings = new Map();
  const positions = entries => entries.filter(([,shares]) => shares > 0)
    .map(([code, shares]) => `${esc(code)} × ${esc(shares)} 股`).join("<br>") || "空仓";
  const rows = arm.decisions.map(decision => {
    const orders = ordersByDate.get(decision.execution_date) || [];
    const fills = orders.filter(order => order.status === "simulated_fill");
    const reduced = fills.filter(order => order.quantity < order.requested).length;
    const blocked = orders.length - fills.length;
    const blockedReasons = [...new Set(orders.filter(order => order.status === "blocked").map(order =>
      orderBlocks[order.reason] || order.reason))].join("、");
    const before = positions([...holdings]);
    for (const order of fills) applyFill(holdings, order);
    const targets = Object.entries(decision.targets);
    const scores = Object.entries(decision.scores).sort(([leftCode, left], [rightCode, right]) =>
      right - left || leftCode.localeCompare(rightCode));
    let action = `成交 ${fills.length} 笔`;
    if (blocked) action += ` · 拦截 ${blocked} 笔`;
    if (reduced) action += ` · 缩量 ${reduced} 笔`;
    if (!orders.length) action = holdings.size ? "继续持仓 · 无订单" : "维持空仓 · 无订单";
    let selection = "";
    if (decision.status === "skipped") selection = `持仓缺少用于打分的行情 · ${esc(decision.missing_held_codes.join("、"))}`;
    else if (marketGateTriggered(report, decision)) selection = "大盘过滤触发";
    else if (!scores.length) selection = "缺少用于打分的个股行情";
    else if (!targets.length) selection = "无股票满足入选条件";
    else if (targets.every(([,shares]) => shares === 0)) selection = "目标资金不足一手";
    const signals = decision.applied_signal_ids || [];
    const missing = decision.missing_rank_codes || [];
    return `<tr><td>${esc(decision.as_of.slice(0, 10))}</td><td>${decisionPct(decision.index_return)}</td>
      <td>${scores.map(([code, score]) => `${esc(code)} ${decisionPct(score)}`).join("<br>") || "—"}
        ${missing.length ? `<div class="small">缺排名行情 · ${esc(missing.join("、"))}</div>` : ""}
        ${signals.length ? `<details><summary>信号 ${signals.length} 条</summary>${signals.map(esc).join("<br>")}</details>` : ""}</td>
      <td>${before}</td><td>${positions(targets)}${selection ? `<div class="small">${selection}</div>` : ""}</td>
      <td>${esc(decision.execution_date)}<br>${action}${blockedReasons ? `<div class="small">${esc(blockedReasons)}</div>` : ""}</td><td>${positions([...holdings])}</td></tr>`;
  });
  return `<details><summary>每周决策回放（${rows.length} 周）</summary><div class="table-wrap">
    <table aria-label="每周决策回放"><thead><tr><th>决策日</th><th>上证同期收益</th><th>个股得分</th>
    <th>调仓前持仓</th><th>目标持仓</th><th>执行日与结果</th><th>执行后持仓</th></tr></thead>
    <tbody>${rows.join("")}</tbody></table></div></details>`;
}

function orderTable(report, arm) {
  if (!arm.orders.length) return '<p class="small">本组没有订单。</p>';
  const decisions = new Map(arm.decisions.map(decision => [decision.execution_date, decision]));
  const holdings = new Map();
  const rows = arm.orders.map(order => {
    const previous = holdings.get(order.code) || 0;
    const [trigger, context] = orderTrigger(report, decisions.get(order.date), order, previous);
    applyFill(holdings, order);
    const outcome = order.price?.toFixed(3) ?? (orderBlocks[order.reason] || order.reason);
    const partial = order.status === "simulated_fill" && order.quantity < order.requested;
    return `<tr><td>${esc(order.date)}</td><td>${esc(order.code)}</td><td>${order.side === "buy" ? "买" : "卖"}</td>
      <td>${esc(trigger)}${context ? `<div class="small">${esc(context)}</div>` : ""}</td>
      <td>${order.quantity ?? "—"}</td><td>${esc(outcome)}${partial ? `<div class="small">申请 ${order.requested} 股，按可用资金和费用缩量</div>` : ""}</td></tr>`;
  });
  return `<div class="table-wrap"><table><thead><tr><th>日期</th><th>股票</th><th>方向</th><th>触发依据</th>
    <th>模拟股数</th><th>成交价或拦截原因</th></tr></thead><tbody>${rows.join("")}</tbody></table></div>`;
}

function dailyRulesText(mode, rules) {
  return list(mode === "boll_bands" ? [
    ["区间", `${rules.period} 日均线为中轨，上下轨为中轨加减 ${rules.deviations} 倍收盘价标准差。`],
    ["买入", `空仓且收盘价低于下轨，按可用现金的 ${pct(rules.cash_fraction)} 估算股数并向下取整手。`],
    ["卖出", "持仓且收盘价高于上轨，尝试全部卖出。"],
    ["执行", "下一交易日开盘模拟。受阻的订单当次失效，之后按新的收盘信号判断。"]
  ] : [
    ["买入", `${rules.fast} 日均线上穿 ${rules.slow} 日均线且空仓，使用可用现金的 ${pct(rules.cash_fraction)} 估算股数后按整手买入。`],
    ["卖出", `${rules.fast} 日均线下穿 ${rules.slow} 日均线且持仓，尝试全部卖出。`],
    ["执行", "收盘判断，下一交易日开盘模拟成交。受阻订单当次失效，等待下一次交叉。"]
  ]);
}

function dailyApproval(job) {
  const mode = job.request.comparison;
  const rules = job.copied_rules || job.proposed_plan.rules;
  return `<section><h2>审核${dailyLabels[mode]}参数</h2>${dailyRulesText(mode, rules)}
    <form id="approval"><div class="fields">
    ${mode === "boll_bands" ? `
    <label>布林带交易日<input name="period" type="number" min="3" max="120" value="${rules.period}" required></label>
    <label>标准差倍数<input name="deviations" type="number" step="any" min="0.5" max="5" value="${rules.deviations}" required></label>` : `
    <label>快线交易日<input name="fast" type="number" min="2" max="119" value="${rules.fast}" required></label>
    <label>慢线交易日<input name="slow" type="number" min="3" max="120" value="${rules.slow}" required></label>`}
    <label>买入动用现金（%）<input name="cash_pct" type="number" min="0.01" max="100" step="any" value="${Number((rules.cash_fraction * 100).toPrecision(12))}" required></label>
    </div><button type="submit" class="primary">确认参数并开始回测</button>
    <p id="approval-error" class="error" role="alert" hidden></p></form></section>`;
}

function dailyResults(job, report) {
  const mode = report.comparison;
  const boll = mode === "boll_bands";
  const armKey = boll ? "boll" : "sma";
  const name = dailyLabels[mode];
  const arm = report.arms[armKey];
  const fields = {fast:"快线交易日", slow:"慢线交易日", period:"窗口交易日",
                  deviations:"标准差倍数", cash_fraction:"买入动用现金比例"};
  const changes = Object.entries(report.parameter_changes || {});
  const actions = {submitted:"生成订单", position:"当前仓位无需交易", size_below_lot:"资金不足一手",
                   end_of_period:"回测区间内无下一交易日"};
  const signals = arm.decisions?.map(row => `<tr><td>${esc(row.as_of.slice(0, 10))}</td>
    <td>${esc(signalLabels[row.signal])}</td>
    ${boll ? `<td>${row.close.toFixed(3)}</td><td>${row.lower.toFixed(3)}</td><td>${row.upper.toFixed(3)}</td>`
      : `<td>${row.fast_average.toFixed(3)}</td><td>${row.slow_average.toFixed(3)}</td>`}
    <td>${esc(actions[row.action])}</td></tr>`).join("");
  return `<section data-review-section="rules"><h2>本轮实际执行的${name}策略</h2>${dailyRulesText(mode, report.plan.rules)}</section>
    <section data-review-section="performance"><h2>回测结果</h2>
    ${arm.metrics ? `${metricsGrid(arm.metrics)}
      <p class="small">可判定信号 ${arm.observed_sessions} 个交易日 · 拦截 ${arm.metrics.blocked_orders} 笔</p>
      <canvas data-arm="${armKey}" role="img" aria-label="${name}净值曲线"></canvas>
      <div data-review-section="trades">${signals ? `<details><summary>${boll ? "布林带触发记录" : "均线交叉记录"}（${arm.decisions.length} 次）</summary>
        <div class="table-wrap"><table><thead><tr><th>信号日</th><th>触发条件</th>
        ${boll ? "<th>收盘价</th><th>下轨</th><th>上轨</th>" : "<th>快线</th><th>慢线</th>"}<th>处理</th></tr></thead>
        <tbody>${signals}</tbody></table></div></details>` : "<p>本轮没有触发信号。</p>"}
      ${orderTable(report, arm)}</div>
      ${arm.equity.some(row => row.stale_mark) ? "<p>持仓日缺行情时，暂用最近有效收盘价估值。</p>" : ""}`
      : `<p>无法运行 · ${esc(arm.reason)}</p>`}
    <p><a href="${api}/${job.id}/report" download="strategy-${job.id}.json">下载完整报告</a></p></section>
    <section data-review-section="parameters"><h2>参数留痕</h2>
    ${changes.length ? list(changes.map(([key, values]) => [fields[key] || key,
      key === "cash_fraction" ? `${pct(values.proposed)} → ${pct(values.approved)}` : `${values.proposed} → ${values.approved}`]))
      : '<p class="small">本轮无参数修改记录。</p>'}
    ${report.execution_parameters ? execution(job, report.execution_parameters, {daily:true}) : ""}
    <button id="copy-job" type="button">复制为新实验</button></section>${gaps(report)}`;
}

function metricsGrid(metrics) {
  if (!metrics) return "";
  const tone = metrics.net_return < 0 ? "negative" : metrics.net_return > 0 ? "positive" : "";
  const values = [["扣费后收益", pct(metrics.net_return), tone], ["最大回撤", pct(metrics.max_drawdown)],
    ["模拟成交", `${metrics.simulated_fills} 笔`], ["交易费用", `${cash(metrics.fees)} 元`]];
  return `<div class="metrics-grid">${values.map(([label, value, color]) =>
    `<div class="metric"><span>${label}</span><strong class="${color || ""}">${esc(value)}</strong></div>`).join("")}</div>`;
}

function performanceAttribution(attribution) {
  if (!attribution) return "";
  const {buy_and_hold: pool, index, arms: accounts} = attribution;
  const poolQuotes = Object.entries(pool.missing_quotes || {}).map(([code, dates]) => `${code} ${dates.join("、")}`);
  const percentOrDash = value => value == null ? "—" : pct(value);
  return `<section><h3>收益与基准</h3>
    <p>${esc(attribution.first_session)} 至 ${esc(attribution.last_session)} · 期末按收盘估值。</p>
    <p>股票池等额买入持有 · ${pool.status === "complete"
      ? `净收益 ${pct(pool.net_return)}，首日成交 ${pool.filled_stocks}/${pool.orders.length} 只，未成交份额保留现金。`
      : `缺少首日或末日行情 · ${esc(poolQuotes.join("；"))}`}</p>
    <p>上证指数价格涨跌 · ${index.status === "complete" ? pct(index.price_return) : "缺少首日或末日行情"}</p>
    <div class="table-wrap"><table><thead><tr><th>对照组</th><th>同一成交的毛收益</th><th>费用（元）</th>
    <th>滑点（元）</th><th>净收益</th><th>较股票池基准</th><th>较指数价格</th></tr></thead><tbody>
    ${Object.entries(accounts).map(([name, row]) => `<tr><td>${esc(arms[name] || name)}</td><td>${pct(row.gross_return)}</td>
      <td>${cash(row.fees_cny)}</td><td>${cash(row.slippage_cny)}</td><td>${pct(row.net_return)}</td>
      <td>${percentOrDash(row.excess_vs_pool)}</td><td>${percentOrDash(row.excess_vs_index_price)}</td></tr>`).join("")}
    </tbody></table></div>
    <p class="small">毛收益按同一批成交回加费用与滑点。覆盖区间使用不复权价格，分红和拆并股尚未计入。</p></section>`;
}

function results(job, report) {
  const rows = Object.entries(report.arms);
  const incomplete = Object.values(report.coverage.stocks).some(info => info.missing_dates.length);
  const names = {lookback:"回看交易日",top_n:"目标持股数",use_market_gate:"大盘过滤",
                 announcement_weight:"公告权重",sentiment_weight:"情绪权重"};
  const display = value => typeof value === "boolean" ? (value ? "开启" : "关闭") : value;
  const originalRules = report.proposed_plan.rules;
  const changes = Object.entries(report.parameter_changes || Object.fromEntries(
    Object.entries(report.plan.rules).filter(([key,value]) => originalRules[key] !== value)
      .map(([key,value]) => [key, {proposed:originalRules[key], approved:value}])
  ));
  const dataset = report.coverage.sentiment_dataset;
  const mood = report.arms.market_sentiment;
  return `${strategyCard(report)}<section data-review-section="performance"><h2>回测结果</h2>
    ${report.arms.market?.metrics ? `<p class="small">行情基准</p>${metricsGrid(report.arms.market.metrics)}` : ""}
    <div class="table-wrap"><table><thead>
    <tr><th>对照组</th><th>状态</th><th>净收益</th><th>最大回撤</th><th>模拟成交</th></tr></thead><tbody>
    ${rows.map(([name,outcome]) => outcome.status === "complete" ?
      `<tr><td>${arms[name]}</td><td>${incomplete ? "已完成 · 行情有缺口" : "已完成"}</td><td>${pct(outcome.metrics.net_return)}</td><td>${pct(outcome.metrics.max_drawdown)}</td><td>${outcome.metrics.simulated_fills}</td></tr>` :
      `<tr><td>${arms[name]}</td><td colspan="4">无法比较 · ${esc(reasons[outcome.reason] || outcome.reason)}</td></tr>`).join("")}
    </tbody></table></div>
    ${performanceAttribution(report.performance_attribution)}
    ${report.comparisons?.length ? `<div class="table-wrap"><table><thead><tr>
      <th>对照（基准 → 新组）</th><th>持仓目标改变</th><th>净收益差</th><th>最大回撤差</th><th>换手差</th>
      </tr></thead><tbody>${report.comparisons.map(row => `<tr><td>${esc(arms[row.baseline])} → ${esc(arms[row.candidate])}</td>
      <td>${row.changed_decisions.length} 周${row.changed_decisions.length ? `<details><summary>日期</summary>${esc(row.changed_decisions.map(date => date.slice(0,10)).join("、"))}</details>` : ""}</td>
      <td>${pct(row.net_return_delta).replace("%", " 个百分点")}</td><td>${pct(row.max_drawdown_delta).replace("%", " 个百分点")}</td>
      <td>${pct(row.turnover_delta).replace("%", " 个百分点")}</td></tr>`).join("")}</tbody></table>
      <p class="small">换手按累计成交额除以初始资金计算。</p></div>` : ""}
    ${!report.comparisons && mood?.comparison_coverage ? `<p>情绪实际参与 ${mood.comparison_coverage.weeks_with_signal} / ${mood.comparison_coverage.weeks} 周，
      两组目标配置不同 ${mood.comparison_coverage.weeks_with_changed_targets} 周。相对行情基准，收益差 ${pct(mood.delta_vs_previous.net_return).replace("%", " 个百分点")}，
      最大回撤差 ${pct(mood.delta_vs_previous.max_drawdown).replace("%", " 个百分点")}。</p>` : ""}
    ${dataset ? `<p>情绪数据集 ${esc(dataset.name)} · ${esc(dataModes[dataset.mode])} · 匹配 ${report.coverage.sentiment_rows} 条。
      ${report.sentiment_archive ? `<a href="${api}/${job.id}/sentiment" download="sentiment.json">下载情绪来源和筛选记录</a>` : ""}</p>`
      : usesSentiment(report.comparison) ? '<p class="small">本次未选择已登记的历史情绪数据集。</p>' : ""}
    <div data-review-section="trades">${rows.filter(([,arm]) => arm.metrics).map(([name,arm]) => `<details ${name === "market" ? "open" : ""}>
      <summary>${arms[name]} · 净值与订单</summary><canvas data-arm="${name}" role="img" aria-label="${arms[name]}净值曲线"></canvas>
      <p class="small">费用 ${cash(arm.metrics.fees)} 元 · 拦截 ${arm.metrics.blocked_orders} 笔</p>
      ${arm.equity.some(row => row.stale_codes?.length) ? "<p>持仓缺少当日行情时，净值暂沿用最近有效收盘价。</p>" : ""}
      ${weeklyDecisionTable(report, arm)}
      ${orderTable(report, arm)}
    </details>`).join("")}</div>
    <p><a href="${api}/${job.id}/report" download="strategy-${job.id}.json">下载完整报告</a></p>
    ${report.announcement_archive ? `<p><a href="${api}/${job.id}/announcements/index.json" download="announcements.json">下载公告资料清单</a></p>
      <p class="small">本机任务文件夹 <code>data/processed/strategy_jobs/${esc(job.id)}</code></p>` : ""}</section>
    ${gaps(report)}${replayEvidence(job, report)}
    <section data-review-section="parameters"><h2>参数留痕</h2><details><summary>研究原案</summary><p>${esc(report.proposed_plan.hypothesis)}</p>
      ${strategyRules(report.proposed_plan.rules)}</details>
      ${changes.length ? list(changes.map(([key,value]) =>
        [names[key], `原案 ${display(value.proposed)} → 人工确认 ${display(value.approved)}`])) : '<p class="small">本轮参数沿用研究原案。</p>'}
      <h3>实际执行参数</h3>${strategyRules(report.plan.rules)}${execution(job, report.execution_parameters)}
      <button id="copy-job" type="button">复制为新实验</button></section>
    ${report.review ? `<section><h2>AI 解读（供复核）</h2><p>${esc(report.review.summary)}</p>
      <details><summary>局限与下一步</summary><ul>${report.review.limitations.map(item => `<li>${esc(item)}</li>`).join("")}</ul><p>${esc(report.review.next_experiment)}</p></details></section>`
      : ""}
    ${usesAnnouncements(report.comparison) ? evidence(job) : ""}`;
}

function chart(canvas, equity) {
  const width = canvas.clientWidth;
  if (!width || !equity.length) return;
  const height = 220, scale = window.devicePixelRatio || 1;
  canvas.width = width * scale;
  canvas.height = height * scale;
  const ctx = canvas.getContext("2d");
  ctx.scale(scale,scale);
  const values = equity.map(row => row.value);
  const min = Math.min(...values), max = Math.max(...values), left = 65;
  ctx.font = "12px sans-serif";
  ctx.fillStyle = "#455f71";
  for (const [y,value] of [[14,max],[188,min]]) {
    ctx.fillText(cash(value),4,y+4);
    ctx.strokeStyle = "#dce5e0";
    ctx.beginPath(); ctx.moveTo(left,y); ctx.lineTo(width-8,y); ctx.stroke();
  }
  ctx.strokeStyle = "#086653";
  ctx.lineWidth = 2;
  ctx.beginPath();
  equity.forEach((row,i) => {
    const x = left + i * (width-left-8) / Math.max(1,equity.length-1);
    const y = max === min ? 101 : 14 + (max-row.value) * 174 / (max-min);
    if (i) ctx.lineTo(x,y); else ctx.moveTo(x,y);
  });
  ctx.stroke();
  ctx.fillText(equity[0].date,left,210);
  const end = equity.at(-1).date;
  ctx.fillText(end,Math.max(left,width-8-ctx.measureText(end).width),210);
}

function portfolioSection(report) {
  const book = report.portfolio_report;
  if (!book) return "";
  const pct = value => value == null ? "—" : decisionPct(value);
  const num = value => value == null ? "—" : value.toFixed(3);
  const money = value => value == null ? "—" : cash(value);
  const metric = (label, value) => `<div><dt>${label}</dt><dd>${esc(value)}</dd></div>`;
  const reason = {insufficient_sessions:"样本不足", zero_volatility:"波动为零", zero_drawdown:"回撤为零",
    missing_opening_reference:"缺开盘参考价", zero_benchmark_variance:"基准没有波动",
    corporate_action_or_settlement:"存在公司行为或结算", no_closed_sell:"没有已平仓卖单", unmatched_sale:"卖单缺对应买入记录"};
  const benchmarks = {price_index_first_open:"市场价格指数（首日开盘起算）",
    same_eligible_pool_equal_weight:"同期合格股票池等权", historical_pool_equal_weight:"历史股票池等权",
    weekly_dynamic_equal_weight:"按周更新的历史股票池等权"};
  const arms = Object.entries(book.arms).map(([arm, row]) => {
    if (!row.trades) return `<h3>${esc(arm)}</h3><p>该组没有可复核净值。</p>`;
    const trades = row.trades;
    const values = row.performance;
    const relative = row.relative;
    const exposure = row.exposure;
    const fifo = trades.realized_sell;
    const scenarios = Object.entries(trades.market_impact.cost_cny_by_bps)
      .map(([bps, value]) => `${bps} 个基点增加 ${money(value)} 元`).join(" · ");
    const relativeView = relative?.status === "available"
      ? `<p>基准 ${esc(benchmarks[relative.benchmark] ?? relative.benchmark)} · ${relative.observations} 个共同交易日</p>
        <p>累计超额 ${pct(relative.excess_return)} · 年化超额 ${pct(relative.annualized_excess)} · 年化 Alpha ${pct(relative.alpha_annualized)} · Beta ${num(relative.beta)} · 相关系数 ${num(relative.correlation)}
        ${relative.regression_unavailable ? `（${esc(reason[relative.regression_unavailable])}）` : ""}</p>`
      : "<p>同区间基准不可用。</p>";
    const labels = {annualized_metrics:"年化指标", sharpe:"Sharpe", calmar:"Calmar",
      var_95_es_95:"VaR / ES", gross_return_same_fills:"毛净拆解"};
    const unavailable = Object.entries(values?.unavailable ?? {}).map(([key, why]) => `${labels[key] ?? key} · ${reason[why] ?? why}`);
    return `<details><summary>${esc(arm)} · ${row.status === "cash_only" ? "无成交" : values ? "组合账本" : "净值待核验"}</summary>
      ${values ? `<dl class="portfolio-metrics">${[
        ["累计净收益", pct(values.net_return)], ["同成交毛收益", pct(values.gross_return_same_fills)],
        ["年化收益", pct(values.annualized_return)], ["年化波动", pct(values.annualized_volatility)],
        ["Sharpe", num(values.sharpe)], ["Calmar", num(values.calmar)],
        ["最大回撤", pct(values.max_drawdown)], ["最长回撤", `${values.longest_drawdown_sessions} 个交易日`],
        ["单日 VaR 95%", pct(values.var_95)], ["单日 ES 95%", pct(values.es_95)],
        ["上涨日占比", pct(values.positive_day_rate)], ["滞后一期自相关", num(values.lag1_autocorrelation)]
      ].map(([label, value]) => metric(label, value)).join("")}</dl>
      ${unavailable.length ? `<p class="small">${esc(unavailable.join("；"))}</p>` : ""}${relativeView}
      <details data-portfolio-daily="${esc(arm)}"><summary>逐日收益与超额</summary><div></div></details>
      <details><summary>月度收益与超额</summary><ul>${Object.entries(values.monthly)
        .map(([month, entry]) => `<li>${esc(month)} · ${pct(entry.return)} · 超额 ${pct(relative?.monthly_excess?.[month])}</li>`).join("")}</ul></details>`
        : "<p>估值、停复牌或结算依据待核。以下订单信息供诊断。</p>"}
      <h3>成交与费用</h3>
      <p>成交 ${trades.filled} / ${trades.submitted} 笔 · 成交率 ${pct(trades.fill_rate)} · 双边换手 ${pct(trades.two_way_turnover_on_initial_cash)}</p>
      ${Object.keys(trades.blocked_by_reason).length ? `<p>阻单 ${esc(Object.entries(trades.blocked_by_reason).map(([why, count]) => `${why} × ${count}`).join(" · "))}</p>` : ""}
      <p>显式费用 ${money(trades.explicit_fees_cny)} 元 · 开盘滑点成本 ${money(trades.slippage_cny)} 元</p>
      ${trades.dividend_tax_paid_cny == null ? "" : `<p>股息税已付 ${money(trades.dividend_tax_paid_cny)} 元 · 待付 ${money(trades.dividend_tax_payable_cny)} 元</p>`}
      ${fifo.status === "available" ? `<p>已平仓卖单胜率 ${pct(fifo.win_rate)} · 平均盈利 ${money(fifo.average_win_cny)} 元 · 平均亏损 ${money(fifo.average_loss_cny)} 元 · 每笔期望 ${money(fifo.expected_pnl_per_sell_cny)} 元</p>`
        : `<p>卖单盈亏暂不可算（${esc(reason[fifo.status] ?? fifo.status)}）。</p>`}
      <p class="small">固定成交量的冲击情景 · ${esc(scenarios)}。缺同一开盘时段成交量，参与率待核。</p>
      ${exposure?.status === "available" ? `<h3>持仓与集中度</h3>
        <p>平均股票仓位 ${pct(exposure.average_stock_weight)} · 末日最大单股权重 ${pct(exposure.largest_stock_weight)} · 股票仓位集中度 HHI ${num(exposure.stock_hhi)}</p>
        <p class="small">行业与市值暴露等待历史分类和市值数据。完整单股权重在任务归档。</p>` : ""}
    </details>`;
  });
  return `<section data-review-section="portfolio"><h2>组合绩效与交易成本</h2>
    ${arms.length ? `<p class="small">报告 v${esc(book.version)} · 日频净值 · 年化按 ${esc(book.method.sessions_per_year)} 个交易日 · 无风险利率取 0${book.origin ? " · 旧归档只读计算" : ""}</p>${arms.join("")}` : "<p>该任务没有可用的组合账本。</p>"}</section>`;
}

function allAApproval(job) {
  const ready = job.coverage.status === "ready";
  return `<section><h2>核对全 A 动量参数</h2>
    <p>${esc(job.proposed_plan.hypothesis)}。信号截止 ${esc(job.request.all_a_decision_cutoff ?? "15:00")}（北京时间）。
    ${job.proposed_plan.rules.exclude_st ? "排除" : "纳入"}当时的 ST 和 *ST。下一交易日开盘模拟，现金分红按税前入账。</p>
    ${renderAllACoverage(job.coverage)}
    <form id="approval"><button class="primary" type="submit">${ready ? "确认参数并回测" : "确认并归档阻断结果"}</button>
    <p id="approval-error" class="error" role="alert" hidden></p></form></section>`;
}

function allAResults(report) {
  const result = report.all_a_momentum;
  const {parameters} = result;
  const checks = {...report.coverage, frozen:{sha256:result.tape_sha256, engine:result.engine}};
  const rules = `<section data-review-section="rules"><h2>已批准参数</h2>
    <p>${esc(parameters.lookback)} 个交易日动量 · 前 ${decisionPct(parameters.top_fraction)} 等权 · 每 ${esc(parameters.rebalance_sessions)} 个交易日调仓。
    ${parameters.exclude_st ? "排除" : "纳入"}当时的 ST 和 *ST。北京时间 ${esc(parameters.decision_cutoff ?? "15:00")} 截止，下一交易日开盘模拟。</p></section>`;
  if (result.status === "data_blocked") {
    if (checks.status !== "blocked") {
      checks.issues = result.issues;
      delete checks.issue_counts;
    }
    return `${rules}<section data-review-section="gaps"><h2>历史资料缺口</h2>${renderAllACoverage({...checks,status:"blocked"})}</section>`;
  }
  const {momentum, benchmark} = result;
  const qualification = {no_simulated_fills:"没有模拟成交", unverified_execution:"缺少开盘成交依据",
    unverified_valuation:"持仓估值依据不足", unsettled_delisting:"存在未结算退市持仓"};
  const diagnostics = [...new Set([...(momentum.qualification_issues ?? []), ...(benchmark.qualification_issues ?? [])])];
  const summary = result.status === "complete"
    ? `<p>策略累计收益 ${esc(decisionPct(momentum.metrics.net_return))} · 等权基准 ${esc(decisionPct(benchmark.metrics.net_return))} · 最大回撤 ${esc(decisionPct(momentum.metrics.max_drawdown))}</p>`
    : `<p>${esc(diagnostics.map(key => qualification[key] || key).join("、"))}。归档保留诊断账本。</p>`;
  const decisions = momentum.decisions.map((row, index) => `<details><summary>${esc(row.date)} · ${row.eligible_count} 只合格 · ${row.selected.length} 只入选</summary>
    <p>执行日 ${esc(row.execution_date)} · 在市 ${row.members.length} 只</p>
    <details data-all-a-ranking="${index}"><summary>成员排名、入选和排除原因</summary><div></div></details></details>`).join("");
  const executions = [["momentum", "策略"], ["benchmark", "等权基准"]].map(([arm, title]) => {
    const {orders, metrics, diagnostic_metrics} = result[arm];
    const fills = (metrics ?? diagnostic_metrics).fills;
    return `<details data-all-a-orders="${arm}"><summary>${title}成交与阻单（成交 ${fills} / ${orders.length} 笔）</summary><div></div></details>`;
  }).join("");
  return `${rules}<section data-review-section="performance"><h2>全 A 动量结果</h2>${result.evidence_scope === "sample" ? "<p>样本资料覆盖</p>" : ""}${summary}</section>
    <section data-review-section="trades"><h2>调仓与订单</h2>${decisions}${executions}</section>
    <section data-review-section="gaps"><h2>历史资料覆盖</h2>${renderAllACoverage(checks)}</section>`;
}

function renderPagedTable(container, headers, rows, cells) {
  const limit = 50;
  let offset = 0;
  if (!rows.length) {
    container.textContent = "没有记录";
    return;
  }
  const draw = () => {
    const end = Math.min(offset + limit, rows.length);
    container.innerHTML = `<div class="table-wrap"><table><thead><tr>${headers.map(col => `<th>${esc(col)}</th>`).join("")}</tr></thead>
      <tbody>${rows.slice(offset, end).map((row, i) => `<tr>${cells(row, offset + i).map(cell => `<td>${esc(cell)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>
      <div class="page-controls"><button type="button" data-offset="-1" ${offset === 0 ? "disabled" : ""}>上一页</button>
      <span aria-live="polite">${offset + 1}–${end} / ${rows.length}</span>
      <button type="button" data-offset="1" ${end === rows.length ? "disabled" : ""}>下一页</button></div>`;
    container.querySelectorAll("button[data-offset]").forEach(button => button.addEventListener("click", () => {
      const direction = button.dataset.offset;
      offset += Number(direction) * limit;
      draw();
      const next = container.querySelector(`button[data-offset="${direction}"]`);
      (next.disabled ? container.querySelector("button:not(:disabled)") : next)?.focus();
    }));
  };
  draw();
}

async function loadJob() {
  clearTimeout(timer);
  const id = currentId();
  if (!/^[0-9a-f]{32}$/.test(id)) return;
  try {
    const job = await request(`${api}/${id}`);
    if (currentId() !== id) return;
    let body = "";
    let report;
    const strategyName = dailyLabels[job.request.comparison];
    const historical = job.request.comparison === "historical_momentum";
    const allA = job.request.comparison === "all_a_momentum";
    const exp001 = job.request.comparison === "exp001_preflight";
    const boll = job.request.comparison === "boll_bands";
    if (exp001 && job.status === "data_blocked") {
      const result = await request(`${api}/${id}/exp001-preflight`);
      if (currentId() !== id) return;
      const missing = [["预热行情缺口", result.missing_warmup_quotes],
        ["评价期行情缺口", result.missing_evaluation_quotes], ["评价期名单和状态缺口", result.missing_evaluation_roster]];
      body = `<section><h2>真实数据预检</h2><p>七组真实回测已启动 ${esc(result.strategy_runs_started)} 组。</p>
        <p>共同预热 ${esc(result.required_warmup)} 个交易日，已定位 ${result.missing_warmup_quotes.length} 天缺行情，
        另需核验上一年 ${esc(result.missing_prior_year_calendar_sessions)} 个交易日及行情。</p>
        ${missing.map(([name, days]) => `<details><summary>${esc(name)} · ${days.length} 天</summary><p>${esc(days.join("、"))}</p></details>`).join("")}
        <ul>${result.pending.map(item => `<li>${esc(item)}</li>`).join("")}</ul>
        <p><a href="${api}/${esc(id)}/exp001-preflight" download="EXP-001-预检.json">下载预检回执</a></p></section>
        <section><h2>七组参数</h2><div class="table-wrap"><table><thead><tr><th>组别</th><th>动量观察日</th><th>持仓只数</th><th>调仓间隔</th></tr></thead>
        <tbody>${Object.entries(result.matrix).map(([arm, values]) => `<tr><th>${esc(arm)}</th>${values.map(value => `<td>${esc(value)}</td>`).join("")}</tr>`).join("")}</tbody></table></div></section>`;
    }
    if (job.status === "awaiting_approval") body = allA ? allAApproval(job) : historical ? historicalApproval(job) : strategyName ? dailyApproval(job) : reviewForm(job);
    if (job.status === "completed") {
      report = await request(`${api}/${id}/report`);
      if (currentId() !== id) return;
      body = allA ? allAResults(report) : historical ? historicalResults(job, report) : strategyName ? dailyResults(job, report) : results(job, report);
    }
    const lastSession = report?.frozen_inputs?.days?.filter(day => day >= job.request.start && day <= job.request.end).at(-1);
    panel.innerHTML = `<div class="task-header">
      <div class="task-heading"><h1 class="task-title">${job.request.stocks.length ? `${esc(job.request.stocks.join("、"))} · ` : ""}${esc(modeLabel(job.request.comparison))}</h1>
      <span class="status" data-status="${esc(job.status)}" role="status">${esc(statuses[job.status])}</span></div>
      <div class="task-meta"><span>申请区间 ${esc(job.request.start)} 至 ${esc(job.request.end)}</span>
        ${lastSession ? `<span>区间内最后交易日 ${esc(lastSession)}</span>` : ""}
        <span>${exp001 ? "初始资金待冻结" : `初始资金 ${cash(job.request.initial_cash)} 元`}</span>
        <span>${exp001 ? "工程诊断窗口" : report?.coverage?.signal_qualification?.status === "signal_cutoffs_checked" ? "信号时点已检查 · 完整验证待核" : allA || job.request.validation_mode === "strict" ? "严格时点检查" : "探索性研究"}</span>
        ${!strategyName && usesAnnouncements(job.request.comparison)
          ? `<span>公告：${job.request.announcement_mode === "historically_reconstructed" ? "历史重放" : "按实际生成时间"}</span>` : ""}</div>
      ${job.request.goal ? `<p class="task-goal">${esc(job.request.goal)}</p>` : ""}
      ${job.request.failure_condition ? `<p class="task-goal">失败条件 · ${esc(job.request.failure_condition)}</p>` : ""}
      ${job.stage ? `<p class="small">${esc(stageLabel(job, job.stage))}</p>` : ""}
      ${job.stages?.length ? `<details><summary>任务进度记录</summary><ol>${job.stages.map(step =>
        `<li>${esc(step.at.slice(11,19))} · ${esc(stageLabel(job, step.stage))}</li>`).join("")}</ol></details>` : ""}
      ${job.error ? `<p class="error" role="alert">${esc(job.error)}</p>` : ""}</div>
      ${job.experiment_id ? `<section data-review-section="trials"><h2>试验留痕</h2>
        <details id="trial-history"><summary>同一实验的运行、重试和失败</summary>
        <div aria-live="polite"></div></details></section>` : ""}
      ${report ? `<nav class="report-nav" aria-label="报告章节"></nav>
        <div class="archive-status"><button type="button" id="verify-archive">校验归档</button>
        <a href="${api}/${id}/archive.zip" download>下载任务归档</a>
        <span class="small" id="archive-result" aria-live="polite"></span></div>` : ""}${body}${report ? portfolioSection(report) : ""}`;
    if (report) {
      const nav = panel.querySelector(".report-nav");
      for (const [section, label] of [["rules", "策略规则"], ["performance", "回测结果"], ["trades", "信号与订单"],
        ["portfolio", "绩效与费用"], ["trials", "试验留痕"], ["gaps", "行情缺口"], ["parameters", "参数留痕"]]) {
        const target = panel.querySelector(`[data-review-section="${section}"]`);
        if (!target || !target.firstElementChild) continue;
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = label;
        button.addEventListener("click", () => {
          if (section === "trades") {
            const first = target.querySelector("details");
            if (first) first.open = true;
          }
          target.tabIndex = -1;
          target.focus({preventScroll:true});
          target.scrollIntoView({block:"start"});
        });
        nav.append(button);
      }
      panel.querySelector("#verify-archive").addEventListener("click", async event => {
        const button = event.currentTarget;
        const message = panel.querySelector("#archive-result");
        button.disabled = true;
        message.textContent = "正在校验…";
        try {
          const check = await request(`${api}/${id}/integrity`);
          const files = [...new Set(check.issues.map(item => item.file).filter(Boolean))];
          message.textContent = check.status === "verified" ? `已校验 ${check.files_checked} 个归档文件，结果一致。`
            : check.status === "legacy" ? "旧版归档缺少原始校验清单，无法验证文件完整性。"
              : `归档校验发现 ${check.issues.length} 项问题${files.length ? `（${files.join("、")}）` : ""}。`;
          if (check.status === "verified") message.textContent += " 文件指纹校验用于发现损坏，归档未附独立数字签名。";
          if (check.replay) message.textContent += check.replay.status === "matched" ? " 离线复算一致。"
            : check.replay.status === "version_required" ? " " + check.replay.reason : " 离线复算存在差异。";
        } catch (error) {
          message.textContent = error.message;
        } finally {
          button.disabled = false;
        }
      });
    }
    panel.querySelector("#approval")?.addEventListener("submit", async event => {
      event.preventDefault();
      const fields = new FormData(event.currentTarget);
      const button = event.currentTarget.querySelector("button");
      const error = document.getElementById("approval-error");
      button.disabled = true;
      try {
        const rules = allA ? job.proposed_plan.rules : historical ? {top_n:Number(fields.get("top_n")),use_market_gate:fields.has("use_market_gate"),
          minimum_listing_days:Number(fields.get("minimum_listing_days")),exclude_st:fields.has("exclude_st"),
          board_filter:fields.get("board_filter"),tax_policy:fields.get("tax_policy")} : strategyName ? {
          ...(boll ? {period:Number(fields.get("period")), deviations:Number(fields.get("deviations"))}
            : {fast:Number(fields.get("fast")), slow:Number(fields.get("slow"))}),
          cash_fraction:Number(fields.get("cash_pct")) / 100} : {
          lookback:Number(fields.get("lookback")), top_n:Number(fields.get("top_n")),
          use_market_gate:fields.has("use_market_gate"), announcement_weight:Number(fields.get("announcement_weight")),
          sentiment_weight:Number(fields.get("sentiment_weight"))
        };
        await request(`${api}/${id}/run`, rules);
        await openJob();
      } catch (exc) {
        errorAt(error, exc.message);
        button.disabled = false;
      }
    });
    panel.querySelector("#copy-job")?.addEventListener("click", () => {
      const values = {...job.request, stocks:job.request.stocks.join("、")};
      for (const key of ["stocks","goal","failure_condition","start","end","initial_cash"]) form.elements[key].value = values[key] ?? "";
      form.elements.announcement_mode.value = values.announcement_mode || "recorded_in_time";
      form.elements.validation_mode.value = values.validation_mode || "exploratory";
      form.elements.action_dataset.value = values.action_dataset || "";
      const mode = values.comparison || "standard";
      form.elements.comparison.value = Object.hasOwn(dailyLabels, mode) || ["standard", "historical_momentum", "all_a_momentum"].includes(mode) ? mode : "market_only";
      form.elements.all_a_dataset.value = values.all_a_dataset || "";
      form.elements.all_a_exclude_st.checked = values.all_a_exclude_st ?? true;
      form.elements.all_a_decision_cutoff.value = values.all_a_decision_cutoff || "15:00";
      form.elements.use_announcements.checked = usesAnnouncements(mode);
      form.elements.use_sentiment.checked = usesSentiment(mode);
      form.elements.sentiment_dataset.value = values.sentiment_dataset || "";
      form.querySelector(".research-options").open = Boolean(values.goal || values.failure_condition);
      updateComparison();
      parentId = id;
      location.hash = "";
      setView();
      form.elements.stocks.focus();
    });
    for (const details of panel.querySelectorAll("[data-all-a-ranking]")) {
      details.addEventListener("toggle", () => {
        if (!details.open || details.dataset.loaded) return;
        const row = report.all_a_momentum.momentum.decisions[Number(details.dataset.allARanking)];
        const ranked = new Set(row.ranking);
        const selected = new Set(row.selected);
        const members = [...row.ranking, ...row.members.filter(code => !ranked.has(code))];
        renderPagedTable(details.querySelector("div"), ["名次", "证券", "动量", "选择"], members, (code, index) =>
          [ranked.has(code) ? index + 1 : "—", code, decisionPct(row.scores[code]),
            selected.has(code) ? `入选 · 目标 ${row.targets[code]} 股` : row.excluded[code] ?? "未入选"]);
        details.dataset.loaded = "true";
      });
    }
    for (const details of panel.querySelectorAll("[data-all-a-orders]")) {
      details.addEventListener("toggle", () => {
        if (!details.open || details.dataset.loaded) return;
        const orders = report.all_a_momentum[details.dataset.allAOrders].orders;
        renderPagedTable(details.querySelector("div"), ["日期", "证券", "方向", "目标差额", "结果", "开盘价及规则指纹"], orders, row =>
          [row.date, row.code, row.side === "buy" ? "买入" : "卖出", row.requested,
            row.status === "simulated_fill" ? `${row.quantity} 股 × ${row.price} 元 · 费用 ${cash(row.fees)} 元` : row.reason,
            [row.opening_price, row.rule_sha256].filter(Boolean).join(" · ")]);
        details.dataset.loaded = "true";
      });
    }
    const trialHistory = panel.querySelector("#trial-history");
    trialHistory?.addEventListener("toggle", async () => {
      if (!trialHistory.open || trialHistory.dataset.loaded) return;
      trialHistory.dataset.loaded = "true";
      const content = trialHistory.querySelector("div");
      content.textContent = "正在读取试验账本…";
      try {
        const history = await request(`${api}/${id}/trial-history`);
        const auditStates = {passed:"通过", failed:"未通过", unqualified_returns:"候选收益不可比较",
          insufficient_blocks:"可用时间块不足", unqualified_search_history:"搜索历史待核",
          candidate_set_mismatch:"候选与登记不符", calendar_window_uncovered:"交易日历覆盖不足"};
        const statistics = history.audit?.statistics;
        content.innerHTML = `<p>运行 ${history.run_count} 次 · 不同候选结果 ${history.distinct_reported_candidates} 个 ·
          重复报告 ${history.repeat_reports} 次 · 可用结果 ${history.available_results} 个</p>
          <p class="small">${esc(Object.entries(history.status_counts).map(([state, count]) =>
            `${statuses[state] ?? state} ${count}`).join(" · "))}</p>
          <div></div>
          ${statistics ? `<h3>独立裁决</h3><p>${esc(history.audit.purpose === "engineering" ? "工程" : "预登记")}
            · ${esc(auditStates[statistics.status] ?? statistics.status)} · ${esc(statistics.observations ?? "—")} 个观察</p>
            <ul>${Object.entries(statistics.candidates ?? {}).map(([name, item]) =>
              `<li>${esc(name)} · 日均超额 ${esc(decisionPct(item.daily_mean_excess))} · 校正 p 值 ${esc(item.family_adjusted_p.toFixed(4))}</li>`).join("")}</ul>` : ""}
          ${history.review ? `<h3>封存后复核意见</h3><ul>${history.review.findings.map(finding =>
            `<li>${esc(finding.failure_condition)}<p>${esc(finding.evidence)}</p><p>${esc(finding.reproduction)}</p></li>`).join("")}</ul>` : ""}`;
        renderPagedTable(content.querySelector("div"), ["时间", "运行编号", "状态", "结果或原因"], history.runs, row =>
          [row.submitted_at, row.run_id, statuses[row.status] ?? row.status,
            row.reason ?? Object.entries(row.outcomes).map(([arm, state]) => `${arm} · ${state}`).join("、")]);
      } catch (error) {
        content.textContent = error.message;
        delete trialHistory.dataset.loaded;
      }
    });
    for (const details of panel.querySelectorAll("[data-portfolio-daily]")) {
      details.addEventListener("toggle", () => {
        if (!details.open || details.dataset.loaded) return;
        const arm = report.portfolio_report.arms[details.dataset.portfolioDaily];
        renderPagedTable(details.querySelector("div"), ["日期", "日收益", "日超额"], Object.entries(arm.performance.daily),
          ([day, value]) => [day, decisionPct(value), decisionPct(arm.relative?.daily_excess?.[day])]);
        details.dataset.loaded = "true";
      });
    }
    const charts = [...panel.querySelectorAll("canvas[data-arm]")];
    redrawCharts = () => charts.forEach(canvas => chart(canvas, report.arms[canvas.dataset.arm].equity));
    charts.forEach(canvas => {
      const redraw = () => chart(canvas, report.arms[canvas.dataset.arm].equity);
      redraw();
      canvas.parentElement.addEventListener("toggle", redraw);
    });
    if (active.has(job.status)) timer = setTimeout(loadJob, 900);
    else await refreshHistory();
  } catch (exc) {
    if (currentId() === id) panel.innerHTML = `<section><p class="error" role="alert">${esc(exc.message)}</p>
      <button id="retry" type="button">重新读取</button></section>`;
    panel.querySelector("#retry")?.addEventListener("click", loadJob);
  }
}

function setView() {
  const viewingJob = /^[0-9a-f]{32}$/.test(currentId());
  createView.hidden = viewingJob;
  panel.hidden = !viewingJob;
}

function openJob() {
  setView();
  clearTimeout(timer);
  refreshHistory().catch(exc => { historyList.textContent = exc.message; });
  return loadJob();
}

window.addEventListener("hashchange", () => {
  panel.innerHTML = '<section><p role="status">正在读取任务…</p></section>';
  redrawCharts = () => {};
  window.scrollTo(0, 0);
  openJob();
});
window.addEventListener("resize", () => redrawCharts());
historySearch.addEventListener("input", renderHistory);
document.getElementById("new-research").addEventListener("click", () => {
  parentId = null;
  form.elements.comparison.value = "market_only";
  form.elements.use_announcements.checked = false;
  form.elements.use_sentiment.checked = false;
  updateComparison();
  location.hash = "";
  setView();
  document.getElementById("create-heading").focus();
});
const engineCheck = document.getElementById("engine-check");
engineCheck?.addEventListener("toggle", async () => {
  if (!engineCheck.open || engineCheck.dataset.loaded) return;
  const status = document.getElementById("engine-status");
  try {
    const report = await request("/api/strategy/engine-check");
    const parity = Object.values(report.weekly_adapter.equal).every(Boolean);
    const margins = report.weekly_native_broker.orders.filter(order => order.status === "Margin").length;
    status.textContent = `股票 ${report.stock}，${report.source_bars} 条冻结日线。QBot 双均线完成示例运行。` +
      `保留 LocalQuant 撮合规则的接法，${report.weekly_adapter.metrics.decisions} 周决策及订单、净值${parity ? "核对一致" : "存在差异"}。` +
      `Backtrader 默认撮合有 ${margins} 笔资金限制拒单。接入验收为独立实验。`;
    engineCheck.dataset.loaded = "true";
  } catch (exc) {
    status.textContent = exc.message;
  }
});
form.elements.comparison.addEventListener("change", updateComparison);
form.elements.use_announcements.addEventListener("change", updateComparison);
form.elements.use_sentiment.addEventListener("change", updateComparison);
form.addEventListener("input", event => {
  if (["stocks", "start", "end", "all_a_dataset", "all_a_exclude_st", "all_a_decision_cutoff"].includes(event.target.name)) {
    coveragePanel.hidden = true;
    validateSetup();
  }
});
updateComparison();
refreshDatasets();
refreshActionDatasets();
refreshAllADatasets();
openJob();
