from backend.candidate_registry import CandidateRegistry, normalize_flag


def test_normalize_flag_only_changes_transport_whitespace():
    assert normalize_flag("  FLAG{a}\n") == "FLAG{a}"
    assert normalize_flag("FLAG{a}  extra") == "FLAG{a}  extra"


def test_candidate_requires_independent_sources():
    registry = CandidateRegistry(quorum=2)
    registry.propose("FLAG{x}", "model-a", method="derived")
    registry.verify("FLAG{x}", "model-a", accepted=True)
    assert registry.verified("FLAG{x}") is None

    registry.propose(" FLAG{x} ", "model-b", method="reproduced")
    registry.verify("FLAG{x}", "model-b", accepted=True, evidence=("same result",))
    verified = registry.verified("FLAG{x}")
    assert verified is not None
    assert verified.accepted_sources == {"model-a", "model-b"}


def test_rejected_verifier_is_recorded():
    registry = CandidateRegistry(quorum=2)
    registry.propose("FLAG{x}", "model-a")
    registry.verify("FLAG{x}", "model-a", accepted=True)
    registry.verify("FLAG{x}", "model-b", accepted=False, evidence=("not reproducible",))
    assert registry.verified("FLAG{x}") is None
    assert registry.records["FLAG{x}"].rejected_sources == {"model-b"}


def test_inconclusive_verification_is_neither_rejection_nor_quorum_vote():
    registry = CandidateRegistry(quorum=2)
    registry.propose("FLAG{x}", "model-a")
    registry.verify("FLAG{x}", "model-a", accepted=True)
    registry.verify("FLAG{x}", "model-b", accepted=None, evidence=("request timed out",))
    record = registry.records["FLAG{x}"]
    assert record.inconclusive_sources == {"model-b"}
    assert record.rejected_sources == set()
    assert record.verification_count == 1
    assert registry.verified("FLAG{x}") is None
    assert registry.snapshot()[0]["inconclusive_sources"] == ["model-b"]


def test_verifier_outcome_can_recover_without_contradictory_votes():
    registry = CandidateRegistry(quorum=1)
    registry.propose("FLAG{x}", "model-a")
    record = registry.verify("FLAG{x}", "model-b", accepted=False)
    assert record.rejected
    registry.verify("FLAG{x}", "model-b", accepted=None)
    assert not record.rejected
    registry.verify("FLAG{x}", "model-b", accepted=True)
    assert registry.verified("FLAG{x}") is record
    assert not record.inconclusive_sources
    assert not record.rejected_sources
    registry.verify("FLAG{x}", "model-b", accepted=False)
    assert not record.accepted_sources
    assert record.rejected
    assert registry.verified("FLAG{x}") is None


def test_conflicting_verdict_prevents_quorum_until_resolved():
    registry = CandidateRegistry(quorum=2)
    registry.propose("FLAG{x}", "model-a", evidence=("source-a transcript",))
    registry.verify("FLAG{x}", "model-a", accepted=True, evidence=("source-a transcript",))
    registry.verify("FLAG{x}", "model-b", accepted=True, evidence=("source-b replay",))
    assert registry.verified("FLAG{x}") is not None

    registry.verify("FLAG{x}", "model-c", accepted=False, evidence=("checker rejected exact input",))
    record = registry.records["FLAG{x}"]
    assert registry.verified("FLAG{x}") is None
    assert record.disputed
    assert registry.snapshot()[0]["verified"] is False
    assert registry.snapshot()[0]["evidence_by_source"]["model-c"] == ["checker rejected exact input"]

    registry.verify("FLAG{x}", "model-c", accepted=None, evidence=("rejection was inconclusive",))
    assert registry.verified("FLAG{x}") is record
    assert not record.disputed


def test_runtime_local_proof_requires_delivery_role_and_observed_dataflow():
    registry = CandidateRegistry(quorum=2)
    registry.propose("FLAG{x}", "model-a", role="delivery", data_flow_complete=True)
    registry.record_proof(
        "FLAG{x}", kind="local", verifier="end-to-end", accepted=True,
        command="python verify.py", command_digest="a", exit_code=0,
        output_sha256="b", data_flow_complete=True,
    )
    assert registry.verified("FLAG{x}") is not None
    assert registry.records["FLAG{x}"].verification_level == "locally_verified"

    registry.propose("FLAG{intermediate}", "model-a", role="intermediate")
    registry.record_proof(
        "FLAG{intermediate}", kind="local", verifier="end-to-end", accepted=True,
        command="python verify.py", command_digest="c", exit_code=0,
        output_sha256="d", data_flow_complete=True,
    )
    assert registry.verified("FLAG{intermediate}") is None


def test_two_independent_commands_are_required_for_independent_level():
    registry = CandidateRegistry(quorum=2)
    registry.propose("FLAG{x}", "model-a", role="delivery", data_flow_complete=True)
    for command_digest in ("same", "same"):
        registry.record_proof(
            "FLAG{x}", kind="independent", verifier=f"checker-{command_digest}",
            accepted=True, data_flow_complete=True, command_digest=command_digest,
        )
    assert registry.records["FLAG{x}"].verification_level == "locally_verified"
    registry.record_proof(
        "FLAG{x}", kind="independent", verifier="checker-2", accepted=True,
        data_flow_complete=True, command_digest="different",
    )
    assert registry.records["FLAG{x}"].verification_level == "independently_verified"
