# Tests

`smoke_lmstudio.py` is the project's only test against a **real** backend. It
drives the proxy's local leg end to end and checks that a live LM Studio
accepts everything the sanitizer produces.

It is not a unit test and has no mocks: if either half of the stack is down it
fails, which is the point.

## What it checks (10)

1. A minimal non-streaming request comes back with text.
2. A streaming request produces incremental `content_block_delta` events
   between `message_start` and `message_stop`.
3. A kitchen-sink body exercising every sanitizer path at once —
   `cache_control` at system, message-block, `tool_result` and tool level, a
   `thinking` block in assistant history, a mid-conversation `role: "system"`
   entry, every dropped top-level field, and a tool whose `input_schema`
   legitimately declares a property named `cache_control` — is accepted.
4. A `tool_use` block comes back when a tool is offered.
5. A `tool_result` continuation is accepted.
6. An unknown `local/<id>` is refused with `404` by the proxy, not forwarded
   to Anthropic.
7. A bare `local/` prefix with no id is refused with `400`.
8. LM Studio is answering anonymously — a `401` here means its *Require
   Authentication* setting is on, which the proxy cannot satisfy because it
   deliberately sends no credentials on the local leg.
9. An oversized `max_tokens` is clamped rather than refused: a one-line prompt
   asking for the model's entire context length as reply headroom comes back
   `200` with text, because `max_tokens` is a ceiling on the reply, not an
   allocation the prompt has to fit alongside.
10. A prompt that genuinely overflows the context is still refused with `400`
    and a `does not fit` body, by the proxy, before anything is forwarded to
    LM Studio.

Check 4 depends on the model, not the proxy: a model weak at tool calling can
fail it while the proxy is behaving correctly. The test says so in its output.

Check 9 proves less than it looks. The response body does not echo `max_tokens`
back, so over HTTP all the check can establish is that the *refusal is gone* —
the clamp itself is visible only in the proxy log, as a clamp line. It is also
the one guard check that costs a generation, though a very short one. The
2048-token reply floor has no HTTP coverage at all: triggering it would mean
landing the prompt estimate inside a ~2048-token band out of tens of thousands,
using a chars-per-token ratio that drifts with live traffic — a check like that
would be flaky by construction.

Every request is sent with a fake `authorization`, `x-api-key`,
`anthropic-beta` and `anthropic-version` header. Those must never reach LM
Studio; the proxy strips them, and the run passing is what demonstrates it.

## Prerequisites

- LM Studio **0.4.1 or newer** running, with a model **loaded** (not just
  downloaded), and *Require Authentication* off:
  ```
  lms server start --port 1234
  lms load qwen/qwen3.8-27b --context-length 42240 --parallel 4
  ```
- The proxy running, from the repo root:
  ```
  python3 lmstudio_proxy.py
  ```
- `pip install -r requirements.txt` (the test uses `requests`).

## Running it

From the repo root, passing the model id **without** the `local/` prefix — the
test adds it:

```
python3 tests/smoke_lmstudio.py qwen/qwen3.8-27b
```

A second argument overrides the proxy URL (default `http://127.0.0.1:8787`):

```
python3 tests/smoke_lmstudio.py qwen/qwen3.8-27b http://127.0.0.1:8787
```

It prints `PASS`/`FAIL` per check and a count, and exits non-zero if anything
failed. Run it with the proxy log visible, because the log is the only proof of
where a request actually went. The line that must never appear there for a
`local/` id is `-> Anthropic`; that is the leak this suite exists to rule out.

Not every check prints `-> LM Studio`, and expecting one to is how you end up
chasing a non-bug. The proxy logs its routing decision only once routing has
succeeded, so the three checks it refuses *during* routing — the unknown
`local/` id, the bare `local/` prefix, and the overflowing prompt — print an
`ERROR` line instead. For those, the `ERROR` is the pass: the request was
stopped before it could be forwarded anywhere. The auth-state check never
touches the proxy, so it leaves no line at all.

Check 8 talks to LM Studio directly at `http://127.0.0.1:1234`, so if you moved
LM Studio off that port that one check will fail while the rest pass. Checks 9
and 10 reach past the proxy to the same host as well, reading `/api/v0/models`
— LM Studio's native API, the only one that reports `loaded_context_length` —
to learn the context length they size their requests against. They fail there
too, with a "no loaded_context_length" detail line.
