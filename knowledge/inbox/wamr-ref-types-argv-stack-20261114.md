---
title: "WAMR reference-types argv contract mismatch permits host-stack round trips"
source_challenge: "YJS5_star_receipt"
verification_status: pending
---

# WAMR reference-types argv contract mismatch

## Keywords

WAMR, WebAssembly Micro Runtime, reference types, wasm_runtime_call_wasm,
embedding API, multi-value, native stack, canary, ROP.

## Applicability

This applies to a host application embedding WAMR with
`WASM_ENABLE_REF_TYPES=1` when it calls the public WASM call API with a small
`argv` buffer and does not independently validate the target function's
parameter and result cell counts. The issue is in the host/embedder call
contract, not a standalone WASM sandbox escape.

## Method

In the affected WAMR implementation, the reference-types call preparation path
derives the parameter cell count from the callee type even when the caller
passes a smaller `argc`. With no externref transformation required, the same
caller-provided `argv` pointer is used directly.

This creates two coupled primitives:

1. A WASM export with many parameters reads cells beyond the small native
   `argv` buffer. Those cells can expose saved registers, the stack canary,
   and a libc return address from the host thread frame.
2. If the export returns at least as many cells as were read, result values
   are written back to the same native frame. Returning the original leaked
   canary and saved values as a round trip preserves the stack-protector check.
   Later result cells overwrite the saved return address and subsequent stack
   words.

The recovered libc return address gives a relative libc base. A second leaked
pointer in the host thread frame can often be calibrated to the current stack
top, allowing a command string to be placed in the result cells and addressed
without an independent stack leak. The overwrite can then form a conventional
`ret; pop rdi; ret; system(command)` chain. Stack offsets and available
pointers are embedder-specific and must be re-derived for each target.

## Reproduction strategy

1. Build WAMR 1.3.3 with the classic interpreter and reference types enabled.
2. Embed it in a wrapper whose call buffer is smaller than the export's
   parameter/result cell count.
3. First use an all-parameter round-trip export and break at the return site.
   Inspect the call buffer to identify canary, saved-register, libc-address,
   and stack-top positions.
4. Compute addresses with 64-bit WASM arithmetic from the leaked i32 cell
   pairs.
5. Preserve the canary and required saved values, overwrite the return address,
   and emit the ROP words and command bytes as additional i32 results.
6. Validate locally first, then reproduce on the authorized service and read a
   non-sensitive sentinel file before accessing the challenge receipt.

## Evidence provenance

The method was reproduced against the supplied WAMR sample and an authorized
remote service. A legal multi-value export caused a host stack-protector abort
when the canary was not preserved and reached `system` when the leaked canary,
libc address, and thread-stack relationship were returned in the correct cells.
The remote receipt was then read and separately byte-dumped.

## Limitations

- This is an application/API contract bug; a normal WAMR CLI call path that
  validates argument cell counts is not necessarily affected.
- Exact stack offsets, libc gadget offsets, and the thread-top relationship
  depend on the wrapper, compiler, ABI, and supplied libc.
- The remote result was not submitted to the platform during this run, so the
  card remains pending platform confirmation.
- No relevant existing local knowledge card was found by a focused search.
