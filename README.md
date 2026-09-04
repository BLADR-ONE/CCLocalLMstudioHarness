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
| `local/<id>` LM Studio doesn't list | `404` from the proxy — never Anthropic |
| a non-empty request body the proxy can't parse | `400` from the proxy — never Anthropic |
| anything else (`claude-sonnet-5`, a bare `qwen3-coder`, ...) | the real `api.anthropic.com`, body untouched |

Two edges the table smooths over. The `404` needs `LOCAL_MODEL_STRICT` on
**and** a reachable LM Studio: if LM Studio has never answered, the proxy has no
list to check against, sends the request, and you get a `502` instead. And a
**bodiless** request — every `GET`, `HEAD` and `OPTIONS` — is never parsed at
all and goes to Anthropic by definition. The proxy is in fact path- and
method-agnostic: it forwards whatever path it is given for all seven methods,
special-casing no endpoint, and the routing decision depends only on the
`model` field of a JSON body.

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

Related, and visible the moment you watch the log: **a session on one model
still shows a second, cheaper model in the proxy log.** Claude Code runs its
housekeeping — conversation titles, topic-change detection, compaction
summaries, `WebFetch` page processing, background forks — on a separate
auxiliary model, and some of it fires after `/exit` when nothing is visibly
running. That traffic is normal and routes to Anthropic like anything else
without a `local/` prefix.

Don't point that auxiliary model at a `local/` id. It fires constantly and on a
schedule you don't control, so it would sit in LM Studio's KV slots competing
with your employees — including after you think the session has ended.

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
   decision, plus a line whenever the context guard clamps `max_tokens`.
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
   [claude-code:unrecognized_model] {"model":"local/qwen/qwen3.8-27b","query_source":"agent:custom:bulk-editor"}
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

   Make this your first act after starting the proxy: delegate one small,
   fully-specified edit to an employee of your own (see *Hiring an employee*
   below), and watch the log while it runs:

   ```
   [proxy] /v1/messages?beta=true  local/qwen/qwen3.8-27b -> LM Studio
   ```

   `-> LM Studio` means frontmatter routing works on your setup.
   `-> Anthropic` means it does not, and everything you delegate is billing
   your subscription — check that the employee's `model:` carries the `local/`
   prefix and names a model you actually have loaded.

## Hiring an employee

Give a subagent a local model and a **narrow tool list** — every tool schema
you hand a local model makes its tool calling worse:

```markdown
---
name: bulk-editor
description: Mechanical, well-specified edits across files. Use when the change
  is already decided and only needs carrying out.
model: local/qwen3-coder
tools: Read, Edit, Write, Glob, Grep
---

The boss has already decided what to change; carry it out exactly.

- Make only the change described — no refactors, no formatting passes, no
  "while I was here" fixes.
- Read a file before editing it. `Edit` matches on an exact string, so copy the
  target text out of the file you just read rather than retyping it.
- `Write` overwrites a whole file. Create a file only at a path the boss named,
  and read first if it might already exist.
- If the instructions are ambiguous or need a decision nobody made, stop and
  say so. A question back to the boss is a successful outcome.
- Never claim an edit you did not make.

Finish with one line per file changed, then anything you deliberately left.
```

That is the whole shape: a narrow tool list, a `local/` model id you actually
have loaded, and a prompt that keeps the model inside already-decided work.
Save it as `.claude/agents/<name>.md` in your own project and restart Claude
Code. This repo deliberately ships no employees of its own — see
[`CLAUDE.md`](CLAUDE.md).

`Write` is what lets an employee author a new file; without it, `Edit` can only
change files that already exist, so the boss has to leave a stub behind first.
It also overwrites whole files, so the employee prompt tells it to create a
file only at a path the boss named, and to read before writing anywhere that
might already exist. Drop `Write` from the list if you would rather employees
never author anything on their own.

**Restart after editing an employee.** Subagent definitions are read at session
start, so changes to `.claude/agents/*.md` don't reach agents spawned in the
session you made them in — they keep the tool list and model the session began
with. This looks exactly like a disobedient local model (an employee insisting
it has no `Write` tool while the file plainly lists one), so rule it out before
blaming the model.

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

The same model has since authored a new module from nothing with `Write`, and —
asked to create a file at a time when its `tools:` list did *not* include
`Write` — read the path, found nothing there, reported that it had no `Write`
tool, and stopped rather than improvising or claiming success. That refusal
matters more than either success: an employee that bluffs is worse than no
employee, and this one didn't.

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
- **A `model:` passed at dispatch overrides the employee's frontmatter.** The
  subagent tool takes a `model` parameter, and it outranks the definition's
  `model: local/...`. The subagent then runs on a Claude tier, the proxy sees a
  legitimate `claude-*` request, and forwards it to Anthropic — correctly, from
  its side. Unlike the case above this **has been observed**: on 2026-09-04 a
  dispatch passing `model: haiku` to a local employee ran on the subscription,
  and the only evidence was the log line
  `claude-haiku-4-5-20251001 -> Anthropic`. Dispatch a local employee with its
  agent type alone and pass no `model:` — and see
  [`docs/plan.md`](docs/plan.md) for the user-level hook that now blocks this.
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
| `LOCAL_CONTEXT_GUARD` | `1` | Keep a local request inside the model's context instead of letting LM Studio truncate it: clamp `max_tokens` down to what the prompt leaves, or `400` when the prompt itself doesn't fit. Set `0` to disable both. |
| `LOCAL_CONTEXT_TOKENS` | `0` | Context to assume when LM Studio can't report one (model not loaded yet). `0` means don't guess — skip the check **and the clamp** for that request. |
| `LOCAL_CONTEXT_MARGIN` | `0.92` | Fraction of the context the guard will actually use, as headroom for estimation error and the chat template's own overhead. The usable prompt budget is `context × margin`; whatever the prompt leaves becomes the reply's `max_tokens`. |

All nine are read **once, at import**, so changing one needs a proxy restart.
`LOCAL_MODEL_STRICT` and `LOCAL_CONTEXT_GUARD` are off for exactly `0`, `false`
or `no`, **case-sensitively** — `False` and `OFF` leave them on. `PROXY_PORT`,
`LOCAL_CONTEXT_TOKENS` and `LOCAL_CONTEXT_MARGIN` go through `int()`/`float()`
with no guard, so a malformed value is an unhandled crash at startup, not a
fallback to the default. An empty `LOCAL_MODEL_PREFIX` silently reverts to
`local/`, because an empty prefix would make every id local.

### The context guard

An over-long prompt is the one local failure that looks like success. LM Studio
does not reject it — it drops the front of the prompt, and the model then
answers confidently about a conversation it only half saw. The boss has no way
to know: it sees a normal reply.

So the proxy intervenes instead. It reads the model's real
`loaded_context_length` from LM Studio's native `/api/v0/models` (the
OpenAI-shaped `/v1/models` doesn't report it) and estimates the request's
tokens against that budget. Three outcomes: if the prompt and its `max_tokens`
both fit, the request is forwarded unchanged; if the prompt fits but
`max_tokens` doesn't, `max_tokens` is clamped down to the headroom the prompt
leaves; and if the prompt itself doesn't fit, the request is refused with a
`400`:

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

Refusal is the last of the three outcomes, not the only one. `max_tokens` is a
ceiling on the reply, not an allocation, so when the prompt fits and only the
ceiling doesn't, the guard lowers the ceiling to the headroom the prompt leaves
and forwards the request, logging what it did:

```
[proxy] context guard: "qwen/qwen3.8-27b" max_tokens 32000 -> 9821 (prompt ~29039 of 38860 usable, 42240-token context)
```

The trade is one-directional by design. Truncation is invisible — LM Studio
drops the front of the prompt and nothing in the reply says so. A clamp is
visible: the prompt bytes go out byte-identical, and a reply that runs into the
lowered ceiling comes back with `stop_reason: "max_tokens"` and stops
mid-sentence. An employee whose answer breaks off in the middle of a sentence
is showing you that failure, and the log line above is the confirmation.

The clamp has a floor, `LOCAL_CONTEXT_REPLY_FLOOR` — 2048 tokens, a source
constant rather than an environment variable. Below it the visible failure
decays back into an invisible one: at a 200-token cap an answer reads like a
bad answer rather than an interrupted one. So a headroom under the floor is
refused too, with its own message:

```
this task leaves no room for a reply from the local model "<id>": the prompt
is about <estimated> tokens of the <budget> usable (<limit>-token context
after margin), leaving only <headroom> for the answer -- under the 2048-token
minimum, where a reply stops mid-sentence and reads like a bad answer instead
of an interrupted one. Make the task smaller: give the employee less file
content, split it into smaller subtasks, or hand the task back to the boss
model. Refused rather than answered in a space too small to finish.
```

That is also what running out of room mid-task looks like. As an employee's
conversation grows, the headroom shrinks and its replies are clamped shorter;
when the headroom crosses the floor the session ends on a hard `400` rather
than degrading quietly into answers from a half-seen prompt.

Token estimation has no tokenizer behind it, so the proxy calibrates: it reads
the `input_tokens` LM Studio reports on responses it is already relaying and
keeps a moving average of bytes-per-token — bytes of the serialized request
body, JSON syntax and escaping included, not characters of prompt text. It
starts at 3.5, weights the first three samples at 0.5 and everything after at
0.15, and discards any sample outside 1.0–20.0 so a parsing accident can't
poison it. There is **one** ratio, shared by every model: a mixed fleet with
different tokenizers averages into a single number. A sample is taken only if
`input_tokens` appears in the first 16 KB of the response, so a backend that
reports usage late is never sampled at all. The estimate sets exactly one
number in the forwarded body — the clamped `max_tokens`; the prompt bytes
themselves are forwarded exactly as the sanitizer produced them.

If the model isn't loaded yet, LM Studio reports no context length and both the
check and the clamp are skipped for that request unless you set
`LOCAL_CONTEXT_TOKENS` — the one case where LM Studio can still truncate.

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
  `cookie`, `anthropic-beta`, `anthropic-version`, and
  `anthropic-dangerous-direct-browser-access`. Your claude.ai OAuth bearer
  never leaves the Anthropic leg.

LM Studio traffic also bypasses `HTTP_PROXY`/`HTTPS_PROXY` outright, so a
corporate proxy in your environment can't end up in the path to `127.0.0.1`.
The **Anthropic** leg does the opposite, deliberately: it honours the
environment as `requests` normally would, so `HTTP_PROXY`, `HTTPS_PROXY`,
`NO_PROXY`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE` and `~/.netrc` all still
apply to it.

The Anthropic leg's **body** is forwarded byte-for-byte — it is never parsed
into and re-serialized. Its headers are not quite untouched: hop-by-hop headers
plus `content-length`, `host` and `expect` are dropped on both legs, and a
header sent more than once arrives as one comma-joined field rather than as
repeated lines. Responses are re-framed on both legs too — `content-length`,
`content-encoding`, `date` and `server` are stripped, the body is
gzip/br-decoded, and everything is re-emitted as `Transfer-Encoding: chunked`.
What is guaranteed is that no *credential* and no *content* is altered on the
way to Anthropic.

This drop list is a pinned denylist against what Anthropic calls an open list
of fields, so **each Claude Code release is a candidate `400` from LM Studio**.
When that happens, the field name goes into one of **three** source lists, and
picking the wrong one either does nothing or corrupts the body: top-level
request fields into `LOCAL_DROP_FIELDS`, per-tool schema fields into
`LOCAL_DROP_TOOL_FIELDS`, content-block types into `LOCAL_DROP_BLOCK_TYPES`.
None of the three is an environment variable.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `401` on normal Claude usage | `ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN` is set, an `apiKeyHelper` is configured, or `anthropic-beta` isn't reaching the upstream |
| Responses hang or arrive all at once | Something is buffering the stream. The proxy relays with `raw.read1()` and re-frames chunked precisely to avoid this; if it still happens, look at what's between you and the proxy |
| `AttributeError` on `read1`, right after `200 OK` | urllib3 1.x. `pip install -r requirements.txt` — `urllib3 >= 2` is required |
| Every local request `404`s at LM Studio | LM Studio older than 0.4.1 — it has no `/v1/messages` |
| `404` from the *proxy* naming the loaded models | The `local/<id>` isn't loaded. Load it, or set `LOCAL_MODEL_STRICT=0` |
| `401` from LM Studio | LM Studio's *Require Authentication* is on. The proxy deliberately sends no credentials on the local leg; turn it off, or configure LM Studio to accept anonymous local requests |
| `Extra inputs are not permitted` from LM Studio | A new Anthropic-only field the sanitizer doesn't strip yet. Add it to `LOCAL_DROP_FIELDS` (top-level), `LOCAL_DROP_TOOL_FIELDS` (per-tool schema) or `LOCAL_DROP_BLOCK_TYPES` (content-block type) as appropriate |
| A local rejection isn't retried with the capability disabled | Expected. Claude Code's retry-and-disable logic matches on Anthropic's error wording, which LM Studio does not reproduce, so every such rejection on the local leg is a hard failure |
| `[claude-code:unrecognized_model]` printed for a `local/...` id | Cosmetic telemetry, not a rejection. The request proceeds with the id intact — confirm with the proxy log's `-> LM Studio` line |
| Employee says it lacks a tool the agent file clearly grants | The definition was edited mid-session. Subagent definitions load at session start — restart Claude Code |
| Employee loops, no-ops, or claims work it didn't do | The task outgrew the context the model was loaded with, or the model is too weak for the tool set it was given — delegate less at a time and cut its `tools:` list down |
| Employee's answer stops mid-sentence, response carries `stop_reason: "max_tokens"` | The context guard clamped the reply budget down to the headroom the prompt left. Give the employee less to read, or load the model with more context — the proxy log's `context guard:` line names the clamped value |
| `400` from the proxy saying `leaves no room for a reply` | The prompt fit, but left less than the 2048-token floor for the reply, so the proxy refused rather than let the model answer in a space too small to finish. Make the task smaller: give the employee less file content, split it into smaller subtasks, or hand the task back to the boss model |
| Local model id ignored, request logged `-> Anthropic` | The id has no `local/` prefix, or Claude Code rejected the subagent's `model:` and silently substituted the inherited model. A bare id — even a loaded one — always routes to Anthropic by design |

## Repo layout

```
lmstudio_proxy.py            the proxy — run it from the repo root
requirements.txt             requests, urllib3 >= 2
CLAUDE.md                    how Claude Code should work in this repo
tests/
  smoke_lmstudio.py          10 checks against a real LM Studio, driving the
                             proxy's local leg; see tests/README.md
  README.md                  what it needs running, and how to invoke it
docs/
  plan.md                    design, verified claims, and known caveats
  REVIEW.md                  historical: the adversarial review, findings resolved
```

- [`CLAUDE.md`](CLAUDE.md) — the boss/employee working agreement, and the
  invariants a change to the proxy must not break.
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
