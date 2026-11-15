"""Candidate Flag registry and independent-verification bookkeeping.

The registry deliberately lives outside individual model backends.  A model
may suggest a value, but only the swarm can decide whether the value has enough
independent evidence to terminate the challenge.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field


def normalize_flag(value: str | None) -> str:
    """Normalize harmless transport differences without changing the payload."""
    # Only trim transport whitespace. Internal spaces may be meaningful in a
    # challenge-specific answer and must never be silently rewritten.
    return str(value or "").strip()


@dataclass
class CandidateRecord:
    flag: str
    first_source: str
    method: str = ""
    evidence: list[str] = field(default_factory=list)
    sources: set[str] = field(default_factory=set)
    accepted_sources: set[str] = field(default_factory=set)
    rejected_sources: set[str] = field(default_factory=set)
    inconclusive_sources: set[str] = field(default_factory=set)
    evidence_by_source: dict[str, list[str]] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    coordinator_forwarded_at: float | None = None
    candidate_callback_at: float | None = None
    user_notified_at: float | None = None
    platform_confirmed_at: float | None = None
    platform_rejected_at: float | None = None

    @property
    def verification_count(self) -> int:
        return len(self.accepted_sources)

    @property
    def rejected(self) -> bool:
        return bool(self.rejected_sources) and not self.accepted_sources

    @property
    def disputed(self) -> bool:
        return bool(self.rejected_sources and self.accepted_sources)

    def add_evidence(self, source: str, evidence: list[str] | tuple[str, ...]) -> None:
        entries = self.evidence_by_source.setdefault(source, [])
        for item in evidence[:20]:
            value = str(item)[:1000]
            if value and value not in self.evidence:
                self.evidence.append(value)
            if value and value not in entries and len(entries) < 20:
                entries.append(value)


class CandidateRegistry:
    """Thread-safe-at-the-event-loop candidate registry.

    Swarm methods are async and therefore serialize updates on the event loop;
    no model backend is allowed to mutate records directly.
    """

    def __init__(self, quorum: int = 2) -> None:
        self.quorum = max(1, int(quorum))
        self.records: dict[str, CandidateRecord] = {}

    def propose(
        self,
        flag: str,
        source: str,
        *,
        method: str = "",
        evidence: list[str] | tuple[str, ...] = (),
    ) -> CandidateRecord | None:
        normalized = normalize_flag(flag)
        if not normalized:
            return None
        record = self.records.get(normalized)
        if record is None:
            record = CandidateRecord(
                flag=normalized,
                first_source=source,
                method=method[:500],
                evidence=[str(item)[:1000] for item in evidence][:20],
            )
            self.records[normalized] = record
        elif not record.method and method:
            record.method = method[:500]
        record.sources.add(source)
        record.updated_at = time.time()
        record.add_evidence(source, evidence)
        return record

    def verify(
        self,
        flag: str,
        verifier: str,
        *,
        accepted: bool | None,
        evidence: list[str] | tuple[str, ...] = (),
    ) -> CandidateRecord | None:
        normalized = normalize_flag(flag)
        record = self.records.get(normalized)
        if record is None:
            return None
        record.updated_at = time.time()
        record.sources.add(verifier)
        record.accepted_sources.discard(verifier)
        record.rejected_sources.discard(verifier)
        record.inconclusive_sources.discard(verifier)
        if accepted is True:
            record.accepted_sources.add(verifier)
        elif accepted is False:
            record.rejected_sources.add(verifier)
        else:
            record.inconclusive_sources.add(verifier)
        record.add_evidence(verifier, evidence)
        return record

    def verified(self, flag: str) -> CandidateRecord | None:
        record = self.records.get(normalize_flag(flag))
        if record and record.verification_count >= self.quorum and not record.rejected_sources:
            return record
        return None

    def snapshot(self) -> list[dict[str, object]]:
        return [
            {
                "flag": record.flag,
                "first_source": record.first_source,
                "sources": sorted(record.sources),
                "accepted_sources": sorted(record.accepted_sources),
                "rejected_sources": sorted(record.rejected_sources),
                "inconclusive_sources": sorted(record.inconclusive_sources),
                "verification_count": record.verification_count,
                "verified": record.verification_count >= self.quorum and not record.rejected_sources,
                "disputed": record.disputed,
                "first_candidate_at": record.created_at,
                "coordinator_forwarded_at": record.coordinator_forwarded_at,
                "candidate_callback_at": record.candidate_callback_at,
                "user_notified_at": record.user_notified_at,
                "platform_confirmed_at": record.platform_confirmed_at,
                "platform_rejected_at": record.platform_rejected_at,
                "evidence": list(record.evidence),
                "evidence_by_source": {source: list(items) for source, items in record.evidence_by_source.items()},
            }
            for record in self.records.values()
        ]
