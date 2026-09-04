#!/usr/bin/env python3
"""Smoke-test the proxy's LOCAL leg against a real, running LM Studio.

Needs LM Studio up with a model loaded, and lmstudio_proxy.py running.
Pass the model id WITHOUT the "local/" prefix; this script adds it.
See tests/README.md for the full prerequisites.

    python3 tests/smoke_lmstudio.py <loaded-model-id> [proxy-url]
"""
import sys

import requests

MODEL_ID = sys.argv[1] if len(sys.argv) > 1 else None
PROXY = (sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8787").rstrip("/")
LOCAL = f"local/{MODEL_ID}"
URL = f"{PROXY}/v1/messages"
# The proxy strips these on the local leg; sending them proves it.
HEADERS = {
    "content-type": "application/json",
    "authorization": "Bearer sk-fake-oauth-token-should-never-reach-lmstudio",
    "x-api-key": "sk-fake-should-never-reach-lmstudio",
    "anthropic-version": "2023-06-01",
    "anthropic-beta": "oauth-2025-04-20",
}

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"\n      {detail}" if detail else ""))


def post(body, stream=False, timeout=300):
    return requests.post(URL, headers=HEADERS, json=body, stream=stream, timeout=timeout)


def text_of(payload):
    return "".join(
        b.get("text", "") for b in payload.get("content", []) if b.get("type") == "text"
    )


def _loaded_context_length():
    """LM Studio's native API -- the same source the proxy's guard reads.

    The OpenAI-shaped /v1/models does not report a context length.
    """
    r = requests.get("http://127.0.0.1:1234/api/v0/models", timeout=5)
    r.raise_for_status()
    for m in (r.json() or {}).get("data") or []:
        if m.get("id") == MODEL_ID:
            return m.get("loaded_context_length")
    return None


def t1_minimal():
    r = post({
        "model": LOCAL, "max_tokens": 64,
        "messages": [{"role": "user", "content": "Reply with exactly: OK"}],
    })
    if r.status_code != 200:
        return check("1. minimal non-streaming", False, f"HTTP {r.status_code}: {r.text[:400]}")
    p = r.json()
    check("1. minimal non-streaming", bool(text_of(p)),
          f"stop_reason={p.get('stop_reason')} text={text_of(p)[:80]!r}")


def t2_streaming():
    r = post({
        "model": LOCAL, "max_tokens": 128, "stream": True,
        "messages": [{"role": "user", "content": "Count from 1 to 10, one number per line."}],
    }, stream=True)
    if r.status_code != 200:
        return check("2. streaming", False, f"HTTP {r.status_code}: {r.text[:400]}")
    events, deltas = [], 0
    for line in r.iter_lines():
        if line and line.startswith(b"event:"):
            events.append(line.split(b":", 1)[1].strip().decode())
        if line and line.startswith(b"data:") and b"content_block_delta" in line:
            deltas += 1
    ok = "message_start" in events and "message_stop" in events and deltas > 1
    check("2. streaming", ok,
          f"{len(events)} events, {deltas} deltas, first={events[:2]} last={events[-2:]}")


def t3_kitchen_sink():
    """Every shape the sanitizer must handle, at once."""
    body = {
        "model": LOCAL, "max_tokens": 128,
        "thinking": {"type": "enabled", "budget_tokens": 1024},
        "context_management": {"edits": []},
        "metadata": {"user_id": "u"},
        "service_tier": "auto",
        "mcp_servers": [],
        "tool_reference": {},
        "container": None,
        "output_config": {},
        "system": [
            {"type": "text", "text": "You are a terse assistant."},
            {"type": "text", "text": "Answer in one word.",
             "cache_control": {"type": "ephemeral"}},
        ],
        "messages": [
            {"role": "user", "content": [
                {"type": "text", "text": "What is 2+2?",
                 "cache_control": {"type": "ephemeral"}}]},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "internal reasoning", "signature": "sig"},
                {"type": "text", "text": "4"}]},
            {"role": "system", "content": "Stay terse."},
            {"role": "user", "content": "And 3+3?"},
        ],
        "tools": [{
            "name": "get_time", "description": "Get the current time.",
            "strict": True, "cache_control": {"type": "ephemeral"},
            "input_schema": {
                "type": "object",
                "properties": {"cache_control": {"type": "string"}},
                "required": ["cache_control"],
            },
        }],
    }
    r = post(body)
    if r.status_code != 200:
        return check("3. kitchen-sink sanitized body", False,
                     f"HTTP {r.status_code}: {r.text[:600]}")
    p = r.json()
    check("3. kitchen-sink sanitized body", True,
          f"stop_reason={p.get('stop_reason')} text={text_of(p)[:80]!r}")


def t4_tool_use():
    r = post({
        "model": LOCAL, "max_tokens": 256,
        "messages": [{"role": "user", "content": "What time is it in UTC? Use the tool."}],
        "tools": [{
            "name": "get_time", "description": "Get the current time in a timezone.",
            "input_schema": {"type": "object",
                             "properties": {"timezone": {"type": "string"}},
                             "required": ["timezone"]},
        }],
    })
    if r.status_code != 200:
        return check("4. tool_use round trip", False, f"HTTP {r.status_code}: {r.text[:400]}")
    p = r.json()
    blocks = [b.get("type") for b in p.get("content", [])]
    ok = "tool_use" in blocks
    check("4. tool_use round trip", ok,
          f"stop_reason={p.get('stop_reason')} blocks={blocks}"
          + ("" if ok else "  (model-dependent, not a proxy defect)"))


def t5_tool_result():
    r = post({
        "model": LOCAL, "max_tokens": 128,
        "messages": [
            {"role": "user", "content": "What time is it?"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_1", "name": "get_time",
                 "input": {"timezone": "UTC", "cache_control": "not-a-marker"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1",
                 "content": [{"type": "text", "text": "14:05 UTC",
                              "cache_control": {"type": "ephemeral"}}]}]},
        ],
        "tools": [{"name": "get_time", "description": "Get the current time.",
                   "input_schema": {"type": "object",
                                    "properties": {"timezone": {"type": "string"}}}}],
    })
    check("5. tool_result continuation", r.status_code == 200,
          f"HTTP {r.status_code}" + ("" if r.status_code == 200 else f": {r.text[:400]}"))


def t6_unknown_local_id():
    r = post({"model": "local/definitely-not-loaded-xyz", "max_tokens": 16,
              "messages": [{"role": "user", "content": "hi"}]})
    ok = r.status_code == 404
    check("6. unknown local/ id -> 404, not Anthropic", ok, f"HTTP {r.status_code}: {r.text[:250]}")


def t7_bare_prefix():
    r = post({"model": "local/", "max_tokens": 16,
              "messages": [{"role": "user", "content": "hi"}]})
    check("7. bare 'local/' -> 400", r.status_code == 400, f"HTTP {r.status_code}: {r.text[:200]}")


def t8_auth_state():
    r = requests.get("http://127.0.0.1:1234/v1/models", timeout=5)
    check("8. LM Studio auth state", r.status_code == 200,
          f"HTTP {r.status_code} — 401 would mean Require Authentication is ON")


def t9_max_tokens_clamped():
    ctx = _loaded_context_length()
    if not ctx:
        return check("9. oversized max_tokens clamped, not refused", False,
                     "no loaded_context_length for this model at /api/v0/models")
    r = post({"model": LOCAL, "max_tokens": ctx,
              "messages": [{"role": "user", "content": "Reply with exactly: OK"}]})
    ok = r.status_code == 200 and bool(text_of(r.json()))
    check("9. oversized max_tokens clamped, not refused", ok,
          f"HTTP {r.status_code} (context {ctx}); the proxy log should show a clamp line")


def t10_prompt_overflow_still_refused():
    ctx = _loaded_context_length()
    if not ctx:
        return check("10. prompt overflow still refused with 400", False,
                     "no loaded_context_length for this model at /api/v0/models")
    filler = "word " * (ctx * 12 // 5)
    r = post({"model": LOCAL, "max_tokens": 256,
              "messages": [{"role": "user", "content": filler}]})
    ok = r.status_code == 400 and "does not fit" in r.text
    check("10. prompt overflow still refused with 400", ok,
          f"HTTP {r.status_code}: {r.text[:250]}")


def main():
    if not MODEL_ID:
        print(__doc__)
        return 2
    print(f"proxy={PROXY}  model={LOCAL}\n")
    for fn in (t1_minimal, t2_streaming, t3_kitchen_sink, t4_tool_use,
               t5_tool_result, t6_unknown_local_id, t7_bare_prefix, t8_auth_state,
               t9_max_tokens_clamped, t10_prompt_overflow_still_refused):
        try:
            fn()
        except Exception as exc:
            check(fn.__name__, False, f"raised {exc!r}")
        print()
    failed = [n for n, ok, _ in results if not ok]
    print("=" * 60)
    print(f"{len(results) - len(failed)}/{len(results)} passed")
    if failed:
        print("failed: " + "; ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
