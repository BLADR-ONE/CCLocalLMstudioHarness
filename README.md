# CCLocalLMstudioHarness

Adds LM Studio's local models to Claude Code as selectable models, so Claude
can be the **boss** — planning and delegating on your claude.ai subscription —
while local models are the **employees**: real Claude Code subagents, with real
tool access, doing the actual file edits and commands.

No MCP server, no second harness driven by shell commands. A small proxy sits
between Claude Code and Anthropic and routes purely by model id, and it fails
**closed**:

| Model id in the request | Goes to |
|---|---|
| `local/<id>` | LM Studio at `127.0.0.1:1234`, as `<id>` |
| `local/<id>` that LM Studio doesn't have | `404` from the proxy — never Anthropic |
| a request body the proxy can't parse | `400` from the proxy — never Anthropic |
| anything else (`claude-sonnet-5`, a bare `qwen3-coder`, ...) | the real `api.anthropic.com`, untouched |

The `local/` prefix is the **only** thing that can send a conversation to LM
Studio. A bare model id — even one LM Studio currently has loaded — goes to
Anthropic. That asymmetry is deliberate: the direction that costs money and
ships your conversation off-machine has to be asked for explicitly, and
nothing you *did* mark local is ever quietly re-routed to Anthropic instead.

## Your subscription keeps working

This is the part that makes the setup worth doing, and it's
[documented behaviour](https://code.claude.com/docs/en/llm-gateway#subscriptions-and-gateways):
setting **only** `ANTHROPIC_BASE_URL`, with **no** credential variable, does not
replace your subscription — your saved claude.ai login stays the active
credential and its limits and billing apply.

> **Do not set `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN`.** Either one
> switches Claude Code to per-token API billing and your subscription stops
> being used. If they're already in your shell profile, unset them for this
> session.

The proxy forwards `anthropic-beta` verbatim for exactly this reason: under
subscription auth that header carries an OAuth capability the upstream
requires, and stripping it turns every request into a `401`.

> **"Employee runs locally" is not "zero subscription usage".** Claude Code's
> background traffic — conversation compaction, tool-result summarization,
> conversation titles — runs on the small/haiku model, carries no `local/`
> prefix, and therefore routes to Anthropic and bills your subscription. So
> does everything the boss session itself does. Delegating to a local employee
> saves you the employee's tokens, not the session's.

Two other things behave the same way whether or not you set a credential: an
admin-distributed credential or an `apiKeyHelper` in your settings has exactly
the same subscription-replacing effect as exporting `ANTHROPIC_API_KEY`. Check
for both before blaming the proxy for a billing change.

## What else changes when `ANTHROPIC_BASE_URL` is set

Pointing `ANTHROPIC_BASE_URL` at a non-Anthropic host has collateral effects
that have nothing to do with this proxy and that the proxy cannot fix:

- **Remote Control is disabled** for the whole session.
- **Voice dictation** depends on a claude.ai identity and stops working.
- The **fast-mode availability check** and the **WebFetch domain safety check**
  call `api.anthropic.com` *directly*, bypassing the proxy entirely. They can
  report connectivity errors while inference through the proxy is perfectly
  healthy — don't chase those as proxy bugs.

## Setup

0. **LM Studio 0.4.1 or newer is required.** The Anthropic-compatible
   `/v1/messages` endpoint this proxy talks to only exists from 0.4.1; on 0.3.x
   every local request comes back `404`.
1. Install the dependencies:
   ```
   pip install -r requirements.txt
   ```
   `urllib3 >= 2` is not optional: the streaming relay uses `raw.read1()`,
   which is a urllib3 2.x API. On urllib3 1.x the proxy refuses to start.
2. Load a model in LM Studio **with a big context window**. LM Studio defaults
   to 4096 tokens; Claude Code's system prompt and tool schemas need far more.
   Set it once at load time to as much as your VRAM allows, then stop — this is
   a ceiling your card fixes, not a dial you turn up later:
   ```
   lms server start --port 1234
   lms load qwen/qwen3.8-27b --context-length 42240 --parallel 4
   ```
   Pick a model actually trained for tool calling, or the employee will spin
   without doing anything: Qwen3-Coder class, `glm-4.7-flash`,
   `devstral-small-2:24b`. A ~30B MoE is the sweet spot on a 24 GB card.

   **On `--parallel`:** it allocates N independent KV-cache slots sharing one
   copy of the weights — not N copies of the model, and *not* a division of your
   context. Measured on 2026-09-04: at `--parallel 4` with
   `--context-length 42240`, a single request of 40,890 input tokens succeeded,
   so each slot gets the full configured context. What extra slots do cost is KV
   VRAM (82% → 75% of a 24 GB card going from 4 slots to 1).

   This setup keeps **4 slots**, deliberately. The VRAM the other three slots
   occupy is worth only about 3k more tokens of context here, and 3k tokens
   changes nothing about which tasks fit — while four slots is the difference
   between four employees working at once and three of them waiting. The card
   is full at `--parallel 4` with a 42240-token context; that is the
   configuration, not a starting point.

   Note that `--parallel 1` makes concurrent employees *queue*, not fail, and a
   queued request sends no bytes while it waits — so it can hit the proxy's 300s
   read timeout before it ever starts. If you want employees to run one at a
   time, instruct the boss to delegate serially rather than relying on the
   queue.
3. Start the proxy and leave it running:
   ```
   python3 lmstudio_proxy.py
   ```
   It prints which models LM Studio has loaded, then logs every routing
   decision.
4. In the shell you launch `claude` from:
   ```
   export ANTHROPIC_BASE_URL=http://127.0.0.1:8787
   claude
   ```

   That is the whole required setup. **No custom-model env var is needed**, and
   no settings file. Each employee names its own model in its subagent
   frontmatter (see *Hiring an employee*), so there is no limit on how many
   local models you use and no shared declaration to keep in sync.

   Verified on 2026-09-04 against LM Studio 0.4.x with `qwen/qwen3.8-27b`:
   routing is byte-for-byte identical whether or not
   `ANTHROPIC_CUSTOM_MODEL_OPTION` is set.

   ### Expect one scary-looking log line

   The first time a subagent runs on a local model, Claude Code prints:

   ```
   [claude-code:unrecognized_model] {"model":"local/qwen/qwen3.8-27b","query_source":"agent:custom:local-employee"}
   ```

   **This is cosmetic telemetry, not a rejection.** The request proceeds with
   the id intact and arrives at LM Studio. Confirm it in the proxy log, which
   is the only source of truth about where a request actually went:

   ```
   [proxy] /v1/messages?beta=true  local/qwen/qwen3.8-27b -> LM Studio
   ```

   ### Optional: put a local model in the `/model` picker

   You do **not** need this to run employees. Use it only if you deliberately
   want to switch a *whole session* onto a local model:

   ```
   export ANTHROPIC_CUSTOM_MODEL_OPTION=local/qwen3-coder
   export ANTHROPIC_CUSTOM_MODEL_OPTION_NAME="Qwen3 Coder (local)"
   ```

   `ANTHROPIC_CUSTOM_MODEL_OPTION` declares exactly **one** id. For several
   rows you need the `modelPicker` setting — read the warning below first.

   > ### ⚠️ `modelPicker` replaces the built-in model lineup
   >
   > A `modelPicker` lineup does not *add* rows to `/model`; it **replaces the
   > built-in lineup**. A picker containing only your two local models removes
   > Sonnet and Opus from `/model` — you delete the boss. If you use it, keep
   > the Claude models you actually work on in the list, or leave
   > `replaceBuiltInOptions` unset/false.
   >
   > It also lives in **user or managed settings** (`~/.claude/settings.json`
   > or the managed policy file). Project and local settings **ignore it
   > silently** — no warning, no error, it just does nothing.

   ```jsonc
   // ~/.claude/settings.json  — user scope, NOT .claude/settings.json
   {
     "modelPicker": {
       "options": [ /* one entry per model row */ ],
       "replaceBuiltInOptions": false
     }
   }
   ```

   `modelPicker` is an **object** with an `options` array and an optional
   `replaceBuiltInOptions` boolean — not a bare array. Check the exact
   per-option fields against
   [the settings reference](https://code.claude.com/docs/en/settings-reference#modelpicker)
   for your Claude Code version before relying on them.

   **`/model` foot-gun:** a local id in the picker sits alongside Sonnet and
   Opus with nothing marking it employee-only, and one keystroke puts your
   *boss* session on a local model — the whole-session swap this project
   exists to avoid. There is no way to declare an id as "subagents only".
   This is the reason the picker is opt-in: leave both env vars unset and the
   foot-gun does not exist.

   ### If an employee ever runs on the wrong model

   Anthropic's docs say a rejected subagent `model:` does not raise an error —
   Claude Code silently falls back to the **inherited** model, which would
   arrive here as `claude-*`, route to Anthropic, and bill your subscription
   while you believe it ran locally.

   In testing this **did not happen**: a `local/...` id in frontmatter was
   honoured, including one containing a slash. But the failure would be silent
   if it ever did, so **watch the proxy log the first time you invoke a new
   employee** and confirm you see `-> LM Studio`.

   The repo ships one employee for exactly this,
   [`.claude/agents/local-employee.md`](.claude/agents/local-employee.md).
   Delegate any small, fully-specified edit to **`local-employee`** as your
   first act after starting the proxy, and watch the log:

   ```
   [proxy] /v1/messages?beta=true  local/qwen/qwen3.8-27b -> LM Studio
   ```

   `-> LM Studio` means frontmatter routing works on your setup.
   `-> Anthropic` means it does not, and everything you delegate is billing
   your subscription. Change its `model:` to whatever you actually have loaded
   before running it.

## Hiring an employee

Give a subagent a local model and a **narrow tool list** — every tool schema
you hand a local model makes its tool calling worse:

```markdown
---
name: bulk-editor
description: Mechanical, well-specified edits across files.
model: local/qwen3-coder
tools: Read, Edit, Write, Glob, Grep
---

Make exactly the change described. Do not refactor anything you weren't asked
to. Report the files you changed.
```

[`.claude/agents/local-employee.md`](.claude/agents/local-employee.md) is a
worked version of that shape — a narrow `Read, Edit, Write, Glob, Grep` tool
list and a prompt aimed at bounded, already-decided work. Copy it as the
starting point for your own employees, and point its `model:` at a model you
have loaded.

`Write` is what lets an employee author a new file; without it, `Edit` can only
change files that already exist, so the boss has to leave a stub behind first.
It also overwrites whole files, so the employee prompt tells it to create a
file only at a path the boss named, and to read before writing anywhere that
might already exist. Drop `Write` from the list if you would rather employees
never author anything on their own.

The boss (your main session) stays on its normal model and delegates via the
Task tool. Employees work best on bounded, fully-specified tasks — the more
the boss decides up front, the less the local model has to.

A model id containing a slash (`local/qwen/qwen3.8-27b`) parses fine in
frontmatter — you can paste LM Studio's identifier verbatim after the prefix.

**Verified end to end.** On 2026-09-04 an employee on `qwen/qwen3.8-27b` with
`tools: Read, Edit, Write` fixed two real bugs in a Python module across a
nine-turn tool loop, using targeted `Edit` calls, while the boss stayed on
Claude. Every one of those nine turns shows `-> LM Studio` in the proxy log.
Exact-string `Edit` matching is the thing most likely to defeat a local model;
pick a model trained for tool calling and it holds.

### What the proxy actually guarantees when an employee fails

Precisely this, and nothing wider:

- A request whose `model` starts with `local/` is **never** sent to
  `api.anthropic.com`. If LM Studio is down the proxy returns `502`; if LM
  Studio doesn't have that model it returns `404`; if the body can't be parsed
  it returns `400`. All three are loud failures the boss can see and act on.
- A request body the proxy cannot read or parse is refused with `400` rather
  than forwarded anywhere.

What it does **not** guarantee, because these happen before the proxy ever sees
the request:

- If Claude Code rejects the subagent's `model:` frontmatter, it substitutes
  the inherited model. The proxy then sees a legitimate `claude-*` request and
  correctly forwards it to Anthropic. From the proxy's side that is
  indistinguishable from normal boss traffic. This has **not** been observed in
  practice — a `local/...` id was honoured in every test — but the docs describe
  it as silent, so the proxy log stays the only way to be sure.
- Background traffic (compaction, summarization, titles) always goes to
  Anthropic.

So: "the proxy never silently falls back to Claude" is true. "Your subagent
never silently runs on Claude" is not — check the log.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `LMSTUDIO_BASE_URL` | `http://127.0.0.1:1234` | LM Studio server |
| `LOCAL_MODEL_PREFIX` | `local/` | Prefix that forces local routing; the rest of the id is passed to LM Studio |
| `ANTHROPIC_UPSTREAM_BASE_URL` | `https://api.anthropic.com` | Real Anthropic API |
| `PROXY_HOST` / `PROXY_PORT` | `127.0.0.1` / `8787` | Where the proxy listens |
| `LOCAL_MODEL_STRICT` | `1` | When LM Studio answers `/v1/models`, reject a `local/<id>` it doesn't list with a `404` naming what *is* loaded. Set `0` if you rely on JIT loading of models `/v1/models` doesn't advertise. |
| `LOCAL_CONTEXT_GUARD` | `1` | Refuse a local request too large for the model's context with a `400`, instead of letting LM Studio truncate it. Set `0` to disable. |
| `LOCAL_CONTEXT_TOKENS` | `0` | Context to assume when LM Studio can't report one (model not loaded yet). `0` means don't guess — skip the check for that request. |
| `LOCAL_CONTEXT_MARGIN` | `0.92` | Fraction of the context the guard will actually use, as headroom for estimation error and the chat template's own overhead. |

### The context guard

An over-long prompt is the one local failure that looks like success. LM Studio
does not reject it — it drops the front of the prompt, and the model then
answers confidently about a conversation it only half saw. The boss has no way
to know: it sees a normal reply.

So the proxy refuses instead. It reads the model's real
`loaded_context_length` from LM Studio's native `/api/v0/models` (the
OpenAI-shaped `/v1/models` doesn't report it), estimates the request's tokens,
and returns a `400` if the prompt plus `max_tokens` won't fit:

```
this task does not fit in the local model "qwen/qwen3.8-27b": it needs about
122363 tokens (118267 of prompt + 4096 reserved for the reply) but the model was
loaded with a 42240-token context (38860 usable after margin). Make the task
smaller: give the employee less file content, split it into smaller subtasks,
or hand the task back to the boss model. Refused rather than truncated, so
nothing silently answers from a partial prompt.
```

That message reaches the boss as an error body, so it can react — send less
file content, split the task into smaller pieces, or keep it and do the work
itself.

Token estimation has no tokenizer behind it, so the proxy calibrates: it reads
the `input_tokens` LM Studio reports on responses it is already relaying and
keeps a moving average of characters-per-token. It starts at 3.5 and converges
on real traffic within a few requests. The estimate is only ever used for this
check; nothing about the forwarded bytes depends on it.

If the model isn't loaded yet, LM Studio reports no context length and the check
is skipped for that request unless you set `LOCAL_CONTEXT_TOKENS`.

### What the LM Studio leg strips

Anthropic-only request fields, because a stricter backend may reject them (the
`Extra inputs are not permitted` wording is documented for Bedrock and Vertex;
LM Studio's own `/v1/messages` docs say nothing about field strictness, so this
is defensive rather than known-required):

- Top level: `thinking`, `context_management`, `output_config`, `metadata`,
  `service_tier`, `mcp_servers`, `tool_reference`, `container`.
- `cache_control` markers — but only at **block level** (system blocks, message
  content blocks, `tool_result` sub-blocks, and each tool's top level). It is
  *not* deleted by name at arbitrary depth: a tool's `input_schema` is allowed
  to declare a property called `cache_control`, and blind recursive deletion
  corrupts the schema.
- `thinking` and `redacted_thinking` **content blocks** in assistant messages
  (dropping the top-level parameter but leaving the blocks it produced is how
  you get a 400).
- Beta tool-schema fields `strict` and `defer_loading`.
- Block-form `system` is flattened to a string. `role: "system"` entries inside
  `messages`, which Claude Code sends mid-conversation, are converted to user
  turns, since the Anthropic message schema has no system role.
- Every credential and negotiation header: `authorization`, `x-api-key`,
  `cookie`, `anthropic-beta`, `anthropic-version`. Your claude.ai OAuth bearer
  never leaves the Anthropic leg.

LM Studio traffic also bypasses `HTTP_PROXY`/`HTTPS_PROXY` outright, so a
corporate proxy in your environment can't end up in the path to `127.0.0.1`.

The Anthropic leg is forwarded byte-for-byte, headers included.

This drop list is a pinned denylist against what Anthropic calls an open list
of fields, so **each Claude Code release is a candidate `400` from LM Studio**.
When that happens, add the new field name to `LOCAL_DROP_FIELDS`.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `401` on normal Claude usage | `ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN` is set, an `apiKeyHelper` is configured, or `anthropic-beta` isn't reaching the upstream |
| Responses hang or arrive all at once | Something is buffering the stream. The proxy relays with `raw.read1()` and re-frames chunked precisely to avoid this; if it still happens, look at what's between you and the proxy |
| `AttributeError` on `read1`, right after `200 OK` | urllib3 1.x. `pip install -r requirements.txt` — `urllib3 >= 2` is required |
| Every local request `404`s at LM Studio | LM Studio older than 0.4.1 — it has no `/v1/messages` |
| `404` from the *proxy* naming the loaded models | The `local/<id>` isn't loaded. Load it, or set `LOCAL_MODEL_STRICT=0` |
| `401` from LM Studio | LM Studio's *Require Authentication* is on. The proxy deliberately sends no credentials on the local leg; turn it off, or configure LM Studio to accept anonymous local requests |
| `Extra inputs are not permitted` from LM Studio | A new Anthropic-only field the sanitizer doesn't strip yet — add it to `LOCAL_DROP_FIELDS` |
| A local rejection isn't retried with the capability disabled | Expected. Claude Code's retry-and-disable logic matches on Anthropic's error wording, which LM Studio does not reproduce, so every such rejection on the local leg is a hard failure |
| `[claude-code:unrecognized_model]` printed for a `local/...` id | Cosmetic telemetry, not a rejection. The request proceeds with the id intact — confirm with the proxy log's `-> LM Studio` line |
| Employee loops, no-ops, or claims work it didn't do | The task outgrew the context the model was loaded with, or the model is too weak for the tool set it was given — delegate less at a time and cut its `tools:` list down |
| Local model id ignored, request logged `-> Anthropic` | The id has no `local/` prefix, or Claude Code rejected the subagent's `model:` and silently substituted the inherited model. A bare id — even a loaded one — always routes to Anthropic by design |

## Repo layout

```
lmstudio_proxy.py            the proxy — run it from the repo root
requirements.txt             requests, urllib3 >= 2
.claude/agents/
  local-employee.md          example employee, and the first-run routing check
tests/
  smoke_lmstudio.py          8 checks against a real LM Studio through the proxy
  README.md                  what it needs running, and how to invoke it
docs/
  plan.md                    design, verified claims, and known caveats
  REVIEW.md                  historical: the adversarial review, findings resolved
```

- [`docs/plan.md`](docs/plan.md) — why it is built this way, what has been
  verified against the real stack, and what has not.
- [`docs/REVIEW.md`](docs/REVIEW.md) — a record of the adversarial review of the
  pre-fix code. Kept unedited; its findings are resolved.
- [`tests/README.md`](tests/README.md) — running the real-backend smoke test.

## Caveat

Anthropic documents the gateway path this relies on, but explicitly
[doesn't support routing Claude Code to non-Claude models through a gateway](https://code.claude.com/docs/en/llm-gateway).
This works today; a future Claude Code release could change what it sends and
break it.
