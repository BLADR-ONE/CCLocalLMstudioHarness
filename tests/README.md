# Tests

`smoke_lmstudio.py` is the project's only test against a **real** backend. It
drives the proxy's local leg end to end and checks that a live LM Studio
accepts everything the sanitizer produces.

It is not a unit test and has no mocks: if either half of the stack is down it
fails, which is the point.

## What it checks (8)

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

Check 4 depends on the model, not the proxy: a model weak at tool calling can
fail it while the proxy is behaving correctly. The test says so in its output.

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
failed. Run it with the proxy log visible: every check except 8 should appear
there as `-> LM Studio`.

Check 8 talks to LM Studio directly at `http://127.0.0.1:1234`, so if you moved
LM Studio off that port that one check will fail while the rest pass.
