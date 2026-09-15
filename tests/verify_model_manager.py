#!/usr/bin/env python3
"""Verify model_manager.py against the live LM Studio server, read-only.

Checks (none loads or unloads anything):
- list_models returns at least 5 models, each with all five documented keys,
  and exactly one in state "loaded": qwen/qwen3.8-27b
- list_models reports loaded_context_length 62208 for qwen/qwen3.8-27b
- loaded_ids is exactly ["qwen/qwen3.8-27b"]
- ensure_loaded for the already-loaded model returns "already"

Re-runnable: PYTHONPATH=. python3 tests/verify_model_manager.py
Exit 0 on pass, 1 on any failure. Follows tests/verify_experimental.py style:
plain Python, no pytest, one PASS/FAIL line per check.

Constraints honoured:
- no load or unload is ever issued -- only listing, which is read-only;
- never touches port 8787 (the live proxy);
- never writes to ~/.claude/settings.json.
"""
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import model_manager  # noqa: E402

BASE = "http://127.0.0.1:1234"
LOADED_ID = "qwen/qwen3.8-27b"

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print("PASS  {}".format(name) if ok else "FAIL  {}".format(name), end="")
    if detail:
        print("\n      " + detail)
    else:
        print()
    sys.stdout.flush()


def main():
    # ---------------------------------------------------- 1. list_models shape
    try:
        models = model_manager.list_models(BASE)
        detail = "raised nothing, got {!r}".format(models if not isinstance(models, list) else len(models))
    except Exception as exc:
        models = None
        detail = "raised {!r}".format(exc)
    keys = {"id", "type", "state", "max_context_length", "loaded_context_length"}
    loaded_entries = []
    if isinstance(models, list):
        loaded_entries = [
            m for m in models if isinstance(m, dict) and m.get("state") == "loaded"
        ]
    ok1 = (
        isinstance(models, list)
        and len(models) >= 5
        and all(isinstance(m, dict) and keys.issubset(m) for m in models)
        and len(loaded_entries) == 1
        and loaded_entries[0]["id"] == LOADED_ID
    )
    check(
        "1. list_models returns >=5 models with all five keys, exactly one loaded (qwen)",
        ok1,
        "{} models, loaded={}".format(len(models) if isinstance(models, list) else "n/a", [m.get("id") for m in loaded_entries]) if models is not None else detail,
    )

    # ------------------------------------------------------ 2. loaded_ids list
    try:
        ids = model_manager.loaded_ids(BASE)
    except Exception as exc:
        ids = None
        detail = "raised {!r}".format(exc)
    check(
        "2. loaded_ids is exactly ['qwen/qwen3.8-27b']",
        ids == [LOADED_ID],
        "got={!r}".format(ids),
    )

    # -------------------------------------------------- 3. v0 field is read back
    lcl = None
    if isinstance(models, list):
        for m in models:
            if isinstance(m, dict) and m.get("id") == LOADED_ID:
                lcl = m.get("loaded_context_length")
    check(
        "3. list_models reports loaded_context_length 62208 for qwen/qwen3.8-27b",
        lcl == 62208,
        "loaded_context_length={!r}".format(lcl),
    )

    # --------------------------------------------- 4. ensure_loaded is a no-op
    try:
        result = model_manager.ensure_loaded(BASE, LOADED_ID)
    except Exception as exc:
        result = None
        detail = "raised {!r}".format(exc)
    check(
        "4. ensure_loaded for the loaded model returns 'already' and does nothing",
        result == "already",
        "got={!r}".format(result),
    )

    # ------------------------------------------------------------- final proof
    ids_after = model_manager.loaded_ids(BASE)
    print("after: loaded_ids={!r}".format(ids_after))

    # ------------------------------------------------------------------- summary
    print()
    fails = [r for r in results if not r[1]]
    print("passed {}/{}".format(len(results) - len(fails), len(results)))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
