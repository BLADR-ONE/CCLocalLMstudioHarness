# CCLocalLMstudioHarness

A proxy at `ANTHROPIC_BASE_URL` routing each Claude Code request by its `model`
field alone: ids prefixed `local/` go to LM Studio, everything else to
`api.anthropic.com`. That lets a **subagent** run on a local model with real
tool access while the main session stays on Claude and on the user's claude.ai
subscription. Routing fails **closed** — the prefix is the only thing reaching
LM Studio, and nothing marked `local/` is ever forwarded to Anthropic.

## The boss and the employees

The main conversation is the **boss**; every subagent it spawns is an
**employee**, and the point of this proxy is that an employee can run on a
local model with real tool access. The delegation doctrine itself — briefing,
verification, escalation — is general and lives in the user-level
`~/.claude/CLAUDE.md`, which loads alongside this file. Three of its rules
take concrete values here:

- **An employee is a subagent whose `model:` carries the `local/` prefix.**
- **The concurrency ceiling is one** — dispatch here is sequential. LM Studio's
  KV slots (`--parallel`, 1 here as of 2026-09-14) are the hardware ceiling
  and sit above the policy one: a queued request sends no bytes while it waits
  and can hit the proxy's 300s read timeout before it ever starts.
- **The proxy's context-guard `400`** is the context-overflow refusal that
  counts as a measurement, not a failure. An oversized `max_tokens` is clamped
  down and logged instead of refused, so a `400` means the prompt itself
  doesn't fit (`... does not fit`) or leaves under 2048 tokens for the reply
  (`... leaves no room for a reply`).

### Team blueprints do not live here

This repo is the **transport**, and ships no roster: no cast of employees, no
specialities, no division of labour. Those blueprints are backend-independent
and live in a separate repo. Don't add definitions under `.claude/agents/` here
to demonstrate the setup — an example employee becomes one people actually run,
pinned to a model they don't have loaded. The README's *Hiring an employee*
section is the demonstration, and it stays prose.

## Running and testing

```
pip install -r requirements.txt     # urllib3 >= 2 is mandatory, not advisory
python3 lmstudio_proxy.py           # from the repo root; leave it running
export ANTHROPIC_BASE_URL=http://127.0.0.1:8787 && claude
```

That is the whole client setup — no settings file, no custom-model env var. The
proxy logs one routing decision per line to stderr, plus a line whenever the
context guard clamps `max_tokens`; there is no verbosity flag.

```
python3 tests/smoke_lmstudio.py qwen/qwen3.8-27b    # id WITHOUT the local/ prefix
```

Needs LM Studio >= 0.4.1 running with that model **loaded**, *Require
Authentication* off, and the proxy up. Exit `0` pass, `1` fail, `2` no model id.

**The startup banner's `LM Studio has loaded:` line does not mean what it says.**
It is built from `/v1/models`, which lists every **downloaded** model and carries no
state field at all. `/api/v0/models` is the endpoint that reports
`state: loaded|not-loaded` and `loaded_context_length`. This wording has already
misled a reader into believing six models were loaded when only one was, so anything
that needs real loaded state must read `/api/v0/models`.

Know the gaps before leaning on it. It covers the **local leg only** —
sanitizing, and the 404/400 refusals; three checks read LM Studio directly.
**Nothing tests that a `claude-*` id reaches Anthropic**: the log is the only
evidence of routing, and `-> LM Studio` appears only for the checks actually
forwarded. The ones refused inside `route_request` — an unknown `local/` id, a
bare `local/` prefix — never reach the routing log at all; they print an
`ERROR` line from `_send_error`. `t2_streaming` drains the stream before
asserting, so **a re-introduced buffering regression still passes it** — verify
streaming by hand, watching tokens appear progressively. The context guard is
covered only for the clamp: that an oversized `max_tokens` is clamped rather
than refused, and that a prompt that doesn't fit is still refused. The
`LOCAL_CONTEXT_REPLY_FLOOR` path is not — it is only exercised offline. Chunked
request bodies, header comma-joining and credential stripping have no coverage
at all, and the 17-check mock suite `docs/plan.md` credits is not in this repo.

## Invariants a "cleanup" would silently break

All deliberate, all load-bearing, all look tidyable. Read the comment above the
code before touching any of it.

- **`raw.read1()`, never `iter_content`** — the latter blocks until its buffer
  fills, which buffers SSE: sessions stall and keep-alive pings are lost. This
  is why `urllib3 >= 2` is gated at startup.
- **`cache_control` is stripped at block level only**, never recursively by key
  name — a tool `input_schema` may legitimately declare a property so named.
- **Repeated headers are comma-joined, not last-wins.** `dict(self.headers)` is
  the obvious cleanup and it strips `anthropic-beta` capabilities whose body
  fields remain. Fails as a `401` on the Anthropic leg, which no test covers.
- **`anthropic-beta`/`anthropic-version` are deliberately not hop-by-hop** —
  `anthropic-beta` carries the OAuth capability subscription auth requires.
  They are stripped on the local leg only.
- **`/v1/models` is fetched outside the cache lock**, non-blocking, one in
  flight. Nothing rescues a pre-header stall on an `ANTHROPIC_BASE_URL`
  connection, so a hung LM Studio must never serialize other requests behind it.
- **`allow_redirects=False`** at all three sites — a redirect replays the
  credential at the target and turns a POST into a bodiless GET returning 200.
- **`local_model_for()` returns `None` ≠ `""`** — `None` is "not local", `""` a
  bare prefix. One falsy test sends `model: "local/"` to Anthropic, the exact
  failure the design forbids.
- **A mid-stream error omits the terminating chunk** and drops the connection.
  A `finally:` that writes it makes every truncated response look complete.
- **`decode_content=True`, the stripped `content-encoding`/`content-length`,
  and chunked re-framing under `protocol_version = "HTTP/1.1"` move together.**
- **Error bodies use real Anthropic error types** — Claude Code's recovery
  matches on the string; an invented one disables it.
- **Strip-sets must be lowercase** — the test is `key.lower() in skip`, so a
  capitalised entry silently never matches.
- **`sanitize_for_lmstudio()` never mutates its input**; `route_request` reads
  the original payload afterwards.
- **`_USAGE_RE` needs its trailing `[^\d]`** — without it a chunk boundary
  inside the number matches a truncated count and poisons calibration.
- **A failed model-list fetch still stamps the cache, and `ok` records whether
  it succeeded.** Strict mode 404s only when `ok`, so a briefly-down LM Studio
  doesn't 404 everything.
- **The Anthropic leg re-dials once on a bare `ConnectionError`.** A pooled
  keep-alive socket the far end closed fails before any response byte; the
  retry is safe only because `outbound` is fully buffered and the `except`
  fires only when `session.request()` itself raised. `ConnectTimeout`
  subclasses both `ConnectionError` and `Timeout`, so the `Timeout` exclusion
  is what keeps a real 300s stall from being paid twice.
- **`cfg = get_config()` must be the first statement in any function that
  reads it.** `route_request`'s `if not body:` early return reads `cfg`, and a
  name assigned anywhere in a Python function is local throughout it — a
  snapshot placed below that return left it unbound, so bodiless requests
  raised `UnboundLocalError`, which `_handle_inner` does not catch, and the
  client got no HTTP response at all. A real regression, caught in
  certification.
- **`max_tokens` is clamped down to the headroom, never added back into
  `needed`.** It is a ceiling on the reply, not an allocation, and summing it
  with the prompt refuses requests that fit: a 29039-token prompt in a
  38860-token budget, refused over 32000 tokens of reply the model was never
  going to spend. The guard refuses only when the prompt alone doesn't fit, or
  when what's left is under `LOCAL_CONTEXT_REPLY_FLOOR`. The clamped value must
  be re-encoded into `outbound` itself, not a new name — `_handle` sends that
  object and then calibrates the token estimator from `len(outbound)`, so a
  clamp bound elsewhere skews chars-per-token for the process lifetime by a few
  bytes nobody would ever look at.

## Navigating the code

`lmstudio_proxy.py` is one file, no package. Its module docstring is the design
in 30 lines — read that first. Then config and constants; `lmstudio_model_ids()`
/ `lmstudio_context_lengths()` for cached LM Studio state; the `_clean_*` /
`_sanitize_*` / `sanitize_for_lmstudio()` chain for the local-leg body
transform; `local_model_for()` and `route_request()` for routing; and
`ProxyHandler._handle()` for read → route → forward → relay.

It is path- and method-agnostic: it forwards `target + self.path` for all seven
methods and special-cases no endpoint, so a bodiless request goes to Anthropic
by definition. Its nine environment variables are read at import — with the
same coercions — into a frozen `Config` dataclass, and `python3 lmstudio_proxy.py`
behaves exactly as before. The live config can be swapped at runtime:
`get_config()` returns it lock-free, so a reader must snapshot it **once per
function** — calling it twice in one function could straddle a swap and mix one
field from before with one from after. `set_config(cfg)` swaps it atomically;
when `lmstudio_base_url` changes it also clears the model-id cache, the
context-length cache and the chars-per-token calibration, because those caches
record nothing about which instance they were fetched from and strict routing
would otherwise decide against the previous instance's model list for up to
`MODELS_CACHE_TTL` seconds. `LOCAL_MODEL_STRICT` and `LOCAL_CONTEXT_GUARD` are
off for exactly `0`, `false`, `no`, **case-sensitively**. `default_chars_per_token`
and `local_context_reply_floor` are `Config` fields with no environment
variable; the documented count of **nine** env vars is unchanged. The drop lists are
source constants, not env vars, and there are three — top-level fields
(`LOCAL_DROP_FIELDS`), per-tool schema fields (`LOCAL_DROP_TOOL_FIELDS`),
content-block types (`LOCAL_DROP_BLOCK_TYPES`). `Extra inputs are not
permitted` from LM Studio means a name belongs in one of them; the wrong list
either does nothing or corrupts the body.

## Programmatic use

The API a GUI (or any embedding program) would consume:

- **`Config`, `Config.from_env(env=None)`, `get_config()`, `set_config(cfg)`** —
  the runtime config API; see the paragraph above in "Navigating the code" for
  the snapshot-once-per-function rule and the cache-clearing on swap.
- **`add_log_sink(sink)` / `remove_log_sink(sink)`** — subscribe to log lines.
  `sink(ts, text)` receives the wall time and the message **without** the
  `[proxy] ` prefix. Sinks are called from proxy worker threads, so a GUI sink
  must marshal onto its own thread rather than touching widgets directly. A
  sink exception is swallowed — a broken console must never break the proxy.
  stderr output is unchanged and byte-identical either way.
- **`ProxyServer(host=None, port=None)`** — constructing it **binds the port**,
  so a conflict raises at construction and `.address` is valid before
  `.start()`; pass port 0 to let the OS choose and read the real port back.
  Methods: `.start()`, `.stop(timeout=5.0)`; properties `.address`, `.running`.
  `stop()` is idempotent and **always** releases the listening socket,
  including when the server was never started — returning early there would
  report success while leaking the port. A stopped instance is spent:
  `start()` on one raises `RuntimeError`, so construct a new one.
- **Caution**: `daemon_threads` is inherited `True` from `ThreadingHTTPServer`,
  so `stop()` during an active streamed response kills that response abruptly.
  That is intended — a user pressing Stop wants the proxy down — but it is
  real behaviour worth stating.

## House rules

- **Never set `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN`**, and never
  suggest it: either switches Claude Code off the subscription onto per-token
  billing, the outcome this project exists to avoid. An `apiKeyHelper` or an
  admin-distributed credential does the same.
- **The proxy log is the only proof of where a request went** — not the model
  id in frontmatter, not the absence of an error. It goes to the terminal
  running the proxy, which you cannot read: on an employee's first run, ask the
  user to confirm the line says `-> LM Studio`. To read it yourself for the
  rest of a session, have the user restart the proxy as
  `python3 -u lmstudio_proxy.py 2>&1 | tee -a ~/.claude/lmstudio-proxy.log`.
  Both flags are load-bearing: without `-u` Python block-buffers stderr into a
  pipe and the log lags kilobytes behind, and without `-a` every proxy restart
  truncates the file — which destroys exactly the evidence the log exists to
  hold, and restarts are routine, since the environment variables are read at
  import.
- **Never pass `model:` when dispatching a local employee.** It outranks the
  definition's `local/` id, so the work runs on the subscription while the
  proxy — correctly — forwards it to Anthropic. This happened on 2026-09-04. A
  user-level `PreToolUse` hook now blocks it, but that hook fails open, so the
  rule still stands: dispatch with the agent type alone. See `docs/plan.md`.
- **`[claude-code:unrecognized_model]` for a `local/` id is cosmetic
  telemetry**, not a rejection. The request proceeds intact. Don't "fix" it.
- **Nothing sets reasoning to "off" on the local leg — the field is deleted.**
  Claude Code carries reasoning effort in the top-level `output_config`, which
  is listed in `LOCAL_DROP_FIELDS` (`lmstudio_proxy.py:102-105`) and stripped
  by `sanitize_for_lmstudio()` (`lmstudio_proxy.py:444`), so LM Studio falls
  back to its own default. A dev-console line reporting reasoning off is
  reporting an absence, not a value the proxy sent. `effort:` in a local
  employee's frontmatter therefore has no effect here: its reasoning effort is
  whatever the **loaded model's** setting in LM Studio says (*Inference →
  Custom Fields → Reasoning Effort*), the only mechanism LM Studio documents
  as honoured. Verified against source 2026-09-04. **Unverified**: LM Studio's
  Anthropic-compat `/v1/messages` documentation lists no reasoning parameter
  at all, so there is no known field to translate `output_config.effort` into.
  Don't un-drop `output_config` to try — that is the exact failure the drop
  list exists to prevent.
- **Don't chase `api.anthropic.com` connectivity errors as proxy bugs** — the
  fast-mode and WebFetch safety checks call Anthropic directly, bypassing it.
- **Docs here state what was verified, when, and against what**, and mark the
  rest unverified. Match that: don't promote a caveat to a guarantee, and date
  new claims.
