"""Freeze and replay the 60-session, 20-percent, 20-session benchmark."""

from hashlib import sha256
from math import floor
from pathlib import Path

from strategies.action_ledger import Portfolio, fingerprint, total_return_index
from strategies.all_a_evidence import (
    EXCHANGES, LOOKBACK, OPEN, REBALANCE, BenchmarkRequest, EvidenceSet, eligible, roster_members,
)
from strategies.all_a_execution import fill_unbounded, post_security_conversion
from strategies.all_a_legacy import V1, replay_v1
from strategies.replay_versions import engine_sources
from strategies.weekly_research import Bar, _fill


ENGINE = "localquant-all-a-v2"


def source_versions() -> dict:
    sources = engine_sources()
    for name in ("all_a_evidence.py", "all_a_benchmark.py", "all_a_execution.py"):
        sources[f"strategies/{name}"] = sha256(Path(__file__).with_name(name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    return sources


def freeze(request: BenchmarkRequest, evidence: EvidenceSet) -> dict:
    body = {
        "engine": ENGINE,
        "sources": source_versions(),
        "request": request.model_dump(mode="json"),
        "evidence": evidence.model_dump(mode="json"),
    }
    return {**body, "sha256": fingerprint(body)}


def preflight(data: EvidenceSet, request: BenchmarkRequest) -> tuple[list[str], dict, dict, list]:
    issues = []
    cutoff = request.cutoff_time
    calendars = []
    for exchange in EXCHANGES:
        calendar = data.calendars.get(exchange)
        if calendar is None or calendar.start > request.start or calendar.end < request.end:
            issues.append({"check": "calendar_uncovered", "market": exchange})
        else:
            calendars.append(calendar)
    if issues:
        return [], {}, {}, issues

    days = [day for day in calendars[0].sessions if day <= request.end]
    start_index = next((i for i, day in enumerate(days) if day >= request.start), len(days))
    if start_index < LOOKBACK or start_index + 1 >= len(days):
        return [], {}, {}, [{"check": "insufficient_sessions", "warmup": start_index}]
    days = days[start_index - LOOKBACK:]
    for exchange, calendar in zip(EXCHANGES, calendars, strict=True):
        if [day for day in calendar.sessions if days[0] <= day <= request.end] != days:
            issues.append({"check": "calendar_alignment_unverified", "market": exchange})
        if not calendar.evidence.visible(days[LOOKBACK], cutoff):
            issues.append({"check": "calendar_availability_unverified", "market": exchange})
        review = data.coverage_review.get(exchange)
        if data.scope == "full_market" and (review is None or review.start > request.start or review.end < request.end):
            issues.append({"check": "full_universe_coverage_unverified", "market": exchange})
    if issues:
        return [], {}, {}, issues

    schedule = {}
    quote_days = {}
    last_seen = {}
    for idx in range(LOOKBACK, len(days)):
        session = days[idx]
        members = roster_members(data, session, issues, cutoff)
        for key in sorted(members):
            last_seen[key] = session
            if data.securities[key].trading_ended(session, cutoff):
                continue
            status = data.statuses.get(key, {}).get(session)
            quote = data.quotes.get(key, {}).get(session)
            if status is None or not status.evidence.visible(session, cutoff):
                issues.append({"check": "trading_status_unverified", "security": key, "date": session})
            elif status.suspended:
                if quote and quote.visible(session, cutoff) and quote.volume:
                    issues.append({"check": "quote_status_conflict", "security": key, "date": session})
            elif not quote or not quote.visible(session, cutoff) or quote.volume <= 0:
                issues.append({"check": "valuation_quote_unverified", "security": key, "date": session})
            else:
                quote_days.setdefault(key, set()).add(session)
        if (idx - LOOKBACK) % REBALANCE or idx + 1 == len(days):
            continue
        earlier = days[idx - LOOKBACK]
        candidates, exclusions, gaps = eligible(data, members, session, earlier, request.exclude_st, cutoff)
        issues.extend(gaps)
        schedule[session] = {
            "execution_date": days[idx + 1],
            "lookback_date": earlier,
            "members": sorted(members),
            "eligible": sorted(candidates),
            "excluded": exclusions,
        }
    for key, latest_needed in sorted(last_seen.items()):
        security = data.securities[key]
        earliest_needed = max(days[0], security.list_date)
        coverage = data.action_coverage.get(key)
        if not coverage or coverage.start > earliest_needed or coverage.end < latest_needed:
            issues.append({"check": "corporate_actions_uncovered", "security": key})
    first_needed_by_security = {}
    for decision in schedule.values():
        for key in decision["eligible"]:
            first_needed_by_security.setdefault(key, decision["lookback_date"])
    for key, first_needed in sorted(first_needed_by_security.items()):
        for session in days:
            if session < first_needed or session >= days[LOOKBACK]:
                continue
            quote = data.quotes.get(key, {}).get(session)
            status = data.statuses.get(key, {}).get(session)
            if status and status.suspended and status.evidence.visible(session, cutoff):
                if quote and quote.visible(session, cutoff) and quote.volume:
                    issues.append({"check": "quote_status_conflict", "security": key, "date": session})
            elif not quote or not quote.visible(session, cutoff) or not quote.volume:
                issues.append({"check": "warmup_quote_unverified", "security": key, "date": session})
            else:
                quote_days.setdefault(key, set()).add(session)
    seen_actions = set()
    for action in data.actions:
        if action.code not in last_seen:
            continue
        record, ex_date = action.record_date.isoformat(), action.ex_date.isoformat()
        if not (days[0] <= ex_date <= days[-1] or days[LOOKBACK] <= record <= days[-1]):
            continue
        relevant_sessions = [record, ex_date]
        if action.share_effective_date:
            relevant_sessions.append(action.share_effective_date.isoformat())
        if any(days[0] <= date <= days[-1] and date not in days for date in relevant_sessions):
            issues.append({"check": "corporate_action_calendar_mismatch", "security": action.code, "date": ex_date})
        if (action.code, ex_date) in seen_actions:
            issues.append({"check": "conflicting_corporate_actions", "security": action.code, "date": ex_date})
        seen_actions.add((action.code, ex_date))
    if schedule and not any(row["eligible"] for row in schedule.values()):
        issues.append({"check": "no_eligible_decisions"})
    return days, schedule, quote_days, issues


def _orders(data: EvidenceSet, portfolio: Portfolio, session: str, targets: dict) -> list[dict]:
    orders = []
    for side in ("sell", "buy"):
        for key in sorted(targets.keys() | portfolio.positions.keys()):
            held = portfolio.positions.get(key, 0)
            desired = targets.get(key, 0) - held
            if not ((side == "buy" and desired > 0) or (side == "sell" and desired < 0)):
                continue
            qty = abs(desired)
            if side == "buy":
                qty -= max(0, portfolio.pending_shares(key))
                if qty <= 0:
                    continue
            order = {"date": session, "code": key, "side": side, "requested": qty}
            opening = data.openings.get(key, {}).get(session)
            retirement = data.securities[key]
            if retirement.trading_ended(session, OPEN):
                orders.append({**order, "status": "blocked", "reason": "retired"})
                continue
            if side == "buy" and retirement.in_retirement(session, OPEN):
                orders.append({**order, "status": "blocked", "reason": "delisting_purchase_not_supported"})
                continue
            if not opening or not opening.visible(session):
                orders.append({**order, "status": "blocked", "reason": "opening_evidence_unverified"})
                continue
            if opening.status != "open":
                orders.append({**order, "status": "blocked", "reason": opening.status})
                continue
            if not opening.rule.visible(session, OPEN):
                orders.append({**order, "status": "blocked", "reason": "exchange_rule_unverified"})
                continue
            target = min(qty, opening.max_quantity)
            if side == "buy" or target < held:
                target = target // opening.step * opening.step
                if target < opening.min_buy:
                    orders.append({**order, "status": "blocked", "reason": "below_minimum_order"})
                    continue
            if opening.limit_mode == "unbounded":
                fill = fill_unbounded(session, side, target, portfolio.cash, opening)
            else:
                bar = Bar(opening.open_price, opening.open_price, opening.reference_close)
                fill = _fill(session, key, side, target, portfolio.cash, None, {session: bar},
                             quantity_step=opening.step, minimum_buy=opening.min_buy,
                             price_limit=opening.buy_limit if side == "buy" else opening.sell_limit)
            orders.append({**fill, **order, "opening_price": opening.open_price, "limit_mode": opening.limit_mode,
                           "rule_sha256": opening.rule.source_sha256})
            if fill["status"] == "simulated_fill":
                delta = fill["quantity"] * (1 if side == "buy" else -1)
                portfolio.credit(-delta * fill["price"] - fill["fees"])
                portfolio.positions[key] = held + delta
    return orders


def _simulate(data, request, days, schedule, quote_days, *, benchmark=False):
    cutoff = request.cutoff_time
    bars = {key: {session: Bar(data.quotes[key][session].open, data.quotes[key][session].close)
                  for session in sessions} for key, sessions in quote_days.items()}
    marks = {}
    relevant_actions = [action for action in data.actions if action.code in bars and
                        (days[0] <= action.ex_date.isoformat() <= days[-1]
                         or days[LOOKBACK] <= action.record_date.isoformat() <= days[-1])]
    actions_by_security = {}
    for action in relevant_actions:
        actions_by_security.setdefault(action.code, []).append(action)
    for key, daily in bars.items():
        first_bar = min(daily)
        adjustments = [action for action in actions_by_security.get(key, [])
                       if first_bar < action.ex_date.isoformat() <= days[-1]]
        marks[key] = total_return_index(days, daily, adjustments)
    portfolio = Portfolio(request.initial_cash, tax_policy="gross")
    orders, decisions, equity, closes, settled, settlements = [], [], [], {}, set(), []
    unexplained_stale = []
    conversion_issues = []
    targets_on = {}
    closing_actions = {}
    for action in relevant_actions:
        closing_actions.setdefault(action.record_date.isoformat(), []).append(action)
    quotes_on = {}
    for key, daily in bars.items():
        for session, bar in daily.items():
            quotes_on.setdefault(session, {})[key] = bar.close
    closes.update({key: daily[max(day for day in daily if day < days[LOOKBACK])].close for key, daily in bars.items()
                   if any(day < days[LOOKBACK] for day in daily)})
    for session in days[LOOKBACK:]:
        portfolio.open_session(session)
        if session in targets_on:
            orders.extend(_orders(data, portfolio, session, targets_on.pop(session)))
        closing_quotes = quotes_on.get(session, {})
        entitlement_actions = closing_actions.get(session, [])
        closes.update(closing_quotes)
        portfolio.close_session(session, entitlement_actions)
        unresolved, stale = [], []
        for key, quantity in sorted(portfolio.positions.items()):
            if not quantity:
                continue
            security = data.securities[key]
            if security.trading_ended(session, cutoff):
                settlement = data.settlements.get(key)
                if (security.delisted(session, cutoff) and settlement and settlement.effective <= session
                        and settlement.evidence.visible(session, cutoff)):
                    cash = quantity * settlement.cash_per_share
                    portfolio.credit(cash)
                    portfolio.positions[key] = 0
                    settlements.append({"date": session, "security": key, "shares": quantity, "cash": cash,
                                        "type": "cash_settlement",
                                        "evidence": settlement.evidence.source_sha256})
                    settled.add(key)
                else:
                    conversion, issue = post_security_conversion(data, portfolio, key, session, closing_quotes,
                                                                 entitlement_actions, cutoff)
                    if conversion:
                        settlements.append(conversion)
                        settled.add(key)
                    else:
                        unresolved.append(key)
                        if issue:
                            conversion_issues.append({"date": session, "security": key, "check": issue})
            elif key not in quotes_on.get(session, {}):
                stale.append(key)
                status = data.statuses.get(key, {}).get(session)
                if not status or not status.suspended or not status.evidence.visible(session, cutoff):
                    unexplained_stale.append({"date": session, "security": key})
        mark = portfolio.marks(closes)
        unsettled_value = sum(portfolio.positions[key] * closes[key] for key in unresolved)
        equity.append({"date": session, **mark, "unresolved_delistings": unresolved, "stale_holdings": stale,
                       "value_excluding_unsettled": mark["value"] - unsettled_value})
        if session not in schedule:
            continue
        plan = schedule[session]
        scores = {key: marks[key][session] / marks[key][plan["lookback_date"]] - 1
                  for key in plan["eligible"] if key not in settled}
        rank = sorted(scores, key=lambda key: (-scores[key], key))
        selected = rank if benchmark else rank[:(len(rank) + 4) // 5]
        targets = {}
        if selected:
            budget = max(0, mark["deployable_value"] - unsettled_value) / len(selected)
            targets = {key: floor(budget / closes[key]) for key in selected}
            targets_on[plan["execution_date"]] = targets
        decisions.append({"date": session, **plan, "scores": scores, "ranking": rank, "selected": selected,
                          "targets": targets, "eligible_count": len(rank)})
    fees = sum(order.get("fees", 0) for order in orders)
    fills = [order for order in orders if order["status"] == "simulated_fill"]
    values = [request.initial_cash, *(row["value_excluding_unsettled"] for row in equity)]
    peak, drawdown = values[0], 0
    for value in values:
        peak = max(value, peak)
        drawdown = max(drawdown, 1 - value / peak)
    ending = values[-1] / values[0]
    metrics = {
        "net_return": ending - 1,
        "annualized_return": ending ** (252 / len(equity)) - 1 if ending > 0 else None,
        "max_drawdown": drawdown,
        "two_way_turnover": sum(row["quantity"] * row["price"] for row in fills) / request.initial_cash,
        "fees_cny": fees,
        "fills": len(fills),
        "blocked_orders": len(orders) - len(fills),
    }
    issues = [row for row in orders if row.get("reason") in ("opening_evidence_unverified", "exchange_rule_unverified")]
    qualification = []
    if not fills:
        qualification.append("no_simulated_fills")
    if issues:
        qualification.append("unverified_execution")
    if unexplained_stale:
        qualification.append("unverified_valuation")
    if equity[-1]["unresolved_delistings"]:
        qualification.append("unsettled_delisting")
    status = "provisional" if qualification else "complete"
    return {"status": status, "metrics": metrics, "decisions": decisions, "orders": orders, "equity": equity,
            "corporate_actions": portfolio.records, "settlements": settlements, "unverified_orders": issues,
            "unverified_marks": unexplained_stale, "conversion_issues": conversion_issues,
            "qualification_issues": qualification}


def verify_tape(tape: dict) -> tuple[BenchmarkRequest, EvidenceSet]:
    expected = fingerprint({key: value for key, value in tape.items() if key != "sha256"})
    if tape["engine"] != ENGINE or tape["sha256"] != expected or tape["sources"] != source_versions():
        raise ValueError("全 A 冻结资料或引擎指纹不一致")
    return BenchmarkRequest.model_validate(tape["request"]), EvidenceSet.model_validate(tape["evidence"])


def replay(tape: dict) -> dict:
    if tape.get("engine") == V1:
        return replay_v1(tape)
    request, data = verify_tape(tape)
    return run_evidence(data, request, tape["sha256"])


def run_evidence(data: EvidenceSet, request: BenchmarkRequest, tape_sha256: str) -> dict:
    days, schedule, quotes, issues = preflight(data, request)
    result = {"engine": ENGINE, "tape_sha256": tape_sha256, "evidence_scope": data.scope,
              "parameters": {**request.model_dump(mode="json"), "lookback": LOOKBACK,
              "rebalance_sessions": REBALANCE, "top_fraction": 0.20, "tax_policy": "gross"},
              "status": "data_blocked" if issues else "complete", "issues": issues}
    if not issues:
        try:
            portfolio = _simulate(data, request, days, schedule, quotes)
            benchmark = _simulate(data, request, days, schedule, quotes, benchmark=True)
        except ValueError as error:
            return {**result, "status": "data_blocked",
                    "issues": [{"check": "ledger_or_corporate_action_unusable", "reason": str(error)}]}
        status = "complete" if portfolio["status"] == benchmark["status"] == "complete" else "provisional"
        if status == "complete":
            portfolio["metrics"]["excess_vs_eligible_equal_weight"] = (
                portfolio["metrics"]["net_return"] - benchmark["metrics"]["net_return"])
        else:
            for arm in (portfolio, benchmark):
                arm["diagnostic_metrics"] = arm.pop("metrics")
        result.update(status=status, momentum=portfolio, benchmark=benchmark)
    return result
