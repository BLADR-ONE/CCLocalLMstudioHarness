# Plan: LM Studio models as extra models in Claude Code (subscription-safe proxy)

Status: implemented, tested against a mock upstream, and verified against the
real stack on 2026-09-04 (see *Verified against the real stack*). The
adversarial review that produced the fix list is kept, unedited, in
[`REVIEW.md`](REVIEW.md) as a historical record — its findings are resolved.

Paths below are relative to the repo root; this document lives in `docs/`.

## Goal

Claude, on the user's claude.ai **subscription**, is the **boss**: it plans and
delegates, and intervenes only when needed. Local LM Studio models are the
**employees**: real Claude Code subagents, with real tool access, doing the
actual file edits and commands.

Explicitly rejected alternatives:
- Whole-session swap to LM Studio (boss stops being Claude).
- MCP delegate tool (the local backend ends up unable to use tools, so the boss
  does the work anyway).
- A second harness for local models driven by shell commands ("janky").

## Mechanism

A local proxy sits at `ANTHROPIC_BASE_URL` and routes **purely on the `model`
field** of each request. No header heuristics, no traffic sniffing.

| Model id | Destination |
|---|---|
| `local/<id>` (prefix configurable) | LM Studio, `<id>` used as the model |
| `local/<id>` LM Studio doesn't have | `404` from the proxy |
| unparseable request body | `400` from the proxy |
| anything else, bare loaded ids included | Anthropic |

Routing fails **closed**: the `local/` prefix is the only thing that reaches LM
Studio, and nothing marked local ever falls through to Anthropic. The original
plan also routed any bare id LM Studio happened to have loaded; that made
routing depend on whether a `/v1/models` call succeeded, so an unreachable or
slow LM Studio silently shipped local-only conversations to `api.anthropic.com`.
The loaded-model list is now used only to *validate* an id after the prefix is
stripped, never to decide where a bare id goes.

A subagent becomes an employee by being given a local model id in its
`.claude/agents/<name>.md` frontmatter.

## Claims this plan rests on

These came from Anthropic's own gateway documentation and are the load-bearing
assumptions. Each should be re-checked.

1. **The subscription survives the proxy.** Setting *only* `ANTHROPIC_BASE_URL`,
   with **no** credential variable (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
   `apiKeyHelper`), does not replace the subscription: the saved claude.ai login
   remains the active credential, and its limits and billing apply.
   Source: `code.claude.com/docs/en/llm-gateway`, "Subscriptions and gateways".
   Two additions: an **admin-distributed credential** or an `apiKeyHelper` has
   the same subscription-replacing effect as a shell export, so "I didn't
   export anything" is not sufficient; and **Remote Control and voice
   dictation break regardless**, because `ANTHROPIC_BASE_URL` points at a
   non-Anthropic host. Subscription-safe does not mean feature-complete.
2. **`anthropic-beta` must be forwarded verbatim.** Under subscription auth it
   carries an OAuth capability the upstream requires; stripping it fails those
   requests with `401`. Same for `anthropic-version`.
   Source: `code.claude.com/docs/en/llm-gateway-protocol`, request headers.
3. **Subagent frontmatter is the whole mechanism; no declaration is needed.**
   **Settled empirically on 2026-09-04**, superseding the doc-only reasoning
   below. A subagent with `model: local/qwen/qwen3.8-27b` in its frontmatter is
   honoured and routed to LM Studio, with **`ANTHROPIC_CUSTOM_MODEL_OPTION`
   unset**. Routing is byte-for-byte identical whether or not that variable is
   set, so it is not part of the required path — it only adds a `/model` picker
   row, which the project keeps as an opt-in convenience. Consequences:
   - There is **no cap on the number of employees**. Each subagent names its
     own id independently. The `modelPicker` setting is not needed to run more
     than one local model, which was previously believed to be a blocker.
   - The feared silent substitution to the inherited model **did not occur** in
     any test. Claude Code prints
     `[claude-code:unrecognized_model] {"model":"local/...","query_source":"agent:custom:<name>"}`
     and then proceeds with the id intact — cosmetic telemetry, not a rejection.
   - A prefix not containing `claude`, and an id containing a slash, both parse
     and route correctly. The worry that `local/...` itself would be refused was
     unfounded.
   The documented caveat still stands as a caution, not an observation: no
   source says frontmatter is validated *against* declared ids, and the
   documented failure mode of a rejected `model:` is silent substitution rather
   than an error. Since that failure would be invisible, the proxy log remains
   the only proof of where an employee ran.
   Sources: `code.claude.com/docs/en/model-config`,
   `code.claude.com/docs/en/sub-agents`,
   `code.claude.com/docs/en/settings-reference#modelpicker`.
4. **Gateway `/v1/models` discovery is not usable here.** Right conclusion,
   but for three reasons, not one: it is skipped when neither credential header
   resolves (the subscription case); it is **off by default** and needs
   `CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY=1`; and it keeps only ids
   containing `claude` or `anthropic`, so `local/qwen3-coder` would be filtered
   out even with discovery on. Models must be declared manually per claim 3.
5. **Streaming must not be buffered.** Claude Code reads the stream as it
   arrives and stalls if the gateway buffers. **Correction:** there are four
   timers, not one. The byte watchdog is 180s on a direct connection and 300s
   elsewhere, so keep-alive pings must be relayed; and the **first-byte
   deadline does not run on `ANTHROPIC_BASE_URL` connections**, which means
   nothing rescues a pre-header stall — the proxy must not block before
   response headers (see the `/v1/models` lock note in "Implementation").
6. **Error bodies must be forwarded unmodified.** Claude Code's
   retry-and-disable-capability logic matches on the upstream's error wording.
   **Corrections:** (a) it does *not* retry context-management or tool-schema
   rejections — those `400`s reach the developer; (b) because the matching is
   on Anthropic's wording, LM Studio's wording will never match, so the
   retry-and-disable path simply **does not fire on the local leg** and every
   such rejection there is a hard failure. Nothing the proxy can do fixes that;
   what it can do is not make it worse, which is why proxy-generated errors now
   use real Anthropic error types instead of an invented `proxy_error`.
7. **The `system` array must reach Anthropic unchanged**, attribution block
   first and in its own entry, or it lands in the prompt and the cache key.
   Verified; the implementation is correct. Note that `_flatten_system`
   deliberately violates this on the **local** leg (correct there), with the
   side effect that the attribution block's text is prepended into LM Studio's
   prompt and eats local context.
8. **Stricter backends reject Anthropic-only fields** with `400`/`422 Extra
   inputs are not permitted`, so the LM Studio leg needs them stripped.
   **Unverifiable for the actual backend:** that wording is documented for
   Bedrock and Vertex; LM Studio's `/v1/messages` docs say nothing about field
   strictness. The stripping is therefore defensive, not known-required.

## Implementation

`lmstudio_proxy.py` — stdlib `ThreadingHTTPServer`, `requests` + `urllib3 >= 2`.

- Routing per the table above, fail-closed. The loaded-model list is cached 30s
  and used only to validate a `local/` id. The `/v1/models` call happens
  **outside** the cache lock, and at most one thread makes it at a time — a
  hanging LM Studio must not serialize every request behind it, because per
  claim 5 nothing rescues a pre-header stall on an `ANTHROPIC_BASE_URL`
  connection.
- **Request framing**: `Content-Length` *and* `Transfer-Encoding: chunked`
  bodies are read. A chunked body that isn't decoded is not merely lost — its
  framing stays in the socket and gets misparsed as the next request line.
  A non-numeric `Content-Length` is a `400`, not an unhandled exception.
- **Anthropic leg**: forwarded byte-for-byte, all headers intact except
  hop-by-hop ones. Repeated headers are preserved by comma-joining: Claude Code
  sends `anthropic-beta` more than once, and keeping only the last value strips
  capabilities whose paired body fields are still present.
- **LM Studio leg**: `cache_control` stripped at **block level only** (system
  blocks, message content blocks, `tool_result` sub-blocks, each tool's top
  level) — never by key name at arbitrary depth, since a tool `input_schema` may
  legitimately declare a property called `cache_control`. `thinking`/
  `redacted_thinking` **content blocks** dropped along with the top-level
  `thinking` parameter. `context_management`, `output_config`, `metadata`,
  `service_tier`, `mcp_servers`, `tool_reference`, `container` dropped. Beta
  tool-schema fields (`strict`, `defer_loading`) removed. Block-form `system`
  flattened to a string; `role: "system"` entries inside `messages` converted to
  user turns. All credential and negotiation headers dropped — `authorization`,
  `x-api-key`, `cookie`, `anthropic-beta`, `anthropic-version`,
  `anthropic-dangerous-direct-browser-access` — so the
  claude.ai OAuth bearer never leaves the Anthropic leg. `trust_env=False` on
  the local session keeps `HTTP_PROXY` out of the path to `127.0.0.1`.
- **Streaming**: `upstream.raw.read1()` (returns as soon as bytes are available)
  plus chunked framing outbound. `iter_content`/`read` block until their buffer
  fills, which buffers the stream. A mid-stream read timeout or protocol error
  is caught and the connection is dropped **without** the terminating chunk, so
  a truncated response can't be mistaken for a complete one.
- **Connections**: one module-level `requests.Session` per leg, reused, with
  `allow_redirects=False` — following a redirect would replay the credential at
  the redirect target and turn a POST into a bodiless GET returning 200.
- **Failure**: loud. Nothing marked `local/` ever reaches Anthropic. LM Studio
  down → 502; model not loaded → 404; unparseable body → 400. Proxy-generated
  errors use real Anthropic error types (`api_error`, `invalid_request_error`,
  …), not an invented `proxy_error`.

`README.md` (repo root) — setup, the worked employee-agent example, the
first-invocation routing check, config table, troubleshooting.
`CLAUDE.md` (repo root) — the boss/employee working agreement, and the code
invariants a change must not break. The repo ships no employee definitions of
its own; team blueprints live in a separate repo.
`tests/smoke_lmstudio.py` — the 8-check smoke test against a real LM Studio
through the proxy; see `tests/README.md` for how to run it.
`requirements.txt` — `requests`, `urllib3 >= 2` (`raw.read1` is a urllib3 2.x
API; on 1.x it raises `AttributeError` *after* the 200 is already on the wire).
LM Studio **>= 0.4.1** is required: `/v1/messages` does not exist before it.

## Verified against mock upstreams

> **These 17 checks are not in this repo.** They ran against a throwaway mock
> upstream during development and were never committed, so nothing re-runs
> them. Read the list as a record of what was once verified, not as coverage
> you still have. That matters most for the streaming-incrementality check: it
> is the only thing that ever caught the `iter_content` buffering bug, and
> `tests/smoke_lmstudio.py` cannot reproduce it — `t2_streaming` drains the
> stream before asserting, so a re-introduced full-buffer regression passes it.

Against that mock upstream, standing in for both backends (17/17):

- Anthropic leg byte-identical; `anthropic-beta` (with OAuth capability),
  `anthropic-version`, `authorization`, `cache_control` all intact.
- LM Studio leg sanitized as described; no `anthropic-*` headers sent.
- Routing fail-closed: `local/` prefix → LM Studio; `claude-*`, unknown and
  bare loaded ids → Anthropic; unparseable body → 400; unloaded `local/` id →
  404. Nothing marked local reaches the Anthropic mock under any of these.
- Chunked request bodies decoded, and the keep-alive connection still usable
  afterwards. Repeated `anthropic-beta` headers survive to the Anthropic leg.
  Credentials stripped on the local leg. Gzip decoded with `Content-Encoding`
  stripped. An upstream that dies mid-stream surfaces as a truncated transfer,
  not a clean end.
- Streaming incremental on both chunked and close-delimited upstreams (0.4s
  upstream gaps preserved). A first implementation using `iter_content` buffered
  the whole response; caught and fixed by this test.
- LM Studio down → 502 in 4ms, no fallback.
- `HEAD /api/hello` warming probe forwarded, no body, no hang.

## Verified against the real stack (2026-09-04)

Run against LM Studio 0.4.x with `qwen/qwen3.8-27b` loaded, through the proxy,
with a live claude.ai subscription.

- **LM Studio accepts the sanitized body.** 8/8 checks — the suite as it
  stood that morning; the two context-guard checks were added later the same
  day, taking it to 10 (see *Context-guard clamp* below). Minimal and streaming
  requests, tool_use and tool_result round trips, and a kitchen-sink body
  carrying `cache_control` at every level, a `thinking` block in assistant
  history, a mid-conversation `role: "system"` entry, every dropped top-level
  field, and a tool whose `input_schema` legitimately declares a property named
  `cache_control` with `required: ["cache_control"]`.
- **The subscription flows through the proxy.** Boss turns route to Anthropic
  and answer normally with no API-key prompt.
- **Subagent frontmatter accepts a custom id** — see claim 3.
- **A local model completes real agentic tool-loop work.** An employee with
  `tools: Read, Edit, Write` fixed two bugs in a Python module over a nine-turn
  tool loop using targeted `Edit` calls, taking the test suite from 1/5 to 5/5.
  Exact-string `Edit` matching held throughout.
- **Fail-closed routing behaves as designed against the real backend:** an
  unloaded `local/<id>` returns `404` naming what is loaded, a bare `local/`
  returns `400`, and no credential header reaches LM Studio.
- **LM Studio's `--parallel` does not divide the context.** At `--parallel 4`
  with `--context-length 42240`, one request of 40,890 input tokens succeeded,
  so each KV slot holds the full configured context. Extra slots cost KV VRAM
  (82% -> 75% of a 24 GB card dropping from 4 slots to 1), not context.
- **The context guard** reads `loaded_context_length` from LM Studio's native
  `/api/v0/models`, estimates request tokens against a moving
  characters-per-token average calibrated from reported `input_tokens`, and
  returns `400` rather than letting a prompt be silently truncated.
- **A full interactive Claude Code session runs through the proxy.** This was
  the last untested path. Boss turns, employee delegations, and Claude Code's
  own background traffic all flowed through a single proxy process for the
  length of a session, with routing correct on every request.
- **An employee authors new files, not just edits.** With `Write` in its
  `tools:` list, an employee created a module from nothing in one tool call.
  Without `Write`, `Edit` alone cannot create a file, so the boss must leave a
  stub behind first.
- **An employee refuses rather than fabricates.** Asked to create a file while
  its `tools:` list lacked `Write`, the local model read the path, found the
  file absent, reported that it had no `Write` tool, and stopped. It did not
  claim success, and did not try to reach the goal some other way. The prompt's
  *stop and say so* and *never claim an edit you did not make* rules held on a
  27B local model under direct pressure to bluff — the failure mode that most
  threatens the whole employee idea.

## Connection-reset and retry fix (2026-09-04)

Two changes to `lmstudio_proxy.py`, both in `ProxyHandler`:

- **A client disconnect no longer raises a traceback out of the handler.**
  `handle_one_request` now catches `BrokenPipeError`/`ConnectionResetError`
  from the base class and closes the connection instead of letting them reach
  `socketserver.handle_error`; the response-head write and the streaming
  relay in `_handle`, and the write in `_send_error`, are wrapped the same
  way. A client going away mid request — an idle keep-alive reset, a
  cancelled generation — is normal traffic, not a server fault, and every
  other exception still prints as before.
- **The Anthropic leg re-dials once on a bare `requests.ConnectionError`.**
  `ANTHROPIC_SESSION` pools connections; the far end can close one while it
  sits idle, and the next request picks the dead socket and fails before any
  response byte arrives. The retry resends the fully-buffered `outbound`
  bytes once, only for the Anthropic leg, and only when the raised exception
  is a `ConnectionError` that is not also a `Timeout` (so a real 300s stall
  isn't paid for twice).

**Why:** a stale pooled keep-alive socket produced a 502 that consumed one of
Claude Code's two SDK-level retries. The proxy now re-dials instantly instead.
Anthropic sees the same number of attempts either way — this is a latency and
retry-budget fix, not a correctness divergence.

**How it was verified:** a four-case throwaway test — retry fires and
succeeds; retry fires and the second attempt also fails, yielding 502 with
error type `api_error`; a `Timeout` does not retry; the local leg does not
retry. All four passed. The script was not committed and is not in `tests/`.
Verified against CPython 3.14.7, requests 2.34.2, urllib3 2.7.0.

**Not verified:** none of this has automated coverage in `tests/`; the retry
path, the context guard, chunked request bodies, header comma-joining, and
credential stripping remain untested there.

## Context-guard clamp (2026-09-04)

One change to `lmstudio_proxy.py`, in the context guard:

- **`max_tokens` is clamped down to the headroom instead of being added to
  the prompt estimate.** The guard now has three outcomes rather than one. If
  the prompt and its `max_tokens` both fit in the usable budget, the request
  is forwarded unchanged. If the prompt fits but `max_tokens` does not,
  `max_tokens` is rewritten to `budget - estimated`, the change is logged to
  stderr, and the request goes on. Only when the prompt itself does not fit,
  or the headroom left is under `LOCAL_CONTEXT_REPLY_FLOOR` — 2048 tokens, a
  source constant and not an environment variable — is the request refused
  with a `400`.

**Why:** the old guard summed the prompt estimate and `max_tokens` and refused
the total, which treats a ceiling on the reply as an allocation of context. It
refused requests that fit: a 29039-token prompt against a 38860-token budget,
refused over 32000 tokens of reply the model was never going to spend.

**Why this does not weaken the guard:** the failure the guard exists to
prevent is invisible — LM Studio drops the front of the prompt on overflow and
nothing in the reply says so. Clamping lowers the reply ceiling and leaves the
prompt bytes byte-identical, and a reply that runs into its ceiling comes back
with `stop_reason: "max_tokens"` and stops mid-sentence, which is visible. The
trade is one-directional. The 2048-token floor exists so that the visible
failure cannot decay into an invisible one: at a 200-token cap an answer reads
like a bad answer rather than an interrupted one.

**Verified 2026-09-04**, against LM Studio with `qwen/qwen3.8-27b` loaded at a
42240-token context, proxy on a scratch port with its stderr captured:

- `tests/smoke_lmstudio.py` 10/10, including the two new checks. The log shows
  no `-> Anthropic` line for any `local/` id in the run.
- **The reported regression, end to end.** The shape that used to `400` — a
  ~29000-token prompt with `max_tokens: 32000` — now returns `200`, logging
  `max_tokens 32000 -> 10063 (prompt ~28797 of 38860 usable)`. The plan
  predicted 29039 → 9821 from the original failure; the difference is
  estimator drift, not behaviour.
- **The clamp line stands alone and prints before that request's routing
  line**, so it must name the model id, and it does.
- **Anthropic leg unaffected** by the `log_message` refactor: a `claude-opus-5`
  request still logs `-> Anthropic`.
- **All five branches offline**, `LOCAL_CONTEXT_TOKENS=42240` with the ratio
  pinned: fits (same object back, no re-encode), clamp (exact headroom, only
  ever lowers, prompt bytes byte-identical, input dict unmutated), the floor
  refusal, the prompt-overflow refusal with its wording intact, and
  `LOCAL_CONTEXT_GUARD=0` leaving `max_tokens` alone. Also that
  `route_request` returns the clamped bytes themselves — the calibration trap.

One measurement worth recording: on that request the estimate was 28797 tokens
against 23026 actually reported by LM Studio, so the estimator ran **25% high**.
That is the safe direction — it clamps harder than necessary — but it means the
headroom a boss can count on is smaller than the true context implies, and it
moves as the ratio calibrates on live traffic.

**Not verified:** that a clamped `max_tokens` is honoured *at* LM Studio — the
acceptance reply ended `end_turn` well short of its ceiling, so the clamp was
never actually struck and `stop_reason: "max_tokens"` is still inferred from
the API contract rather than observed. The floor refusal is covered offline
only, never against the real backend. And the mid-task case — an employee's
growing conversation shrinking the headroom until the session ends on a hard
`400` — remains reasoning, not a measurement.

## Dispatch-time `model:` override (2026-09-04)

A leak this plan had not accounted for, found by using the setup rather than by
testing it.

**What happened.** A local employee was dispatched with the subagent tool's
`model` parameter set — agent type `general-purpose-local`, `model: haiku`.
That parameter outranks the definition's `model: local/qwen/qwen3.8-27b`, so
the task ran on a Claude tier and billed the subscription. The proxy behaved
correctly throughout: it saw `claude-haiku-4-5-20251001`, a legitimate
non-`local/` id, and forwarded it to Anthropic. Nothing in the tool result said
so. The only evidence was the routing line in the log.

**Why the existing caveat missed it.** The plan already recorded that a
*rejected* `model:` frontmatter silently substitutes the inherited model. This
is a different path with the same symptom: here the frontmatter was valid and
honoured, and was simply overridden by a caller-supplied argument that ranks
higher. One is the harness failing to accept an id; the other is the harness
accepting an id the caller did not mean to send.

**Fix, in two layers.** Neither is in this repo — both are user-level, because
the mistake is made at dispatch time by the boss, not by the transport.

- *Doctrine.* The escalation-ladder bullet in `~/.claude/CLAUDE.md` now states
  the consequence rather than only the rule: passing `model:` overrides the
  definition and runs the task on the subscription at Claude prices.
- *Structure.* A `PreToolUse` hook on the subagent tool,
  `~/.claude/hooks/no-local-model-override.py`, wired into
  `~/.claude/settings.json` with an `Agent` matcher. It refuses any dispatch
  pairing a `model:` parameter with an agent type whose definition pins a
  `local/` model. It scans frontmatter under `~/.claude/agents/` and
  `$CLAUDE_PROJECT_DIR/.claude/agents/`, keys on the frontmatter `name:` rather
  than the filename (that is what the agent type resolves against), exempts
  `fork` (which documents `model:` as ignored), and **fails open** on an
  unreadable file, unparseable input, or an unknown agent.

**Verified 2026-09-04:** six unit cases over synthetic hook payloads — the real
mistake blocked, a correct local dispatch allowed, a cloud agent with `model:`
allowed, `fork` with `model:` allowed, an unrelated tool allowed, malformed
stdin allowed; `jq -e` confirming the settings nesting and matcher; a sentinel
prefix proving the hook actually fires on a real dispatch, during which the
employee ran on `local/qwen/qwen3.8-27b` and logged `-> LM Studio`; and the
original mistake re-run and blocked at the tool boundary, with no agent
started. A sweep of the whole log then showed 19 `local/` requests, all 19
`-> LM Studio`, and no `local/` id ever sent to Anthropic.

That same dispatch produced a measurement worth keeping: the employee's
first-turn prompt — system prompt, tool definitions and brief together — came
to ~10130 tokens of a 38860-token usable budget, against ~10366 measured
earlier the same day. That is the fixed overhead a `local/` employee pays
before it reads a single file, and it is the number to re-measure per agent
rather than assume, since it moves with the tool list.

**What it does not cover.** The hook only knows agents whose definition files
it can find on disk under those two roots; an agent defined elsewhere passes
unchecked, as does one whose file it cannot read, since it fails open by
design. It is a guard rail, not a proof. The proxy log remains the proof.

## Not verified

- Whether a `/model` selection of a custom id persists across sessions.
- Whether Claude Code's HTTP client ever sends chunked request bodies (the
  proxy handles them either way).
- Long-horizon behaviour: context exhaustion on a local employee mid-task, and
  whether the sanitizer list stays complete across Claude Code releases.

## Harness behaviour worth knowing

Neither of these is a proxy defect, and neither is fixable from the proxy.

- **Subagent definitions are read at session start.** Editing
  `.claude/agents/*.md` mid-session has no effect on agents spawned in that
  session; they keep the tool list and model the session started with. Restart
  Claude Code after changing an employee. Symptomatically this looks like a
  weak or disobedient local model — an employee insisting it lacks a tool you
  can plainly see in the file — so check this before blaming the model.
- **Claude Code sends background traffic on its own auxiliary model.** A
  session on Opus still shows a steady trickle of a cheaper model in the proxy
  log: conversation titles, topic-change detection, compaction summaries,
  `WebFetch` page processing, and background forks. Some of it fires after
  `/exit`, when nothing is visibly running. This is normal and routes to
  Anthropic like any other non-`local/` request.

  **Do not point that auxiliary model at a `local/` id.** It fires constantly
  and on a schedule you don't control, so it would occupy LM Studio KV slots in
  competition with your employees — including after you think the session has
  ended.

## Known caveats

- Anthropic documents the gateway path but explicitly does not support routing
  Claude Code to non-Claude models through a gateway. A future release could
  change what Claude Code sends and break this.
- LM Studio defaults to a 4096-token context; Claude Code needs far more, so
  the context has to be set at load time to whatever the card can hold
  (`lms load qwen/qwen3.8-27b --context-length 42240 --parallel 4` fills a 24 GB
  card at 82%). That ceiling is fixed once the model is loaded: a task too big
  for it has to get smaller, since there is no headroom to grow the context
  into.
- Local models degrade sharply as tool count grows; employees need narrowed
  `tools:` lists and bounded, fully-specified tasks.
- **A rejected subagent `model:` does not error.** Claude Code runs the subagent
  on the *inherited* model instead, so the proxy sees `claude-*`, correctly
  forwards it to Anthropic, and the work bills to the subscription while the
  user believes it ran locally. Interactive sessions warn; `--print` and
  background sessions do not. Verify by watching the proxy log on the first
  invocation of each new employee.
- **A `model:` passed at dispatch outranks the frontmatter**, with the same
  invisible result, and this one has actually happened. See *Dispatch-time
  `model:` override* above for the incident and the hook that now blocks it.
- **`modelPicker` replaces the built-in lineup** and is honoured only in *user
  or managed* settings — project/local settings ignore it silently. A lineup of
  two local models can remove Sonnet and Opus from `/model`, deleting the boss.
- **`/model` foot-gun.** A declared local id sits in the same picker as Sonnet
  and Opus with nothing marking it employee-only; one keystroke performs the
  whole-session swap this plan explicitly rejects. There is no documented way
  to declare an id as subagents-only.
- **Background traffic still bills the subscription.** Compaction,
  summarization and titles use the small/haiku model and route to Anthropic.
  "The employee runs locally" is not "zero subscription usage".
- **Upgrade risk.** `LOCAL_DROP_FIELDS`/`LOCAL_DROP_TOOL_FIELDS` are a pinned
  denylist against what the docs call an open list, so each Claude Code release
  is a candidate 400 from LM Studio.
- **Collateral of `ANTHROPIC_BASE_URL`.** Remote Control is disabled; voice
  dictation needs a claude.ai identity and stops working; the fast-mode
  availability check and the WebFetch domain safety check call
  `api.anthropic.com` directly and bypass the proxy, so they can report
  connectivity errors while inference is healthy.
