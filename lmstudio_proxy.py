#!/usr/bin/env python3
"""Anthropic API proxy that adds LM Studio's local models to Claude Code.

Routing is by model id, and it fails *closed*:

    model "local/<id>"  -> LM Studio, as "<id>"
    everything else     -> api.anthropic.com
    body present but unparseable, or an unusable "local/" id -> error
    local request too large for the model's context            -> error

The context check exists because LM Studio truncates an over-long prompt
instead of rejecting it, and a truncated prompt is indistinguishable from a
successful one until you check the work.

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
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

LMSTUDIO_BASE_URL = os.environ.get("LMSTUDIO_BASE_URL", "http://127.0.0.1:1234").rstrip("/")
# An empty prefix would make *every* model id local, so it is not allowed.
LOCAL_MODEL_PREFIX = os.environ.get("LOCAL_MODEL_PREFIX", "local/") or "local/"
ANTHROPIC_UPSTREAM_BASE_URL = os.environ.get("ANTHROPIC_UPSTREAM_BASE_URL", "https://api.anthropic.com").rstrip("/")
PROXY_HOST = os.environ.get("PROXY_HOST", "127.0.0.1")
PROXY_PORT = int(os.environ.get("PROXY_PORT", "8787"))
# When LM Studio answers /v1/models, reject a local/<id> it doesn't list rather
# than shipping the request off and hoping. Set to 0 if you rely on JIT loading
# of models that /v1/models doesn't advertise.
LOCAL_MODEL_STRICT = os.environ.get("LOCAL_MODEL_STRICT", "1") not in ("0", "false", "no")
# Refuse a local request that cannot fit in the model's context instead of
# letting LM Studio truncate it silently -- a truncated prompt is how an
# employee ends up confidently reporting work it never did.
LOCAL_CONTEXT_GUARD = os.environ.get("LOCAL_CONTEXT_GUARD", "1") not in ("0", "false", "no")
# Context to assume when LM Studio can't tell us (model not loaded yet). 0 =
# don't guess, skip the check for that request.
LOCAL_CONTEXT_TOKENS = int(os.environ.get("LOCAL_CONTEXT_TOKENS", "0") or 0)
# Headroom for estimation error and the chat template's own overhead.
LOCAL_CONTEXT_MARGIN = float(os.environ.get("LOCAL_CONTEXT_MARGIN", "0.92"))
# Starting guess, refined from LM Studio's reported input_tokens as requests go
# by. Lower = more conservative (estimates more tokens for the same bytes).
DEFAULT_CHARS_PER_TOKEN = 3.5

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
_ratio = {"chars_per_token": DEFAULT_CHARS_PER_TOKEN, "samples": 0}
_ratio_lock = threading.Lock()

# One session per leg, reused across requests: a fresh Session per message
# means a fresh TCP+TLS handshake to api.anthropic.com every time.
ANTHROPIC_SESSION = requests.Session()
LOCAL_SESSION = requests.Session()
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
                f"{LMSTUDIO_BASE_URL}/v1/models", timeout=5, allow_redirects=False,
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
                f"{LMSTUDIO_BASE_URL}/api/v0/models", timeout=5, allow_redirects=False,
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


def estimate_input_tokens(body_bytes):
    return int(len(body_bytes) / max(chars_per_token(), 1.0))


def _enforce_context_budget(local_id, outbound, payload):
    """Refuse a request that cannot fit, rather than let it be truncated.

    LM Studio does not error on an over-long prompt; it drops the front of it.
    The model then answers confidently about a conversation it only half saw,
    which is indistinguishable from success until you check the work.
    """
    limit = lmstudio_context_lengths().get(local_id) or LOCAL_CONTEXT_TOKENS
    if not limit:
        return  # model not loaded yet and no override configured; can't judge

    budget = int(limit * LOCAL_CONTEXT_MARGIN)
    estimated = estimate_input_tokens(outbound)
    reserved = payload.get("max_tokens")
    reserved = reserved if isinstance(reserved, int) and reserved > 0 else 0
    needed = estimated + reserved
    if needed <= budget:
        return

    raise RoutingError(400, (
        f'this task does not fit in the local model "{local_id}": it needs about '
        f"{needed} tokens ({estimated} of prompt + {reserved} reserved for the reply) "
        f"but the model was loaded with a {limit}-token context "
        f"({budget} usable after margin). Make the task smaller: give the "
        f"employee less file content, split it into smaller subtasks, or hand "
        f"the task back to the boss model. Refused rather than truncated, so "
        f"nothing silently answers from a partial prompt."
    ))


def local_model_for(model):
    """The LM Studio model id behind `model`, or None if this isn't local.

    Only the configured prefix routes local. A bare id is never inspected
    against LM Studio's loaded list: that made routing depend on whether a
    network call happened to succeed, which is how conversations meant for the
    local box ended up at api.anthropic.com.
    """
    if not isinstance(model, str) or not model.startswith(LOCAL_MODEL_PREFIX):
        return None
    return model[len(LOCAL_MODEL_PREFIX):].strip() or ""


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
    if not body:
        return ANTHROPIC_UPSTREAM_BASE_URL, body, False, None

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
    local_id = local_model_for(model)
    if local_id is None:
        return ANTHROPIC_UPSTREAM_BASE_URL, body, False, model

    if not local_id:
        raise RoutingError(400, f'model "{model}" is the {LOCAL_MODEL_PREFIX!r} prefix with no model id after it')

    if LOCAL_MODEL_STRICT:
        ids, ok = lmstudio_model_ids()
        if ok and local_id not in ids:
            raise RoutingError(
                404,
                f'LM Studio has no model "{local_id}" (loaded: {", ".join(sorted(ids)) or "nothing"}). '
                f"Load it, or set LOCAL_MODEL_STRICT=0 to send it anyway.",
            )

    outbound = json.dumps(
        sanitize_for_lmstudio(payload, local_id), ensure_ascii=False,
    ).encode("utf-8")
    if LOCAL_CONTEXT_GUARD:
        _enforce_context_budget(local_id, outbound, payload)
    return LMSTUDIO_BASE_URL, outbound, True, model


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[proxy] " + (fmt % args) + "\n")

    def log_request(self, *args):
        pass  # routing decisions are logged explicitly instead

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
        try:
            body = self._read_body()
            target, outbound, is_local, model = route_request(
                body, self.headers.get("Content-Encoding"))
        except RoutingError as exc:
            self._send_error(exc.status, exc.message)
            return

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

        try:
            upstream = session.request(
                method, target + self.path,
                headers=headers, data=outbound,
                stream=True, timeout=300, allow_redirects=False,
            )
        except requests.RequestException as exc:
            self._send_error(502, f"could not reach {target}: {exc}")
            return

        self.send_response(upstream.status_code)
        for key, value in upstream.headers.items():
            if key.lower() not in RESPONSE_STRIP_HEADERS:
                self.send_header(key, value)

        bodyless = method == "HEAD" or upstream.status_code in (204, 304)
        if not bodyless:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        if bodyless:
            upstream.close()
            return

        # Read-only sniff of the first few KB of a local response to find the
        # token count LM Studio actually charged, which calibrates the estimate
        # the context guard uses. Never alters what is forwarded.
        sniff = bytearray() if is_local else None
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
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True  # client hung up; nothing to report to
        except Exception as exc:
            # Read timeout or protocol error mid-stream. Do NOT write the
            # terminating chunk: that would tell the client a truncated
            # response was complete. Drop the connection so it sees a failure.
            self.log_message("ERROR stream aborted from %s: %r", target, exc)
            self.close_connection = True
        finally:
            upstream.close()

    def _send_error(self, code, message):
        self.log_message("ERROR %s %s: %s", code, self.path, message)
        payload = json.dumps({
            "type": "error",
            "error": {"type": ERROR_TYPES.get(code, "api_error"), "message": message},
        }, ensure_ascii=False).encode("utf-8")
        self.close_connection = True
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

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


def main():
    try:
        import urllib3
        if int(urllib3.__version__.split(".")[0]) < 2:
            print(
                f"[proxy] FATAL: urllib3 {urllib3.__version__} is too old; "
                "raw.read1() needs urllib3 >= 2. pip install -r requirements.txt",
                file=sys.stderr,
            )
            return 1
    except (ImportError, ValueError):
        pass

    server = ThreadingHTTPServer((PROXY_HOST, PROXY_PORT), ProxyHandler)
    ids, ok = lmstudio_model_ids()
    loaded = sorted(ids)
    print(f"[proxy] listening on http://{PROXY_HOST}:{PROXY_PORT}", file=sys.stderr)
    print(f"[proxy] \"{LOCAL_MODEL_PREFIX}...\" -> {LMSTUDIO_BASE_URL} (LM Studio >= 0.4.1)", file=sys.stderr)
    if not ok:
        state = "(unreachable — local requests will 502 until it is up)"
    else:
        state = ", ".join(loaded) if loaded else "(nothing)"
    print(f"[proxy] LM Studio has loaded: {state}", file=sys.stderr)
    print(f"[proxy] everything else -> {ANTHROPIC_UPSTREAM_BASE_URL}", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
