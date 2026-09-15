"""Drive LM Studio's load/unload API so a request for an unloaded local
model can swap it in.

Unload strictly precedes load, never overlaps it: only one large model fits
in VRAM at a time, so the outgoing model must be gone before the incoming
one starts loading.
"""

import threading
import time

import requests

_session = requests.Session()
_session.trust_env = False  # loopback: an exported HTTPS_PROXY must not be consulted

# A single Claude Code run can issue two requests, so a second one must wait
# for the in-flight swap instead of starting a competing one.
_SWAP_LOCK = threading.Lock()

# LM Studio has been observed reporting a model unloaded while its memory was
# still held; a load started immediately afterwards failed with an
# out-of-memory error. Waiting for the unload to settle is the fix.
_SETTLE_SECONDS = 3.0


class SwapError(Exception):
    """A load or unload failed. The message is safe to show a user."""


def _url(base_url, path):
    return base_url.rstrip("/") + path


def _raise_on_error(body, what):
    # Errors come back as {"error": {...}} sometimes with HTTP 200, so the
    # body is checked, not the status code.
    error = body.get("error")
    if error:
        message = error.get("message") or error.get("type") or "unknown error"
        raise SwapError("{} failed: {}".format(what, message))


def _get(base_url, path, timeout):
    try:
        resp = _session.get(
            _url(base_url, path), timeout=timeout, allow_redirects=False
        )
        body = resp.json()
    except Exception as exc:  # unreachable server or unparseable body
        raise SwapError("could not reach LM Studio: {}".format(exc))
    _raise_on_error(body, "list models")
    return body


def _post(base_url, path, payload, what, timeout):
    try:
        resp = _session.post(
            _url(base_url, path),
            json=payload,
            timeout=timeout,
            allow_redirects=False,
        )
        body = resp.json()
    except Exception as exc:  # unreachable server or unparseable body
        raise SwapError("{} failed: {}".format(what, exc))
    _raise_on_error(body, what)
    return body


def list_models(base_url, timeout=5.0):
    """One dict per downloaded model: id, type, state, max_context_length,
    loaded_context_length.

    /api/v0/models is used, not /api/v1/models, because only v0 reports a real
    load state; v1's loaded_instances is already non-empty while a model is
    still loading."""
    body = _get(base_url, "/api/v0/models", timeout)
    models = body.get("data")
    if not isinstance(models, list):
        raise SwapError("list models: no model list in response")
    out = []
    for entry in models:
        if not isinstance(entry, dict):
            continue
        out.append({
            "id": entry.get("id"),
            "type": entry.get("type"),
            "state": entry.get("state"),
            "max_context_length": entry.get("max_context_length"),
            "loaded_context_length": entry.get("loaded_context_length"),
        })
    return out


def loaded_ids(base_url, timeout=5.0):
    """The ids of the models currently loaded."""
    return [
        m["id"]
        for m in list_models(base_url, timeout=timeout)
        # A model in state "loading" is not ready and must not be treated as
        # loaded.
        if m["state"] == "loaded" and m["id"] is not None
    ]


def wait_until_unloaded(base_url, model_id, timeout=180.0, poll=2.0):
    """Poll until model_id is no longer loading or loaded (or gone)."""
    deadline = time.monotonic() + timeout
    while True:
        states = {
            m["id"]: m["state"]
            for m in list_models(base_url)
            if m["id"] is not None
        }
        if states.get(model_id) not in ("loaded", "loading"):
            return
        if time.monotonic() >= deadline:
            raise SwapError(
                "timed out waiting for {} to unload".format(model_id)
            )
        time.sleep(poll)


def instance_ids(base_url, model_id=None, timeout=5.0):
    """The (model_id, instance_id) pairs for every loaded instance.

    Read from /api/v1/models, not v0 — v0 carries no instance ids at all.
    /api/v1/models/unload keys on instance id, not model id (v1 report on
    2026-09-15: {"model": ...} is rejected with missing_required_parameter),
    so a caller must resolve an instance id here before calling unload().
    When model_id is given, only that model's instances are returned.
    """
    body = _get(base_url, "/api/v1/models", timeout)
    # v1's list key is "models", unlike v0's "data" — confirmed by probe
    # against a live instance on 2026-09-15.
    models = body.get("models")
    if not isinstance(models, list):
        raise SwapError("list instances: no model list in response")
    out = []
    for entry in models:
        if not isinstance(entry, dict):
            continue
        key = entry.get("key")
        if model_id is not None and key != model_id:
            continue
        for inst in entry.get("loaded_instances") or []:
            if not isinstance(inst, dict):
                continue
            inst_id = inst.get("id")
            if inst_id is not None:
                out.append((key, inst_id))
    return out


def unload(base_url, instance_id, timeout=120.0):
    # /api/v1/models/unload requires "instance_id"; {"model": instance_id}
    # is rejected with missing_required_parameter. Do not "simplify" this
    # back to "model" — that was the bug that made every unload a no-op.
    _post(
        base_url,
        "/api/v1/models/unload",
        {"instance_id": instance_id},
        "unload",
        timeout,
    )


def load(base_url, model_id, parallel=None, timeout=1800.0):
    # A duplicate instance of a multi-gigabyte model exhausted VRAM and
    # crashed LM Studio on 2026-09-15. Refuse a second load outright rather
    # than trust the caller to have unloaded the first.
    if model_id in loaded_ids(base_url):
        raise SwapError(
            "{} is already loaded; refusing to load a second instance".format(
                model_id
            )
        )
    # A multi-gigabyte load into VRAM legitimately takes minutes and must not
    # be cut short.
    payload = {"model": model_id}
    if parallel is not None:
        payload["parallel"] = parallel
    _post(base_url, "/api/v1/models/load", payload, "load", timeout)


def _report(on_progress, text):
    if on_progress is not None:
        try:
            # A broken progress callback must never break a swap.
            on_progress(text)
        except Exception:
            pass


def ensure_loaded(base_url, model_id, on_progress=None, parallel=None):
    """Return "already" if the model is loaded, else unload the others and
    load it, returning "swapped"."""
    with _SWAP_LOCK:
        current = loaded_ids(base_url)
        if model_id in current:
            # The common case; it must cost nothing, so no unloads happen.
            return "already"
        if not current:
            # With nothing loaded there is nothing to unload; this is the
            # first-request case.
            pass
        else:
            for other in current:
                _report(on_progress, "unloading {}".format(other))
                for _, instance_id in instance_ids(base_url, other):
                    unload(base_url, instance_id)
                wait_until_unloaded(base_url, other)
                time.sleep(_SETTLE_SECONDS)
        _report(on_progress, "loading {}".format(model_id))
        load(base_url, model_id, parallel=parallel)
        return "swapped"
