> **Historical document — superseded.** This describes the state of the code
> and docs *before* the fixes, as of 2026-09-03. Every finding below has since
> been resolved; it is kept as a record of the review, not as an open list.
> For current status see [`plan.md`](plan.md).

# Adversarial review of the LM Studio proxy — findings and fix list

Handoff document. Written 2026-09-03 after an adversarial review of `plan.md`
and `lmstudio_proxy.py`. Nothing in this list has been fixed yet.

## Project in one paragraph

Claude Code, running on the user's claude.ai **subscription**, is the **boss**:
it plans and delegates and intervenes only when needed. Local LM Studio models
are the **employees**: real Claude Code subagents, with real tool access, doing
the actual file edits. `lmstudio_proxy.py` sits at `ANTHROPIC_BASE_URL` and
routes by model id — local ids to LM Studio at `127.0.0.1:1234`, everything
else to `api.anthropic.com`. Rejected alternatives: whole-session swap to LM
Studio, an MCP delegate tool, a second harness driven by shell commands.

## Repo state

All files untracked; the only commit is the initial `.gitattributes`.

| File | State |
|---|---|
| `lmstudio_proxy.py` | Works on the happy path. Defects below, none fixed. |
| `README.md` | Setup instructions. Contains two wrong claims (F1, F3). |
| `plan.md` | The plan. Claims 3, 4, 5, 6 need the corrections below. |
| `requirements.txt` | `requests`, unpinned — needs a urllib3 2.x floor (S11). |
| `__pycache__/` | Untracked build artifact; add a `.gitignore`. |

Provenance note: findings marked **[confirmed]** were verified directly in the
code or in Anthropic's docs during the session. Findings marked **[reviewer]**
come from the review agent's test output against a local mock; they are
specific and reproducible but were not independently re-run.

## Fatal

### F1. README's `modelPicker` block is wrong and is the only path to >1 employee
`README.md:62-71` tells the user to put a bare array under `modelPicker` in
project `.claude/settings.json`. Two defects:

- **Wrong schema.** It is an object with an `options` array and an optional
  `replaceBuiltInOptions` boolean, not a bare array.
- **Wrong file.** The settings reference lists `modelPicker`'s scope as *user
  or managed*; project and local settings ignore it, silently. **[reviewer]**

Worse, a `modelPicker` lineup **replaces the built-in lineup** — confirmed
directly in the docs: *"Its entry says which rows the picker keeps when that
lineup replaces the built-in one."* A list of two local models could remove
Sonnet/Opus from `/model` — deleting the boss. **[confirmed]**

`ANTHROPIC_CUSTOM_MODEL_OPTION` declares exactly one id, so until this is
fixed there is no working documented path to more than one employee.

### F2. Chunked request bodies are dropped, misrouted, and desync the connection
`lmstudio_proxy.py:153-154` reads the body by `Content-Length` only:

```python
length = int(self.headers.get("Content-Length", 0) or 0)
body = self.rfile.read(length) if length else b""
```

With `Transfer-Encoding: chunked` the body becomes `b""`, `_route` finds no
`model` and sends the request **to Anthropic**, and the unread chunk framing
stays in the socket to be parsed as the next request line. Reviewer's test: two
responses on one keep-alive connection, both 400, and the second real request
never answered. **[confirmed by code reading; failure mode reviewer]**

### F3. "Never silently falls back to Claude" is false — bare ids fail open
`lmstudio_proxy.py:76-84`. `lmstudio_model_ids()` returns an **empty set**
whenever LM Studio is unreachable or slow (`:66-71`), so a bare loaded id like
`qwen3-coder` routes to `api.anthropic.com` with the full conversation.
Reviewer's test: a payload marked `LOCAL-ONLY-BARE` arrived at the Anthropic
mock with LM Studio down. **[confirmed by code reading]**

Fires in normal use: LM Studio not started yet; model unloaded or swapped;
within 30s of the cache being primed at startup (`:234`); LM Studio too busy to
answer `/v1/models` inside the 5s timeout.

The no-fallback promise (`README.md:96-98`, `plan.md:82-83`) holds only for
`local/`-prefixed ids — half the documented routing table.

## Serious

| # | Location | Problem |
|---|---|---|
| S1 | `:62-73` | `_models_lock` is held across a 5s network call, so every non-`claude` request serializes behind a hanging LM Studio. Reviewer measured 8 concurrent requests each blocked 65s. Compounding: the docs say the first-byte deadline does **not** run on `ANTHROPIC_BASE_URL` connections, so nothing rescues a pre-header stall. |
| S2 | `:185-200`, `:166` | Only `BrokenPipeError`/`ConnectionResetError` are caught. A mid-stream `ReadTimeoutError` kills the thread and leaves a truncated chunked body with no terminating chunk. The 300s read timeout also races Claude Code's own 300s byte watchdog for the same event. |
| S3 | `:163-167` | `requests.request` defaults to `allow_redirects=True`: a 302 turns a POST into a bodiless GET and returns 200 to the client, and replays `Authorization` to the redirect target. Claude Code's own posture is the opposite — it treats any redirect on `/v1/models` as failure so the credential can't leak. |
| S4 | `:157-160` | Only `anthropic-beta`/`anthropic-version` are dropped on the local leg, so the **claude.ai OAuth bearer and `x-api-key` are forwarded to LM Studio**. Strip them. Also: if LM Studio has *Require Authentication* on, it will reject that bearer and the local leg 401s for a reason the README doesn't explain. |
| S5 | `:87-93` | `_strip_cache_control` deletes any key named `cache_control` at any depth — including inside `tools[].input_schema` and inside prior `tool_use` arguments. Reviewer produced a schema with `required: ["cache_control"]` and no such property. Strip at block level (system blocks, message content blocks, tools' top level), not by key name everywhere. |
| S6 | `:50, 104-117` | Sanitizer misses what will most likely break LM Studio: `{"type":"thinking",...}` **content blocks** in assistant messages (the top-level parameter is dropped, the blocks it produced are not), and `role: "system"` entries in `messages` — which the gateway protocol doc explicitly says Claude Code sends mid-conversation. Also `service_tier`, `mcp_servers`, `tool_reference`, `container`. |
| S7 | `:202-211` | Claude Code's capability-degradation retry matches on the **upstream's error wording**. LM Studio's wording won't match Anthropic's, so "retry and disable the rejected capability" never fires on the local leg — every such rejection is a hard failure. Separately, the proxy's own `{"type":"error","error":{"type":"proxy_error"}}` envelope is exactly the wrapping the docs warn breaks the recovery path; it carries no `capability_rejected:` token and `proxy_error` is not an Anthropic error type. |
| S8 | design | Per the subagent docs, a rejected `model:` value does **not** error — Claude Code runs the subagent on the **inherited model**. So if `local/qwen3-coder` is ever rejected, the employee silently runs on the boss's Claude model, the proxy sees `claude-*`, and the work bills to the subscription while the user believes it ran locally. Interactive sessions warn; `--print` and background sessions do not. |
| S9 | `:163` | `requests.request()` opens a fresh `Session` — and a fresh TCP+TLS handshake to `api.anthropic.com` — on every message, and closes it while the streamed body is still being read. Use one module-level `requests.Session`. |
| S10 | `:160` | `{k: v for k, v in self.headers.items()}` collapses repeated headers to the last value. Reviewer sent two `anthropic-beta` headers; upstream saw one. The docs say forward it verbatim; dropping half strips capabilities while their paired body fields remain, which the docs call the recipe for hard 400s. |
| S11 | `requirements.txt`, docs | No LM Studio version floor — `/v1/messages` exists only from **LM Studio 0.4.1**; on 0.3.x every local request 404s. And `raw.read1()` (`:190`) is a urllib3 **2.x** API; on an older resolution it raises `AttributeError` *after* `200 OK` and `Transfer-Encoding: chunked` are already on the wire. Verified working on urllib3 2.7.0 / requests 2.34.2. |
| F4 | `:139-143` | Malformed or non-UTF-8 bodies set `payload = None`, so a request declaring `local/...` routes to Anthropic anyway. Same fail-open polarity as F3. |

## Minor

`:172-176` duplicate `Date`/`Server` headers (RFC 9110 singleton fields) ·
`:153` non-numeric `Content-Length` raises an unhandled `ValueError` and the
connection dies with no response · `:213-229` no `do_OPTIONS` → 501 ·
`:160` proxy answers `100 Continue` itself *and* forwards the consumed `Expect`
header · `:96-101` `_flatten_system` silently discards non-text system blocks
and returns `""` if none are text · `:146` `json.dumps` defaults to
`ensure_ascii=True`, inflating non-ASCII local bodies · `:154` whole body
buffered and re-serialized (16MB request worked, at 2-3x peak memory) ·
`:82` `"claude" in model.lower()` permanently blocks any locally-loaded model
with "claude" in its name · `:234` cache primed at startup, so a proxy started
before LM Studio misroutes bare ids for 30s · `README.md:120` troubleshooting
references `chunk_size=None`, a string no longer in the code · `:67, :163`
both legs honour `HTTP_PROXY`/`HTTPS_PROXY` via requests' `trust_env`, so LM
Studio traffic can traverse a corporate proxy unless `no_proxy` covers
127.0.0.1.

## What held up under attack

Streaming is genuinely incremental on both chunked and close-delimited
upstreams, with the terminating chunk correct. The Anthropic leg is
byte-identical with `anthropic-beta`, `anthropic-version`, `authorization` and
`cache_control` intact. Prompt caching is clean (byte-identical body,
attribution block untouched and first). Gzip upstreams decode with
`Content-Encoding` properly stripped. 20 concurrent requests with zero
failures; 8MB response and 16MB request pass through; client disconnect
mid-stream leaves the proxy responsive; HEAD/204/304 correctly bodyless;
upstream 4xx/5xx bodies forwarded byte-identically; `sanitize_for_lmstudio`
does not mutate its input.

## Claims verdict (against `plan.md`)

| Claim | Verdict |
|---|---|
| 1. Subscription survives when only `ANTHROPIC_BASE_URL` is set | **VERIFIED.** *"Setting only that variable, without a gateway credential, doesn't replace the subscription... a saved claude.ai login remains the active credential, so its usage limits and billing apply."* Add: an admin-distributed credential or `apiKeyHelper` has the same effect as a shell export; Remote Control and voice dictation break regardless. |
| 2. `anthropic-beta` must be forwarded verbatim | **VERIFIED**, and the implementation is correct. |
| 3. Custom ids declared, frontmatter validated against them | **SPLIT.** Custom-id declaration verified (*"Claude Code skips validation for the model ID set in `ANTHROPIC_CUSTOM_MODEL_OPTION`"*), and subagent frontmatter does support custom ids. But **no source says frontmatter is validated against declared ids** — the only documented subagent-model validation is against `availableModels`, and its failure mode is silent substitution to the inherited model (S8), not an error. Both doc examples of a custom id contain `claude`; `local/qwen3-coder` is untested by any primary source. |
| 4. Gateway `/v1/models` discovery unusable here | **Right conclusion, incomplete reasoning.** Two stronger reasons omitted: discovery is **off by default** (needs `CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY=1`), and it keeps only ids containing `claude` or `anthropic`, so `local/qwen3-coder` would be filtered out anyway. |
| 5. Streaming must not be buffered | **VERIFIED but incomplete.** There are four timers, not one; the first-byte deadline does **not** run on `ANTHROPIC_BASE_URL` connections (see S1); the byte watchdog is 180s direct, 300s elsewhere. |
| 6. Error bodies forwarded unmodified | **VERIFIED, with an omission that undermines the local leg** — see S7. Also: Claude Code does *not* retry context-management or tool-schema rejections; those 400s reach the developer. |
| 7. `system` array must reach Anthropic unchanged | **VERIFIED**, implementation correct. Note `_flatten_system` deliberately violates this on the local leg (correct there), which means the attribution block's text is prepended into LM Studio's prompt and eats local context. |
| 8. Stricter backends reject Anthropic-only fields | **UNVERIFIABLE for LM Studio.** The `Extra inputs are not permitted` wording is documented for Bedrock and Vertex, not LM Studio, whose `/v1/messages` docs say **nothing** about field strictness. The plan asserts as fact a behaviour no primary source establishes for the actual backend. |

## Design-level problems

- **Fail-open polarity is backwards.** Every path where the model id is absent,
  unparseable, or a bare id with stale loaded-state resolves to Anthropic
  (F2, F3, F4). The direction that costs money and ships the conversation
  off-machine should be the one that requires an explicit signal. `local/`-
  prefixed traffic should be the only thing that can reach LM Studio, and an
  unresolvable local id should error rather than fall through.
- **`/model` foot-gun.** `ANTHROPIC_CUSTOM_MODEL_OPTION` puts the local id in
  the same picker as Sonnet and Opus with nothing marking it employee-only.
  One keystroke swaps the boss onto a local model — the exact outcome
  `plan.md` lists as an explicitly rejected alternative.
- **Background traffic still bills the subscription.** Compaction,
  summarization and titles use the small/haiku model and route to Anthropic.
  "Employee runs locally" does not mean "zero subscription usage"; the README
  should say so.
- **Upgrade risk.** `LOCAL_DROP_FIELDS`/`LOCAL_DROP_TOOL_FIELDS` are a pinned
  denylist against what the docs explicitly call an open list, so each Claude
  Code release is a candidate 400 from LM Studio. The `"claude" in model` safety
  net holds only because every current Anthropic id is `claude-*` — a naming
  convention, not a contract.
- **Collateral the README doesn't disclose.** Remote Control is disabled while
  `ANTHROPIC_BASE_URL` points at a non-Anthropic host; voice dictation depends
  on a claude.ai identity; the fast-mode availability check and the WebFetch
  domain safety check call `api.anthropic.com` directly and bypass the proxy
  entirely, so they can report connectivity errors while inference works.

## Do this first (5 minutes, blocks everything else)

Create one subagent with `model: local/<id>` and `tools: Read`, invoke it, and
watch the proxy log. If its request lands on Anthropic instead of LM Studio,
the frontmatter id was rejected and silently fell back to the inherited model
(S8) — in which case the whole per-subagent routing approach needs rethinking
before any of the fixes below matter. Both of Anthropic's documented custom-id
examples contain `claude` in the string; if `local/...` is rejected, try an id
like `claude-local-qwen3` and see whether the prefix is what's being refused.

## Fix order

1. **Invert the fail-open polarity.** Only `local/`-prefixed ids reach LM
   Studio; an unresolvable local id returns an error instead of falling through
   to Anthropic. Fixes F3 and F4 and removes the class.
2. **Credentials and framing.** Strip `authorization`/`x-api-key` on the local
   leg (S4); read chunked request bodies (F2); move the `/v1/models` call out of
   the lock (S1).
3. **Sanitizer.** Narrow `cache_control` stripping to block level (S5); add
   `thinking` content blocks and `role: "system"` message entries (S6).
4. **Robustness.** Catch mid-stream read timeouts (S2); `allow_redirects=False`
   (S3); module-level `Session` (S9); preserve repeated headers (S10); pin
   urllib3 >= 2 and document LM Studio >= 0.4.1 (S11); handle a non-numeric
   `Content-Length`.
5. **Docs.** Fix the `modelPicker` section (F1), delete the false no-fallback
   claim, disclose background-traffic billing and the Remote Control /
   fast-mode / WebFetch caveats, and fix the stale `chunk_size=None` line.
6. Optional but worth it: drop the proxy's error envelope in favour of
   forwarding LM Studio's own error body, or add a `capability_rejected:` token
   so Claude Code's recovery path still works (S7).

## Still unknown

- Whether real LM Studio accepts the sanitized body, and whether it rejects
  `role: "system"` messages or `thinking` blocks. LM Studio was not running
  during the review, so the entire local leg is untested against the real thing.
- Whether a real subscription flows through the proxy in practice (claim 1 is
  doc-backed only; no request was ever sent to `api.anthropic.com`).
- Whether Claude Code's HTTP client ever actually sends chunked request bodies
  (F2 is a real defect either way).
- Whether a `/model` selection of a custom id persists across sessions.

## Reference URLs

- https://code.claude.com/docs/en/llm-gateway — subscriptions and gateways
- https://code.claude.com/docs/en/llm-gateway-protocol — headers, streaming, feature pass-through
- https://code.claude.com/docs/en/llm-gateway-connect — per-developer setup, troubleshooting
- https://code.claude.com/docs/en/model-config — custom model options, `modelPicker`
- https://code.claude.com/docs/en/settings-reference#modelpicker — schema and scope
- https://code.claude.com/docs/en/sub-agents — frontmatter, model resolution
- https://lmstudio.ai/docs/developer/anthropic-compat/messages — LM Studio `/v1/messages`
- https://lmstudio.ai/blog/claudecode — 0.4.1 announcement, setup
