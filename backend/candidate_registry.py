"""Candidate Flag registry and independent-verification bookkeeping.

The registry deliberately lives outside individual model backends.  A model
may suggest a value, but only the swarm can decide whether the value has enough
independent evidence to terminate the challenge.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

VERIFICATION_LEVELS = ("unverified", "locally_verified", "independently_verified", "platform_confirmed")


def normalize_flag(value: str | None) -> str:
    """Normalize harmless transport differences without changing the payload."""
    # Only trim transport whitespace. Internal spaces may be meaningful in a
    # challenge-specific answer and must never be silently rewritten.
    return str(value or "").strip()


@dataclass(frozen=True)
class CandidateProof:
    """An observed verifier result recorded by the runtime, not the model."""

    kind: str
    verifier: str
    accepted: bool | None
    evidence: str = ""
    command: str = ""
    command_digest: str = ""
    exit_code: int | None = None
    output_sha256: str = ""
    data_flow_complete: bool = False
    timed_out: bool = False
    recorded_at: float = field(default_factory=time.time)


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
    role: str = "intermediate"
    data_flow_complete: bool = False
    proofs: list[CandidateProof] = field(default_factory=list)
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

    @property
    def verification_level(self) -> str:
        accepted = [proof for proof in self.proofs if proof.accepted is True]
        if any(proof.kind == "platform" for proof in accepted):
            return "platform_confirmed"
        independent_commands = {
            proof.command_digest
            for proof in accepted
            if proof.kind == "independent"
            and proof.data_flow_complete
            and proof.command_digest
        }
        if len(independent_commands) >= 2:
            return "independently_verified"
        if any(
            proof.kind in {"local", "independent"} and proof.data_flow_complete
            for proof in accepted
        ):
            return "locally_verified"
        return "unverified"

    @property
    def locally_verified(self) -> bool:
        return not self.rejected_sources and self.role == "delivery" and self.verification_level in {
            "locally_verified", "independently_verified", "platform_confirmed",
        }

    @property
    def accepted_verifier_sources(self) -> tuple[str, ...]:
        sources = []
        for proof in self.proofs:
            if proof.accepted is True and proof.data_flow_complete:
                sources.append(f"{proof.kind}:{proof.verifier}")
        return tuple(dict.fromkeys(sources))

    @property
    def independent_verifier_sources(self) -> tuple[str, ...]:
        sources = []
        for proof in self.proofs:
            if proof.accepted is True and proof.data_flow_complete and proof.kind in {"independent", "platform"}:
                sources.append(f"{proof.kind}:{proof.verifier}")
        return tuple(dict.fromkeys(sources))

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
        role: str = "intermediate",
        data_flow_complete: bool = False,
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
                role=role,
                data_flow_complete=data_flow_complete,
            )
            self.records[normalized] = record
        elif not record.method and method:
            record.method = method[:500]
        record.sources.add(source)
        if role != "intermediate" or record.role == "intermediate":
            record.role = role
        record.data_flow_complete = record.data_flow_complete or data_flow_complete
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

    def record_proof(
        self,
        flag: str,
        *,
        kind: str,
        verifier: str,
        accepted: bool | None,
        evidence: str = "",
        command: str = "",
        command_digest: str = "",
        exit_code: int | None = None,
        output_sha256: str = "",
        data_flow_complete: bool = False,
        timed_out: bool = False,
    ) -> CandidateRecord | None:
        """Record a proof observed by the runtime and update its evidence."""
        normalized = normalize_flag(flag)
        record = self.records.get(normalized)
        if record is None:
            return None
        proof = CandidateProof(
            kind=str(kind)[:32],
            verifier=str(verifier)[:256],
            accepted=accepted,
            evidence=str(evidence)[:2000],
            command=str(command)[:4000],
            command_digest=str(command_digest)[:128],
            exit_code=exit_code,
            output_sha256=str(output_sha256)[:128],
            data_flow_complete=bool(data_flow_complete),
            timed_out=bool(timed_out),
        )
        record.proofs.append(proof)
        del record.proofs[:-40]
        record.data_flow_complete = record.data_flow_complete or bool(data_flow_complete)
        record.updated_at = time.time()
        source = f"{proof.kind}:{proof.verifier}"
        record.sources.add(source)
        if evidence:
            record.add_evidence(source, (evidence,))
        return record

    def verified(self, flag: str) -> CandidateRecord | None:
        record = self.records.get(normalize_flag(flag))
        if record and record.rejected_sources:
            return None
        if record and (
            record.verification_count >= self.quorum
            or record.locally_verified
        ):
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
                "verification_level": record.verification_level,
                "verified": bool(
                    not record.rejected_sources
                    and (
                        record.verification_count >= self.quorum
                        or record.locally_verified
                    )
                ),
                "role": record.role,
                "data_flow_complete": record.data_flow_complete,
                "disputed": record.disputed,
                "first_candidate_at": record.created_at,
                "coordinator_forwarded_at": record.coordinator_forwarded_at,
                "candidate_callback_at": record.candidate_callback_at,
                "user_notified_at": record.user_notified_at,
                "platform_confirmed_at": record.platform_confirmed_at,
                "platform_rejected_at": record.platform_rejected_at,
                "evidence": list(record.evidence),
                "evidence_by_source": {source: list(items) for source, items in record.evidence_by_source.items()},
                "proofs": [
                    {
                        "kind": proof.kind,
                        "verifier": proof.verifier,
                        "accepted": proof.accepted,
                        "exit_code": proof.exit_code,
                        "timed_out": proof.timed_out,
                        "output_sha256": proof.output_sha256,
                        "command_digest": proof.command_digest,
                        "data_flow_complete": proof.data_flow_complete,
                        "recorded_at": proof.recorded_at,
                    }
                    for proof in record.proofs
                ],
            }
            for record in self.records.values()
        ]
