# Race dispatch and task acknowledgments

Use native Codex agent messages to dispatch work and report candidates. The local task helper records what the coordinator actually observed; it does not send messages, start agents, verify evidence, enforce resource ownership, or run a background timer. Do not wait for a database operation before starting a useful test or reporting a candidate.

## Task contract

Give each solver one current executable task containing:

- A unique `task_id`, the actual agent ID as `owner`, a stable `hypothesis_id`, and a `route` identifying this particular experiment and scope. Different experiments may test the same hypothesis. An intentional independent reproduction uses its own route and implementation.
- The claim to test, source observations and artifact paths, the smallest useful experiment, and observable support/refutation signals. State when neither signal would settle the question.
- The required output class: `artifact_audit`, `data_flow`, `end_to_end_verifier`, `independent_repro`, or `candidate_review`. “Find the flag” alone is not an executable lane assignment.
- A soft checkpoint budget, usually 60–180 seconds for an initial distinguishing test. Choose a longer budget for justified computation. Include an output path in the solver's private workspace, target restrictions and the relevant sandbox instructions.
- A request to acknowledge with the task ID, immediately report candidates and blockers, and return evidence references plus the exact tested scope. For candidate-producing work, require the candidate-gate role (`intermediate`, `structural`, or `delivery`) and any verifier command. A long-running test reports its next milestone, not an invented success.

Initial exploration can be a bounded inventory of one artifact or surface with a concrete output. Do not force an unsupported exploit hypothesis just to fill the contract. Strategy proposals use this contract too, but only the coordinator assigns owners and changes active tasks. This prevents the strategist and coordinator from independently retasking the same solver.

At initial spawn, send the task ID and full objective immediately, then use the returned agent ID as the recorded owner. Before dispatching further work, compare its owner and route against the coordinator's current task list and any recorded active tasks. Resolve overlaps before sending messages. For subsequent work, use a message for an active agent and the runtime's follow-up operation for an idle or finished one. Record delivery as queued until an acknowledgment or result is actually observed. A task record alone cannot wake an agent.

For a fresh independent explorer, use `fork_turns="none"` when available and provide the relevant raw challenge and operational context explicitly. Do not include the strategist's preferred answer or prior solver conclusions. It still receives essential target constraints, resource ownership and sandbox guidance. After its initial observations, share relevant facts with provenance and compare explanations; honor stronger user-requested blind separation throughout.

## Candidate and verifier handoff

The coordinator owns the run-level candidate gate. Solvers may produce candidate values and verifier scripts, but they must not claim final authorization. Record every candidate immediately with `scripts/candidate_gate.py set-candidate` using the actual role:

- `intermediate` for identifiers, offsets, capsule fields, transaction references, and other inputs to later stages.
- `structural` for a reconstruction that satisfies local format or invariant checks but has not passed the final consumer.
- `delivery` only for the value consumed by the final checker, signature, decryption, or platform response.

For a multi-stage challenge, assign one lane to produce a data-flow table whose rows identify the verifier argument, source artifact, field or offset, transformation, and `observed`/`assumed` status. Assign another lane to the end-to-end verifier and, where useful, a fresh lane to a distinct reproduction. Do not count multiple agents inspecting the same bytes with the same assumption as independent routes.

Run final proofs through `candidate_gate.py verify`. Do not accept an exit code, output digest, or exact-match result supplied only in prose or a model-generated JSON file. If the verifier fails, freeze broad enumeration until a reviewer checks the data-flow table and names the most likely broken mapping. Register a failed or rejected candidate; do not silently promote a different intermediate value based on its format.

Before marking a candidate task completed, report:

- the gate role and exact candidate;
- the verifier command and observed exit code;
- the data-flow artifact path;
- the tested scope and remaining assumptions;
- whether the result is intermediate, structural, locally verified, independently verified, or platform confirmed.

## Lightweight record

After the initial agents are dispatched, batch their assignment records in one UTF-8 JSON file in the run directory. Replace the example values with actual dispatched work. The coordinator records acknowledgments/results from native messages; solvers need not contend on this database or read each other's assignments.

```json
{
  "events": [
    {
      "event_id": "layout-1-assigned",
      "type": "assign",
      "task_id": "layout-1",
      "owner": "actual-agent-id",
      "route": "record-layout:sample-a:byte-order",
      "hypothesis_id": "record-layout",
      "claim": "The observed fields encode record boundaries",
      "experiment": "Compare both byte orders against lengths and checksums of five records; save results in the assigned workspace",
      "support_signal": "One interpretation matches all five lengths and checksums",
      "refute_signal": "Both interpretations violate observed boundaries; preserve the failing offsets",
      "budget_seconds": 120
    }
  ]
}
```

Run on the host with the existing Python environment; `<skill-directory>` is the folder containing this skill's `SKILL.md`:

```powershell
uv run --no-sync python -B '<skill-directory>/scripts/race_tasks.py' --run-dir '<run-directory>' apply --file '<run-directory>/task-events.json'
uv run --no-sync python -B '<skill-directory>/scripts/race_tasks.py' --run-dir '<run-directory>' status
```

Updates use the same batch format. For example, after receiving the actual acknowledgment and later the scoped result:

```json
{
  "events": [
    {
      "event_id": "layout-1-ack",
      "type": "update",
      "task_id": "layout-1",
      "owner": "actual-agent-id",
      "state": "accepted"
    },
    {
      "event_id": "layout-1-result",
      "type": "update",
      "task_id": "layout-1",
      "owner": "actual-agent-id",
      "state": "completed",
      "result": "The scoped test rules out both byte orders for these five records",
      "outcome": "hypothesis_contradicted",
      "test_ids": ["record-layout/test-1"],
      "artifacts": ["solver-workspace/layout-result.json"]
    }
  ]
}
```

The helper stores `.ctf-race-tasks.sqlite3` in the existing run directory. Event IDs are idempotent: a replay of identical content has no effect; changing a recorded event is rejected. A batch is atomic. A unique active owner and experiment route reject conflicting task records; the coordinator still checks for overlaps before native dispatch. This compares declared routes, not the semantic equivalence of two differently named tests.

States are `queued`, `accepted`, `running`, `completed`, `blocked`, and `cancelled`. Queued means recorded, with acknowledgment still unknown. A fast solver may report a result directly before an acknowledgment was recorded. Completed means the assigned experiment finished, not that its hypothesis or candidate is correct; include the result and artifact or test references. Blocked/cancelled records require the observed reason. Artifacts are references, not automatically opened or verified. Never store credentials or raw flags in this board; candidates go immediately through native messages with their source and actual verification status.

Only record accepted/running/completed from observed solver messages or results. Mark cancelled only after the actual task/process has stopped or its owner has acknowledged cancellation. A timeout does not establish cancellation. Before marking blocked terminal, confirm no abandoned process still owns a shared resource; otherwise leave it running with the blocker reported. Reassign using a fresh task ID after the previous task is terminal. Delayed updates cannot reopen a terminal task.

The status is read-only. `acknowledgment_missing` after 30 seconds suggests checking delivery and asking once for a concise acknowledgment; it does not prove a solver is idle. `review_due` suggests inspecting evidence and the actual computation at its checkpoint. It never cancels work. To extend a running test after observing useful progress, send a `running` update with `result` explaining the observation and `review_after_seconds` for the next checkpoint. Replaying that event cannot keep extending its budget. A normal progress update does not silently reset the checkpoint. Omitted result/reference fields in active updates preserve the previous observation; terminal updates supply their own result and references. The event history retains earlier observations.

`race_status.py` includes this board alongside the existing per-solver experiment summaries. Task completion and an experiment report are separate records; use stable test IDs to link them. Summaries show at most 40 tasks, prioritize attention items and active work, and disclose omitted tasks and truncated fields. Use `status --task-id '<id>'` to select another task; inspect the event file or original artifacts for full evidence.

If recording fails, continue native dispatch and candidate reporting, keep a small coordinator-side task list, and report the actual record failure. Do not build a dependency installation, service, or retry loop in the race's critical path.

## Resource ownership and reassignment

The coordinator names one owner for each GPU-heavy job, shared emulator, debugger session and stateful or limited-use remote action. Separate solver containers alone do not isolate these resources. Others can analyze copied outputs or independent offline inputs while the owner works. Inspect the state of timed-out actions before retrying. Checkpoint expiration is not permission to consume a one-shot endpoint again.

After a reliable lead, assign the next separable bottleneck or an independent check to a complementary solver. Preserve one alternate explanation until the candidate has meaningful validation. Do not send several solvers to reproduce the same successful step merely because it is now the most visible lead. Before switching an agent, preserve its evidence and confirm the actual task handoff; stopping an agent turn may leave its subprocess running.
