#!/usr/bin/env python3
"""Anthropic API proxy that adds LM Studio's local models to Claude Code.

Routing is by model id, and it fails *closed*:

    model "local/<id>"  -> LM Studio, as "<id>"
    everything else     -> api.anthropic.com
    body present but unparseable, or an unusable "local/" id -> error
    local request whose prompt fills the model's context       -> error

The context check exists because LM Studio truncates an over-long prompt
instead of rejecting it, and a truncated prompt is indistinguishable from a
successful one until you check the work. An over-large max_tokens is clamped
to what the prompt leaves rather than refused: the prompt stays whole, and a
reply that runs out of room ends visibly.

Only the "local/" prefix can send a conversation to LM Studio, and nothing
that was meant for LM Studio is ever quietly re-routed to Anthropic instead.

Claude model requests are forwarded byte-for-byte with their headers intact,
so a claude.ai subscription keeps working through the proxy. Requests bound
for LM Studio get Anthropic-only fields and every credential header stripped
first.

Point Claude Code at it, leaving ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN
UNSET so the subscription stays the active credential:

    export ANTHROPIC_BASE_URL=http://127.0.0.1:8787
    export ANTHROPIC_CUSTOM_MODEL_OPTION=local/qwen3-coder
    claude

Requires LM Studio >= 0.4.1 (earlier versions have no /v1/messages) and
urllib3 >= 2 (for the unbuffered raw.read1 used by the streaming relay).

See README.md for the full setup.
"""

import json
import os
from dataclasses import dataclass
import re
import sys
import threading
import time
import weakref
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import requests

import model_manager

@dataclass(frozen=True)
class Config:
    """Every tunable in one immutable object.

    Frozen on purpose: readers snapshot it with get_config() and a swap is a
    single atomic rebind, so a request that reads two fields can never see one
    from before a change and one from after.

    `default_chars_per_token` and `local_context_reply_floor` have no
    environment variable and are absent from from_env() -- they were source
    constants and stay that way. The documented count of nine environment
    variables is unchanged.
    """
    lmstudio_base_url: str = "http://127.0.0.1:1234"
    local_model_prefix: str = "local/"
    anthropic_upstream_base_url: str = "https://api.anthropic.com"
    proxy_host: str = "127.0.0.1"
    proxy_port: int = 8787
    local_model_strict: bool = True
    local_context_guard: bool = True
    local_context_tokens: int = 0
    local_context_margin: float = 0.92
    default_chars_per_token: float = 3.5
    local_context_reply_floor: int = 2048
    # Swapping is what makes a "local/" id for an unloaded model work at all;
    # turning it off makes such a request fail the way it used to. No
    # environment variable, same as the two fields above.
    local_auto_swap: bool = True

    @classmethod
    def from_env(cls, env=None):
        """Build from environment variables, exactly as the module used to.

        The coercions are reproduced verbatim, including the case-sensitive
        false-values tuple and the `or "local/"` that turns an empty prefix
        back into the default -- a bare prefix must never reach routing.
        """
        env = os.environ if env is None else env
        return cls(
            lmstudio_base_url=env.get("LMSTUDIO_BASE_URL", "http://127.0.0.1:1234").rstrip("/"),
            local_model_prefix=env.get("LOCAL_MODEL_PREFIX", "local/") or "local/",
            anthropic_upstream_base_url=env.get("ANTHROPIC_UPSTREAM_BASE_URL", "https://api.anthropic.com").rstrip("/"),
            proxy_host=env.get("PROXY_HOST", "127.0.0.1"),
            proxy_port=int(env.get("PROXY_PORT", "8787")),
            local_model_strict=env.get("LOCAL_MODEL_STRICT", "1") not in ("0", "false", "no"),
            local_context_guard=env.get("LOCAL_CONTEXT_GUARD", "1") not in ("0", "false", "no"),
            local_context_tokens=int(env.get("LOCAL_CONTEXT_TOKENS", "0") or 0),
            local_context_margin=float(env.get("LOCAL_CONTEXT_MARGIN", "0.92")),
        )


_config = Config.from_env()

# An empty prefix would make *every* model id local, so it is not allowed.
# When LM Studio answers /v1/models, reject a local/<id> it doesn't list rather
# than shipping the request off and hoping. Set to 0 if you rely on JIT loading
# of models that /v1/models doesn't advertise.
# Refuse a local request that cannot fit in the model's context instead of
# letting LM Studio truncate it silently -- a truncated prompt is how an
# employee ends up confidently reporting work it never did.
# Context to assume when LM Studio can't tell us (model not loaded yet). 0 =
# don't guess, skip the check for that request.
# Headroom for estimation error and the chat template's own overhead.
# The smallest reply budget worth sending. Below this a reply cannot finish a
# thought, and an answer cut off that early reads like a bad answer rather than
# an interrupted one -- so the guard refuses instead of clamping to it. A source
# constant, not an env var: the only use for lowering it is to re-create the
# failure it prevents, and it would break the "nine environment variables" count
# that README.md and CLAUDE.md both state.

# Headers that describe one specific hop and must not be copied to the next.
# anthropic-version and anthropic-beta are deliberately NOT here: under
# subscription auth, anthropic-beta carries an OAuth capability the upstream
# requires, and dropping it turns every request into a 401.
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
}
# Request headers we regenerate or have already consumed ourselves.
REQUEST_STRIP_HEADERS = HOP_BY_HOP | {"content-length", "host", "expect"}
# Response headers: the body is re-framed and decoded here, and Date/Server are
# RFC 9110 singletons that BaseHTTPRequestHandler already emits.
RESPONSE_STRIP_HEADERS = HOP_BY_HOP | {
    "content-length", "content-encoding", "date", "server",
}
# Credentials and Anthropic-only negotiation. Never sent to LM Studio: the
# claude.ai OAuth bearer has no business leaving the Anthropic leg.
LOCAL_STRIP_HEADERS = {
    "authorization", "x-api-key", "cookie", "anthropic-beta", "anthropic-version",
    "anthropic-dangerous-direct-browser-access",
}

# Anthropic-only top-level request fields that stricter backends reject with
# "Extra inputs are not permitted". Dropped on the LM Studio leg only.
LOCAL_DROP_FIELDS = (
    "thinking", "context_management", "output_config", "metadata",
    "service_tier", "mcp_servers", "tool_reference", "container",
)
LOCAL_DROP_TOOL_FIELDS = ("strict", "defer_loading")
# Content blocks that only exist because "thinking" was on. The top-level
# parameter is dropped above; the blocks it produced have to go too.
LOCAL_DROP_BLOCK_TYPES = ("thinking", "redacted_thinking")

# Both streaming (message_start) and non-streaming bodies carry this.
# The trailing non-digit is required, not optional: without it a chunk boundary
# landing inside the number matches the digits seen so far and reports a
# truncated count. Demanding a following byte makes the match wait for one.
_USAGE_RE = re.compile(rb'"input_tokens"\s*:\s*(\d+)[^\d]')

# Identity set of upstream connections already seen, so a request can report
# whether it reused a pooled socket or paid for a fresh TCP+TLS handshake.
# raw._connection is a private urllib3 attribute and may vanish in 3.x, so every
# read of it is guarded and degrades to "?" -- it is the only way to attribute a
# handshake to one specific slow request, which is exactly the question here.
# WeakSet so a dropped connection cannot leak; locked because WeakSet is not
# thread-safe.
_seen_conns = weakref.WeakSet()
_seen_conns_lock = threading.Lock()

MAX_CHUNKED_BODY = 256 * 1024 * 1024
MODELS_CACHE_TTL = 30.0
# "ok" records whether we have ever had a successful answer; an unreachable
# LM Studio must not look like "LM Studio has nothing loaded".
_models_cache = {"ids": set(), "at": 0.0, "ok": False}
_models_lock = threading.Lock()      # guards the dict only, never held over I/O
_models_fetch_lock = threading.Lock()  # at most one in-flight /v1/models call

# LM Studio's native API reports loaded_context_length, which the OpenAI-shaped
# /v1/models does not. Only present while a model is actually loaded.
_ctx_cache = {"lengths": {}, "at": 0.0}
_ctx_lock = threading.Lock()
_ctx_fetch_lock = threading.Lock()
# Calibrated from real usage.input_tokens; see _observe_token_usage.
_ratio = {"chars_per_token": _config.default_chars_per_token, "samples": 0}
_ratio_lock = threading.Lock()
_config_lock = threading.Lock()

# A swap unloads the running model, so it must not start while a local
# request is still streaming from it: LM Studio would tear the instance down
# mid-response. Counts local requests between routing and the end of relay.
_inflight_cv = threading.Condition()
_local_inflight = 0


def _acquire_local_inflight():
    """Count a local request as in flight. Paired with _release_local_inflight."""
    global _local_inflight
    with _inflight_cv:
        _local_inflight += 1


def _release_local_inflight():
    """Release a local request's slot, however the request ended. Never lets
    the count go negative, and wakes any swap waiting in _await_local_drain."""
    global _local_inflight
    with _inflight_cv:
        if _local_inflight > 0:
            _local_inflight -= 1
        _inflight_cv.notify_all()


def _await_local_drain(timeout=300.0):
    """Block a model swap until no local request is mid-stream.

    Returns True once _local_inflight reaches 0, False on timeout. The
    timeout exists so a wedged relay (one that incremented but will never
    release) cannot block every future swap forever.
    """
    with _inflight_cv:
        return _inflight_cv.wait_for(lambda: _local_inflight == 0, timeout=timeout)


def get_config():
    """The live config. Lock-free: rebinding a name is atomic under the GIL,
    and Config is frozen, so the returned object cannot change underfoot.
    Snapshot it ONCE per request -- re-calling mid-request could straddle a swap."""
    return _config


def set_config(cfg):
    """Swap the live config, discarding cached state that belonged to the old one.

    The model-id and context-length caches carry no record of the LM Studio URL
    they were fetched from, so pointing at a different instance would otherwise
    route against the previous instance's model list for up to MODELS_CACHE_TTL
    seconds. The chars-per-token calibration is a property of the model's
    tokenizer, so it is reset too.

    The module-level aliases above are NOT updated -- they are import-time
    snapshots that part 2 of this refactor removes.
    """
    global _config
    with _config_lock:
        old = _config
        _config = cfg
        if cfg.lmstudio_base_url == old.lmstudio_base_url:
            return
        with _models_lock:
            _models_cache.update({"ids": set(), "at": 0.0, "ok": False})
        with _ctx_lock:
            _ctx_cache.update({"lengths": {}, "at": 0.0})
        with _ratio_lock:
            _ratio.update({"chars_per_token": cfg.default_chars_per_token, "samples": 0})


# One session per leg, reused across requests: a fresh Session per message
# means a fresh TCP+TLS handshake to api.anthropic.com every time.
ANTHROPIC_SESSION = requests.Session()
LOCAL_SESSION = requests.Session()
# Explicit adapter per session, mounted on both schemes. Deliberate choices:
# pool_maxsize, not pool_connections -- the latter counts pools and is
# irrelevant with a single origin per leg. pool_block stays False -- blocking
# converts pool pressure into a hard stall, worse than an extra handshake.
# max_retries stays 0 -- the hand-rolled re-dial is body-safe, and a
# urllib3.Retry would also want redirect handling, colliding with the
# load-bearing allow_redirects=False.
for _session in (ANTHROPIC_SESSION, LOCAL_SESSION):
    for _prefix in ("https://", "http://"):
        _session.mount(_prefix, requests.adapters.HTTPAdapter(
            pool_maxsize=32, pool_block=False, max_retries=0))
# LM Studio is on the loopback interface. It must never be reached through a
# corporate HTTP proxy just because HTTP_PROXY happens to be exported.
LOCAL_SESSION.trust_env = False
LOCAL_SESSION.proxies = {}

# Proxy-generated errors use real Anthropic error types: Claude Code's recovery
# paths look at the type, and "proxy_error" is not one of them.
ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    500: "api_error",
    502: "api_error",
    503: "api_error",
    504: "api_error",
    529: "overloaded_error",
}


class RoutingError(Exception):
    """Refuse the request rather than send it somewhere it wasn't meant to go."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def lmstudio_model_ids():
    """(ids, ok) for what LM Studio has loaded, cached briefly.

    `ok` is False when we have never had a successful answer. The network call
    happens outside the cache lock and at most one thread makes it, so a
    hanging LM Studio can't serialize every request behind it: everyone else
    gets the last known value immediately.
    """
    now = time.monotonic()
    with _models_lock:
        fresh = now - _models_cache["at"] < MODELS_CACHE_TTL
        snapshot = (_models_cache["ids"], _models_cache["ok"])
    if fresh:
        return snapshot
    if not _models_fetch_lock.acquire(blocking=False):
        return snapshot  # another thread is already asking; don't pile up
    try:
        with _models_lock:  # it may have refreshed while we waited on the lock
            if time.monotonic() - _models_cache["at"] < MODELS_CACHE_TTL:
                return _models_cache["ids"], _models_cache["ok"]
        try:
            resp = LOCAL_SESSION.get(
                f"{get_config().lmstudio_base_url}/v1/models", timeout=5, allow_redirects=False,
            )
            resp.raise_for_status()
            ids = {m["id"] for m in ((resp.json() or {}).get("data") or []) if m.get("id")}
            ok = True
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            ids, ok = set(), False
        with _models_lock:
            _models_cache.update(ids=ids, at=time.monotonic(), ok=ok)
        return ids, ok
    finally:
        _models_fetch_lock.release()


def lmstudio_context_lengths():
    """{model_id: loaded_context_length} from LM Studio's native API.

    Only loaded models report a context length, so a JIT-loaded model is simply
    absent until its first request has loaded it. Same lock discipline as
    lmstudio_model_ids(): the network call never happens under the cache lock,
    and at most one thread makes it.
    """
    now = time.monotonic()
    with _ctx_lock:
        if now - _ctx_cache["at"] < MODELS_CACHE_TTL:
            return _ctx_cache["lengths"]
        snapshot = _ctx_cache["lengths"]
    if not _ctx_fetch_lock.acquire(blocking=False):
        return snapshot
    try:
        lengths = {}
        try:
            resp = LOCAL_SESSION.get(
                f"{get_config().lmstudio_base_url}/api/v0/models", timeout=5, allow_redirects=False,
            )
            resp.raise_for_status()
            for m in (resp.json() or {}).get("data") or []:
                n = m.get("loaded_context_length")
                if m.get("id") and isinstance(n, int) and n > 0:
                    lengths[m["id"]] = n
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            lengths = snapshot  # keep the last good answer rather than forgetting
        with _ctx_lock:
            _ctx_cache.update(lengths=lengths, at=time.monotonic())
        return lengths
    finally:
        _ctx_fetch_lock.release()


def chars_per_token():
    with _ratio_lock:
        return _ratio["chars_per_token"]


def _observe_token_usage(sent_chars, input_tokens):
    """Refine the chars-per-token estimate from what LM Studio actually counted.

    An exponential moving average over real traffic beats any fixed constant,
    because the ratio depends on the tool schemas and code in the prompt.
    """
    if sent_chars <= 0 or not isinstance(input_tokens, int) or input_tokens <= 0:
        return
    observed = sent_chars / input_tokens
    if not 1.0 < observed < 20.0:
        return  # implausible; don't let a parsing accident poison the estimate
    with _ratio_lock:
        n = _ratio["samples"]
        weight = 0.5 if n < 3 else 0.15
        _ratio["chars_per_token"] += weight * (observed - _ratio["chars_per_token"])
        _ratio["samples"] = n + 1


def _log(fmt, *args):
    # Byte-identical stderr format: the routing line is documented proof of
    # where a request went, so no timestamp or level may be added here.
    text = fmt % args
    sys.stderr.write("[proxy] " + text + "\n")
    if _log_sinks:
        ts = time.time()
        # Snapshot under the lock, call outside it: a slow sink must not
        # block a proxy thread that is logging.
        with _log_sinks_lock:
            sinks = tuple(_log_sinks)
        for sink in sinks:
            try:
                sink(ts, text)
            except Exception:
                pass  # a broken console must never break the proxy


_log_sinks = []
_log_sinks_lock = threading.Lock()


def add_log_sink(sink):
    """Subscribe to log lines. `sink` is called as sink(ts, text) with the
    monotonic-independent wall time and the message WITHOUT the "[proxy] "
    prefix. Called from proxy worker threads, so a GUI sink must marshal onto
    its own thread rather than touching widgets directly."""
    with _log_sinks_lock:
        _log_sinks.append(sink)


def remove_log_sink(sink):
    with _log_sinks_lock:
        if sink in _log_sinks:
            _log_sinks.remove(sink)


def _pool_stats(session, url):
    """(opened, served, avail, maxsize) for the connection pool serving `url`.

    Absolute counters, never a delta: under concurrency a delta cannot be
    attributed to one request. Read `opened/served` over a whole session -- that
    ratio is the handshake rate. Every attribute read here is underscore-free,
    and the call still degrades rather than raising: diagnostics must never
    break the proxy. The pool is not looked up by URL -- requests 2.34.2 builds
    a different PoolKey for connection_from_url than the real send path, so that
    lookup returns a phantom pool whose counters are permanently zero. Instead
    this is a host-matched aggregation over poolmanager.pools.
    """
    try:
        host = urlsplit(url).hostname
        pm = session.get_adapter(url).poolmanager
        # requests may hold more than one pool per host (TLS-derived PoolKey
        # differs from the one connection_from_url would build), and only one
        # of them carries real traffic, so counters are summed across every
        # pool for that host.
        opened = served = 0
        busiest = None
        # Snapshot keys first: pm.pools is mutated by other threads.
        for key in list(pm.pools.keys()):
            po = pm.pools.get(key)
            if po is None or po.host != host:
                continue
            opened += po.num_connections
            served += po.num_requests
            if busiest is None or po.num_requests > busiest.num_requests:
                busiest = po
        if busiest is None:
            return -1, -1, -1, -1
        # pool.pool is a LifoQueue urllib3 pre-fills with None placeholders,
        # so qsize() counts free slots, never idle connections.
        # avail/maxsize come from the busiest pool: summing free slots across
        # a phantom pool would be meaningless.
        avail = busiest.pool.qsize() if busiest.pool is not None else -1
        return opened, served, avail, busiest.pool.maxsize
    except Exception:
        return -1, -1, -1, -1


def estimate_input_tokens(body_bytes):
    return int(len(body_bytes) / max(chars_per_token(), 1.0))


def _encode_body(body):
    """The exact bytes sent to LM Studio.

    The context guard measures these and the calibrator counts them, so every
    path that produces the outbound body goes through here -- an ensure_ascii
    drift between two call sites would make the guard do arithmetic on bytes
    nothing ever sends.
    """
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def _fit_to_context_budget(local_id, outbound, body):
    """The bytes to send, with max_tokens clamped to fit -- or a refusal.

    LM Studio does not error on an over-long prompt; it drops the front of it.
    The model then answers confidently about a conversation it only half saw,
    which is indistinguishable from success until you check the work. So the
    PROMPT is never allowed past the budget.

    max_tokens is a different thing: a ceiling on the reply, not an allocation.
    Refusing because the client reserved more than is left threw away requests
    that fit -- a 29039-token prompt against a 38860-token budget, refused over
    32000 tokens of reply nobody was going to spend. It is clamped down to the
    headroom instead. The prompt still arrives whole, and a reply that exhausts
    its ceiling ends with stop_reason "max_tokens", which is visible; a
    truncated prompt is not. That is the trade, and it is one-directional.

    Returns the bytes to send. The caller must use the return value: the clamp
    lives in the bytes, not in `body`.
    """
    cfg = get_config()
    limit = lmstudio_context_lengths().get(local_id) or cfg.local_context_tokens
    if not limit:
        return outbound  # model not loaded yet and no override; can't judge

    budget = int(limit * cfg.local_context_margin)
    estimated = estimate_input_tokens(outbound)
    reserved = body.get("max_tokens")
    reserved = reserved if isinstance(reserved, int) and reserved > 0 else 0
    needed = estimated + reserved
    if needed <= budget:
        return outbound

    headroom = budget - estimated
    if headroom <= 0:
        raise RoutingError(400, (
            f'this task does not fit in the local model "{local_id}": it needs about '
            f"{needed} tokens ({estimated} of prompt + {reserved} reserved for the reply) "
            f"but the model was loaded with a {limit}-token context "
            f"({budget} usable after margin). Make the task smaller: give the "
            f"employee less file content, split it into smaller subtasks, or hand "
            f"the task back to the boss model. Refused rather than truncated, so "
            f"nothing silently answers from a partial prompt."
        ))
    if headroom < cfg.local_context_reply_floor:
        raise RoutingError(400, (
            f'this task leaves no room for a reply from the local model "{local_id}": '
            f"the prompt is about {estimated} tokens of the {budget} usable "
            f"({limit}-token context after margin), leaving only {headroom} for the "
            f"answer -- under the {cfg.local_context_reply_floor}-token minimum, where a "
            f"reply stops mid-sentence and reads like a bad answer instead of an "
            f"interrupted one. Make the task smaller: give the employee less file "
            f"content, split it into smaller subtasks, or hand the task back to the "
            f"boss model. Refused rather than answered in a space too small to finish."
        ))

    # Only ever LOWERS what the client asked for: reaching here needs both
    # `needed > budget` and `headroom > 0`, which together force
    # reserved > headroom. A min() would be dead code -- do not "simplify" the
    # branch order, it is what makes that true.
    #
    # No re-estimating after the clamp. The new value is strictly smaller, and a
    # smaller non-negative integer never renders wider, so the re-encoded body is
    # never longer than the one just measured; estimate_input_tokens is monotonic
    # in length, so the check that just passed still holds. Re-estimating would
    # recover a token or two and reopen the loop clamp -> length -> estimate ->
    # headroom -> clamp.
    _log('context guard: "%s" max_tokens %d -> %d (prompt ~%d of %d usable, '
         "%d-token context)", local_id, reserved, headroom, estimated, budget, limit)
    return _encode_body({**body, "max_tokens": headroom})


def local_model_for(model, cfg=None):
    """The LM Studio model id behind `model`, or None if this isn't local.

    Only the configured prefix routes local. A bare id is never inspected
    against LM Studio's loaded list: that made routing depend on whether a
    network call happened to succeed, which is how conversations meant for the
    local box ended up at api.anthropic.com.
    """
    cfg = get_config() if cfg is None else cfg
    if not isinstance(model, str) or not model.startswith(cfg.local_model_prefix):
        return None
    return model[len(cfg.local_model_prefix):].strip() or ""


def _without(node, *keys):
    return {k: v for k, v in node.items() if k not in keys}


def _clean_block(block):
    """One content block: drop its cache_control marker, recurse into the
    nested blocks of a tool_result. Deliberately does NOT walk input_schema or
    tool_use inputs — a JSON schema is allowed to have a property called
    cache_control and deleting it corrupts the schema."""
    if not isinstance(block, dict):
        return block
    out = _without(block, "cache_control")
    if out.get("type") == "tool_result" and isinstance(out.get("content"), list):
        out["content"] = [_clean_block(b) for b in out["content"]]
    return out


def _clean_content(content):
    if not isinstance(content, list):
        return content
    return [
        _clean_block(b) for b in content
        if not (isinstance(b, dict) and b.get("type") in LOCAL_DROP_BLOCK_TYPES)
    ]


def _block_text(content):
    """Best-effort plain text of a content value."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            b.get("text", "") for b in content
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        ]
        return "\n\n".join(p for p in parts if p)
    return ""


def _sanitize_messages(messages):
    """Strip block-level cache_control and thinking blocks, and turn the
    mid-conversation `role: "system"` entries Claude Code sends into user
    turns, which the Anthropic message schema actually permits."""
    out = []
    for msg in messages:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        clean = _without(msg, "cache_control")
        if clean.get("role") == "system":
            clean["role"] = "user"
            clean["content"] = _block_text(clean.get("content"))
            if not clean["content"]:
                continue
            out.append(clean)
            continue
        if "content" in clean:
            clean["content"] = _clean_content(clean["content"])
            if isinstance(clean["content"], list) and not clean["content"]:
                continue  # nothing survived (a thinking-only assistant turn)
        out.append(clean)
    return out


def _flatten_system(system):
    """Claude Code sends `system` as text blocks; LM Studio wants a string."""
    if not isinstance(system, list):
        return system
    parts = []
    for block in system:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n\n".join(p for p in parts if p)


def sanitize_for_lmstudio(payload, model_id):
    """A copy of `payload` LM Studio can accept. Never mutates its input."""
    body = _without(payload, "cache_control", *LOCAL_DROP_FIELDS)
    body["model"] = model_id
    if "system" in body:
        flat = _flatten_system(body["system"])
        if flat:
            body["system"] = flat
        else:
            body.pop("system")
    if isinstance(body.get("messages"), list):
        body["messages"] = _sanitize_messages(body["messages"])
    if isinstance(body.get("tools"), list):
        body["tools"] = [
            _without(t, "cache_control", *LOCAL_DROP_TOOL_FIELDS) if isinstance(t, dict) else t
            for t in body["tools"]
        ]
    return body


def route_request(body, content_encoding=None):
    """Pick the upstream for a request body.

    Returns (base_url, outbound_body, is_local, model_id_for_log).
    Raises RoutingError rather than guessing. A body we could not parse is an
    error, not a reason to forward the conversation to Anthropic.
    """
    # Snapshot first: the early return below reads `cfg`, and a name assigned
    # anywhere in a function is local throughout it -- a later assignment would
    # leave that early return unbound.
    cfg = get_config()
    if not body:
        return cfg.anthropic_upstream_base_url, body, False, None

    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        hint = ""
        if content_encoding and content_encoding.strip().lower() not in ("", "identity"):
            hint = (f" (the request carries Content-Encoding: {content_encoding}; "
                    "this proxy does not decompress request bodies)")
        raise RoutingError(400, f"request body is not valid JSON, refusing to route it: {exc}{hint}")
    if not isinstance(payload, dict):
        raise RoutingError(400, "request body is not a JSON object, refusing to route it")

    model = payload.get("model")
    local_id = local_model_for(model, cfg)
    if local_id is None:
        return cfg.anthropic_upstream_base_url, body, False, model

    if not local_id:
        raise RoutingError(400, f'model "{model}" is the {cfg.local_model_prefix!r} prefix with no model id after it')

    if cfg.local_model_strict:
        ids, ok = lmstudio_model_ids()
        if ok and local_id not in ids:
            raise RoutingError(
                404,
                f'LM Studio has no model "{local_id}" (loaded: {", ".join(sorted(ids)) or "nothing"}). '
                f"Load it, or set LOCAL_MODEL_STRICT=0 to send it anyway.",
            )

    # Swap before the context guard below, not after: the guard needs
    # lmstudio_context_lengths() to know the model's real window, and that is
    # only populated for a LOADED model. A swap placed after the guard (as a
    # previous version of this code did, in _handle_inner) leaves an
    # over-long prompt unchecked for exactly the not-yet-loaded model the
    # swap exists to serve. Swap latency (~11s) is now counted inside the
    # timing line's route= field, since this runs before `self._t["route"]`
    # is stamped by the caller.
    if cfg.local_auto_swap:
        # A swap tears down and reloads the LM Studio instance, which would
        # break a request currently streaming from the model that's about to
        # be unloaded. Refuse the swap rather than interrupt a live generation.
        if not _await_local_drain():
            raise RoutingError(
                503,
                "a model swap could not start because a local request is "
                "still in flight",
            )
        try:
            result = model_manager.ensure_loaded(
                cfg.lmstudio_base_url, local_id,
                on_progress=lambda text: _log("swap %s", text),
            )
        except model_manager.SwapError as exc:
            raise RoutingError(502, str(exc))
        if result == "swapped":
            _log("swapped in %s", local_id)
            # Only the context-length cache is invalidated: it is keyed by
            # loaded_context_length from /api/v0/models and was either empty
            # or stale for local_id before this swap. _models_cache (the
            # OpenAI-shaped /v1/models id list, used by the strict check
            # above) lists every DOWNLOADED model regardless of load state,
            # so a swap never changes its contents and it needs no reset.
            with _ctx_lock:
                _ctx_cache.update({"lengths": {}, "at": 0.0})

    body_out = sanitize_for_lmstudio(payload, local_id)
    outbound = _encode_body(body_out)
    if cfg.local_context_guard:
        # Rebinding `outbound` is the point: _handle sends this exact object
        # (data=outbound) and then measures the same name to calibrate the token
        # estimator (_observe_token_usage(len(outbound), ...)). Clamping here,
        # before the return, means exactly one bytes object crosses this
        # boundary -- there is no second value for the calibrator to go stale
        # against. A clamp applied in _handle instead would reintroduce that.
        outbound = _fit_to_context_budget(local_id, outbound, body_out)
    return cfg.lmstudio_base_url, outbound, True, model


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Ship client bytes the moment they are written: a buffered wfile would
    # batch the SSE relay and delay every streamed token behind a Nagle timer.
    disable_nagle_algorithm = True

    def log_message(self, fmt, *args):
        _log(fmt, *args)

    def log_request(self, *args):
        pass  # routing decisions are logged explicitly instead

    def handle_one_request(self):
        """A client that goes away is normal traffic, not a server fault:
        Claude Code resets idle keep-alive connections, and a cancelled
        request drops one mid-flight. The base method lets both escape to
        socketserver.handle_error, which prints a full traceback per
        occurrence. Only the two connection-loss errors are swallowed --
        everything else still reaches handle_error and is still printed, and
        neither of these can arrive from the upstream leg: urllib3 turns a
        socket error into ProtocolError and requests into RequestException,
        both of which the relay already handles."""
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _read_chunked_body(self):
        """RFC 9112 chunked transfer decoding. Reading this properly matters
        twice over: the body isn't lost, and the framing doesn't stay in the
        socket to be misparsed as the next request line."""
        chunks = []
        total = 0
        while True:
            line = self.rfile.readline(65536)
            if not line:
                raise RoutingError(400, "connection closed inside a chunked body")
            size_field = line.split(b";", 1)[0].strip()
            try:
                size = int(size_field, 16)
            except ValueError:
                raise RoutingError(400, "malformed chunk size in a chunked request body")
            if size == 0:
                break
            total += size
            if total > MAX_CHUNKED_BODY:
                raise RoutingError(413, "chunked request body too large")
            data = self.rfile.read(size)
            if len(data) != size:
                raise RoutingError(400, "truncated chunk in a chunked request body")
            chunks.append(data)
            if self.rfile.read(2) != b"\r\n":
                raise RoutingError(400, "missing CRLF after a chunk")
        while True:  # trailer section, terminated by a blank line
            line = self.rfile.readline(65536)
            if not line or line in (b"\r\n", b"\n"):
                break
        return b"".join(chunks)

    def _read_body(self):
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            return self._read_chunked_body()
        raw = self.headers.get("Content-Length")
        if raw is None or raw.strip() == "":
            return b""
        try:
            length = int(raw.strip())
            if length < 0:
                raise ValueError(raw)
        except ValueError:
            raise RoutingError(400, f"invalid Content-Length: {raw!r}")
        return self.rfile.read(length) if length else b""

    def _outbound_headers(self, skip):
        """Client headers minus `skip`, with repeated fields preserved by
        comma-joining them. `anthropic-beta` arrives more than once and
        collapsing it to the last value silently strips capabilities whose
        paired body fields are still there."""
        order = []
        merged = {}
        for key, value in self.headers.items():
            low = key.lower()
            if low in skip:
                continue
            if low in merged:
                merged[low] = (merged[low][0], merged[low][1] + ", " + value)
            else:
                merged[low] = (key, value)
                order.append(low)
        return {merged[low][0]: merged[low][1] for low in order}

    def _handle(self, method):
        # Reset per REQUEST, not per connection: protocol_version = "HTTP/1.1"
        # means one handler instance serves many keep-alive requests serially,
        # so a dict built in __init__ would blend them together.
        self._t = {
            "t0": time.monotonic(), "method": method,
            "leg": "-", "status": "-", "outcome": "-", "conn": "?",
            "attempt": 1, "read": None, "route": None, "upstream": None,
            "cfb": None, "in": 0, "chunks": 0, "gapmax": 0.0,
        }
        # Reset per request too, not per connection -- see the comment above.
        self._inflight_held = False
        # try/finally, never try/except: handle_one_request deliberately lets
        # BrokenPipeError and ConnectionResetError propagate to its own handler,
        # and swallowing them here would silently disable that.
        try:
            self._handle_inner(method)
        finally:
            # Must run here, not just on the happy path: an abort, a client
            # disconnect or an exception mid-relay must still release, or a
            # leaked count blocks every future swap forever.
            if getattr(self, "_inflight_held", False):
                _release_local_inflight()
                self._inflight_held = False
            self._log_timing()

    def _handle_inner(self, method):
        try:
            body = self._read_body()
            self._t["read"] = time.monotonic()
            self._t["in"] = len(body or b"")
            target, outbound, is_local, model = route_request(
                body, self.headers.get("Content-Encoding"))
            self._t["route"] = time.monotonic()
        except RoutingError as exc:
            self._t["outcome"] = "routing_error"
            self._t["status"] = exc.status
            self._send_error(exc.status, exc.message)
            return
        self._t["leg"] = "local" if is_local else "anthropic"
        # Counted from here (not inside route_request) so it covers exactly the
        # window a swap must wait out: from routing decided to relay finished.
        # There is a residual race between ensure_loaded (inside route_request,
        # above) returning and this increment: another thread could begin a
        # swap in that gap. Dispatch is sequential here, so it is not reachable
        # in practice, and closing it fully would mean holding the swap lock
        # across the whole relay -- serialising all local traffic to do it.
        if is_local:
            _acquire_local_inflight()
            self._inflight_held = True

        self.log_message(
            "%s  %s -> %s", self.path, model or "(no model)",
            "LM Studio" if is_local else "Anthropic",
        )

        skip = set(REQUEST_STRIP_HEADERS)
        session = ANTHROPIC_SESSION
        if is_local:
            skip |= LOCAL_STRIP_HEADERS
            session = LOCAL_SESSION
        headers = self._outbound_headers(skip)

        # ANTHROPIC_SESSION pools connections; the far end can close one while
        # it sits idle, and the next request picks the dead socket and fails
        # with ECONNRESET before any response byte arrives. Retrying once is
        # safe here specifically: `outbound` is fully-buffered bytes and this
        # `except` fires only when session.request() itself raised, i.e.
        # nothing was sent to the client yet, so a re-send is a complete
        # re-send. Only for the Anthropic leg — the local leg's fast 502 is
        # documented behaviour. ConnectTimeout subclasses both ConnectionError
        # and Timeout; excluding Timeout keeps a real stall from paying for a
        # second 300s wait.
        attempts = 2 if not is_local else 1
        for attempt in range(attempts):
            try:
                upstream = session.request(
                    method, target + self.path,
                    headers=headers, data=outbound,
                    # 10s bounds only the dial; the 300s read timeout is the
                    # max gap between streamed bytes and must not shrink.
                    stream=True, timeout=(10, 300), allow_redirects=False,
                )
                self._t["upstream"] = time.monotonic()
                self._t["attempt"] = attempt + 1
                try:
                    conn = getattr(upstream.raw, "_connection", None)
                    if conn is None:
                        self._t["conn"] = "?"
                    else:
                        with _seen_conns_lock:
                            if conn in _seen_conns:
                                self._t["conn"] = "reuse"
                            else:
                                _seen_conns.add(conn)
                                self._t["conn"] = "new"
                except Exception:
                    self._t["conn"] = "?"
                break
            except requests.RequestException as exc:
                retry = (
                    attempt + 1 < attempts
                    and isinstance(exc, requests.ConnectionError)
                    and not isinstance(exc, requests.Timeout)
                )
                if retry:
                    self.log_message(
                        "retrying %s after connection error: %s",
                        target + self.path, exc,
                    )
                    continue
                self._t["outcome"] = "upstream_error"
                self._send_error(502, f"could not reach {target}: {exc}")
                return

        bodyless = method == "HEAD" or upstream.status_code in (204, 304)
        # Writing the response head is a write to the client like any other,
        # and a cancel in the window between "request sent upstream" and
        # "first byte back" lands exactly here. Unguarded it escapes _handle
        # entirely, skipping the relay's `finally` below, and the upstream
        # response survives until the traceback pinning it is collected.
        try:
            self.send_response(upstream.status_code)
            self._t["status"] = upstream.status_code
            for key, value in upstream.headers.items():
                if key.lower() not in RESPONSE_STRIP_HEADERS:
                    self.send_header(key, value)

            if not bodyless:
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            self._t["outcome"] = "client_gone"
            # Same close the relay's `finally` makes. On a response whose body
            # was never read, close() drops the upstream socket instead of
            # returning it to the pool, so Anthropic sees the cancel at once;
            # after a complete read it is a no-op and keep-alive survives.
            upstream.close()
            self.close_connection = True
            return
        if bodyless:
            self._t["outcome"] = "ok"
            upstream.close()
            return

        # Read-only sniff of the first few KB of a local response to find the
        # token count LM Studio actually charged, which calibrates the estimate
        # the context guard uses. Never alters what is forwarded.
        sniff = bytearray() if is_local else None
        _last = self._t["t0"]
        try:
            while True:
                # read1 returns as soon as any bytes are available. iter_content
                # and read() block until their buffer fills, which buffers the
                # stream: Claude Code stalls and SSE keep-alive pings are lost.
                chunk = upstream.raw.read1(65536, decode_content=True)
                if not chunk:
                    break
                self.wfile.write(b"%X\r\n" % len(chunk) + chunk + b"\r\n")
                self.wfile.flush()
                now = time.monotonic()
                if self._t["cfb"] is None:
                    self._t["cfb"] = now
                else:
                    gap = now - _last
                    if gap > self._t["gapmax"]:
                        self._t["gapmax"] = gap
                _last = now
                self._t["chunks"] += 1
                if sniff is not None:
                    try:
                        sniff += chunk
                        found = _USAGE_RE.search(sniff)
                        if found:
                            _observe_token_usage(len(outbound), int(found.group(1)))
                            sniff = None
                        elif len(sniff) > 16384:
                            sniff = None  # not in the preamble; stop looking
                    except Exception:
                        sniff = None  # calibration must never break the relay
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            self._t["outcome"] = "ok"
        except (BrokenPipeError, ConnectionResetError):
            self._t["outcome"] = "client_gone"
            self.close_connection = True  # client hung up; nothing to report to
        except Exception as exc:
            self._t["outcome"] = "stream_abort"
            # Read timeout or protocol error mid-stream. Do NOT write the
            # terminating chunk: that would tell the client a truncated
            # response was complete. Drop the connection so it sees a failure.
            self.log_message("ERROR stream aborted from %s: %r", target, exc)
            self.close_connection = True
        finally:
            upstream.close()

    def _log_timing(self):
        """One line per request. Prefixed "timing" so `grep -v timing`
        reproduces the documented log format exactly."""
        t = getattr(self, "_t", None)
        if not t:
            return
        try:
            t0 = t["t0"]
            end = time.monotonic()

            def ms(stamp):
                return "-" if stamp is None else f"{(stamp - t0) * 1000:.1f}"

            cfg = get_config()
            session = LOCAL_SESSION if t["leg"] == "local" else ANTHROPIC_SESSION
            url = cfg.lmstudio_base_url if t["leg"] == "local" else cfg.anthropic_upstream_base_url
            opened, served, avail, maxsize = _pool_stats(session, url)
            _log(
                "timing leg=%s %s %s status=%s outcome=%s conn=%s "
                "conns=%d reqs=%d avail=%d/%d attempt=%d "
                "read=%s route=%s upstream=%s cfb=%s total=%.1f "
                "in=%d chunks=%d gapmax=%.1f",
                t["leg"], t["method"], self.path, t["status"], t["outcome"],
                t["conn"], opened, served, avail, maxsize, t["attempt"],
                ms(t["read"]), ms(t["route"]), ms(t["upstream"]), ms(t["cfb"]),
                (end - t0) * 1000, t["in"], t["chunks"], t["gapmax"] * 1000,
            )
        except Exception:
            pass  # instrumentation must never break a request

    def _send_error(self, code, message):
        self.log_message("ERROR %s %s: %s", code, self.path, message)
        payload = json.dumps({
            "type": "error",
            "error": {"type": ERROR_TYPES.get(code, "api_error"), "message": message},
        }, ensure_ascii=False).encode("utf-8")
        self.close_connection = True
        # Writes to a client that may already be gone. There is nobody left to
        # report the failure to and the connection is closing regardless, so
        # swallowing is the whole handling. No upstream response exists on
        # either path that reaches here, so there is nothing to close.
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        self._handle("GET")

    def do_HEAD(self):
        self._handle("HEAD")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_PATCH(self):
        self._handle("PATCH")

    def do_DELETE(self):
        self._handle("DELETE")

    def do_OPTIONS(self):
        self._handle("OPTIONS")


class ProxyServer:
    """Owns the listening socket and the thread serving it.

    Constructing this binds the port, so a conflict raises here rather than
    later; `address` is therefore valid before `start()`. Pass port 0 to let
    the OS choose and read the real port back from `address`.

    `daemon_threads` is inherited `True` from `ThreadingHTTPServer`, so a
    `stop()` during an active streamed response kills that response abruptly.
    That is intended -- a user pressing Stop wants the proxy down -- but it is
    a real behaviour worth stating.

    A stopped instance is spent: its listening socket is closed and it cannot
    be restarted, so callers restart by constructing a new `ProxyServer`.
    """

    def __init__(self, host=None, port=None):
        cfg = get_config()
        # Resolved at call time, not at class-definition time: default arguments
        # would freeze these as they were when the class body ran, so a config
        # change would never reach a bare ProxyServer().
        host = cfg.proxy_host if host is None else host
        port = cfg.proxy_port if port is None else port
        self._server = ThreadingHTTPServer((host, port), ProxyHandler)
        self._thread = None
        self._closed = False

    @property
    def address(self):
        """(host, port) actually bound -- not necessarily what was asked for."""
        return self._server.server_address[:2]

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def start(self):
        if self._closed:
            raise RuntimeError("this ProxyServer was stopped; construct a new one")
        if self.running:
            return
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="proxy-serve",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout=5.0):
        """Idempotent. Returns True if the serve thread exited cleanly.

        Always releases the listening socket, including when the server was
        never started or its thread has already died -- returning early in
        those cases would report success while leaking the port, and the next
        bind of it fails with EADDRINUSE.
        """
        if self._closed:
            return True
        stopped = True
        try:
            if self.running:
                # shutdown() blocks until serve_forever()'s loop exits, so calling
                # it from inside a request handler would deadlock. It is safe here
                # only because serve_forever runs on self._thread, never on the
                # caller's.
                self._server.shutdown()
                self._thread.join(timeout)
                stopped = not self._thread.is_alive()
        finally:
            # Release the listening socket even if the join timed out -- this is
            # what allows an immediate rebind of the same port.
            self._server.server_close()
            self._closed = True
        self._thread = None
        return stopped


def main():
    try:
        import urllib3
        if int(urllib3.__version__.split(".")[0]) < 2:
            _log("%s",
                 f"FATAL: urllib3 {urllib3.__version__} is too old; "
                 "raw.read1() needs urllib3 >= 2. pip install -r requirements.txt")
            return 1
    except (ImportError, ValueError):
        pass

    cfg = get_config()
    server = ProxyServer(cfg.proxy_host, cfg.proxy_port)
    ids, ok = lmstudio_model_ids()
    loaded = sorted(ids)
    _log("%s", f"listening on http://{cfg.proxy_host}:{cfg.proxy_port}")
    _log("%s", f"\"{cfg.local_model_prefix}...\" -> {cfg.lmstudio_base_url} (LM Studio >= 0.4.1)")
    if not ok:
        state = "(unreachable — local requests will 502 until it is up)"
    else:
        state = ", ".join(loaded) if loaded else "(nothing)"
    _log("%s", f"LM Studio has loaded: {state}")
    _log("%s", f"everything else -> {cfg.anthropic_upstream_base_url}")
    # ANTHROPIC_SESSION keeps trust_env on purpose (a corporate proxy may be
    # real); this log line records what it actually resolves, nothing more.
    _log("%s", f"upstream proxy: {requests.utils.get_environ_proxies(cfg.anthropic_upstream_base_url)}")
    server.start()
    stop = threading.Event()
    try:
        stop.wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
