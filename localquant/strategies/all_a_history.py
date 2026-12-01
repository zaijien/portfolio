"""Audit and reconstruct historical market membership from retained evidence."""

from collections import Counter
from datetime import time
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from store.timeutil import MARKET_CLOSE, parse_ts
from strategies.all_a_evidence import ActionCoverage, Day, Evidence, Exchange, Record, Roster, Security


def membership_hash(members: set[str]) -> str:
    return sha256("\n".join(sorted(members)).encode("utf-8")).hexdigest()


class MembershipChange(Record):
    security: str
    effective: Day
    action: Literal["add", "remove"]
    evidence: Evidence


class RosterCheck(Record):
    count: int = Field(ge=0)
    members_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    evidence: Evidence


class RosterHistory(Record):
    exchange: Exchange
    anchor_day: Day
    anchor: Roster
    change_coverage: ActionCoverage
    changes: list[MembershipChange]
    independent: dict[Day, RosterCheck]

    @model_validator(mode="after")
    def validate_timeline(self):
        dates = self.change_coverage
        if not dates.start <= self.anchor_day <= dates.end:
            raise ValueError("增量覆盖必须连接基准日")
        keys = [(row.effective, row.security) for row in self.changes]
        if len(set(keys)) != len(keys) or any(not self.anchor_day < day <= dates.end for day, _ in keys):
            raise ValueError("名单变更重复或超出基准日之后的覆盖区间")
        return self


class SourceFiles:
    """Verify referenced raw bytes once per batch."""

    def __init__(self, directory: Path):
        self.directory = directory
        self._verified: dict[str, bool] = {}

    def retained(self, evidence: Evidence) -> bool:
        digest = evidence.source_sha256
        if digest not in self._verified:
            path = self.directory / digest
            try:
                self._verified[digest] = sha256(path.read_bytes()).hexdigest() == digest
            except OSError:
                self._verified[digest] = False
        return self._verified[digest]


def reconstruct(history: RosterHistory, sessions: list[str], securities: dict[str, Security],
                sources: SourceFiles, cutoff: time = MARKET_CLOSE) -> tuple[dict[str, Roster], dict]:
    """Emit a roster only when its dates, source files and independent check agree."""
    if not sessions or sessions != sorted(set(sessions)):
        raise ValueError("名单核验日期须严格递增")
    restored = {}
    issues = []
    market = history.exchange

    def issue(kind, session, **fields):
        issues.append({"check": kind, "market": market, "date": session, **fields})

    records = sorted(history.changes, key=lambda event: (event.effective, event.security))
    covered = sources.retained(history.change_coverage.evidence) and sources.retained(history.anchor.evidence)
    source_digests = {}
    members = set(history.anchor.securities)
    cursor = 0
    applied = [history.anchor.evidence]
    invalid_change = None
    anchor_provider = history.anchor.evidence.source_url
    for session in sessions:
        if not covered or not history.anchor_day <= session <= history.change_coverage.end:
            issue("roster_source_window_unverified", session)
            continue
        if not history.anchor.evidence.visible(session, cutoff):
            issue("roster_anchor_not_yet_available", session)
            continue
        while cursor < len(records) and records[cursor].effective <= session:
            row = records[cursor]
            if not row.evidence.visible(session, cutoff):
                break
            if not sources.retained(row.evidence) or (row.security in members) == (row.action == "add"):
                invalid_change = row.security
                break
            if row.action == "add":
                members.add(row.security)
            else:
                members.remove(row.security)
            applied.append(row.evidence)
            cursor += 1
        if invalid_change:
            issue("roster_change_inconsistent_or_raw_missing", session, security=invalid_change)
            continue
        if cursor < len(records) and records[cursor].effective <= session:
            issue("roster_change_published_after_cutoff", session, security=records[cursor].security)
            continue
        invalid_identities = []
        active_codes = set()
        identities = []
        for key in sorted(members):
            identity = securities.get(key)
            if (not identity or identity.security_id != key or identity.exchange != market
                    or identity.list_date > session or identity.delisted(session, cutoff)
                    or not identity.identity.visible(session, cutoff) or not sources.retained(identity.identity)):
                invalid_identities.append(key)
                continue
            aliases = [a for a in identity.aliases if a.effective <= session and a.evidence.visible(session, cutoff)]
            alias = max(aliases, key=lambda row: row.effective, default=None)
            code = alias.code if alias else identity.code
            if code in active_codes or (alias and not sources.retained(alias.evidence)):
                invalid_identities.append(key)
                continue
            active_codes.add(code)
            identities.append(identity.identity)
            if alias:
                identities.append(alias.evidence)
        if invalid_identities:
            issue("roster_identity_unverified", session, securities=invalid_identities)
            continue
        independent = history.independent.get(session)
        if (not independent or not sources.retained(independent.evidence)
                or independent.evidence.source_sha256 in {row.source_sha256 for row in applied}
                or independent.evidence.source_url == anchor_provider):
            issue("roster_independent_check_unavailable", session)
            continue
        digest = membership_hash(members)
        if independent.count != len(members) or (independent.members_sha256 and independent.members_sha256 != digest):
            issue("roster_independent_check_mismatch", session, reconstructed=len(members),
                  observed=independent.count, reconstructed_sha256=digest,
                  observed_sha256=independent.members_sha256)
            continue
        # Retrospective comparison proves completeness and is not a signal input.
        latest = max([*applied, *identities], key=lambda row: parse_ts(row.available_at))
        restored[session] = Roster(securities=sorted(members), evidence=latest)
        source_digests[session] = {"anchor": history.anchor.evidence.source_sha256,
                                   "change_sources": sorted({row.source_sha256 for row in applied[1:]}),
                                   "change_coverage": history.change_coverage.evidence.source_sha256,
                                   "independent": independent.evidence.source_sha256,
                                   "check_type": "membership" if independent.members_sha256 else "count",
                                   "members_sha256": digest}

    counts = dict(Counter(item["check"] for item in issues))
    return restored, {"market": market, "requested_sessions": len(sessions), "verified_sessions": len(restored),
                      "issues_by_type": counts, "issues": issues, "sources": source_digests}
