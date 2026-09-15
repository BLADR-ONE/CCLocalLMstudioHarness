#!/usr/bin/env python3
"""Verify the three features that exist only on the experimental branch:

- settings persistence round-trip (gui/settings_store.py)
- a corrupt saved field is skipped, not fatal
- the stats row counts timing lines (gui/stats.py)

Re-runnable:    QT_QPA_PLATFORM=offscreen PYTHONPATH=. python3 tests/verify_experimental.py
Exit 0 on pass, 1 on any failure. Follows tests/verify_gui.py style:
plain Python, no pytest, one PASS/FAIL line per check.

Constraints honoured while writing this:
- never writes the real settings file (temp files only);
- never touches port 8787 (the live proxy) -- no server is started at all;
- never mutates gui/ sources.
"""
import dataclasses
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from PySide6.QtWidgets import QApplication  # noqa: E402

from lmstudio_proxy import Config  # noqa: E402
from gui.settings_store import load_settings, save_settings, FIELDS  # noqa: E402
from gui.stats import StatsBar  # noqa: E402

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
    app = QApplication.instance() or QApplication(sys.argv)
    tmp = tempfile.mkdtemp(prefix="verify_experimental_")

    # ------------------------------------------------- 1. settings round-trip
    base = Config.from_env({})
    modified = dataclasses.replace(base, lmstudio_base_url="http://127.0.0.1:9999")
    path = str(Path(tmp) / "settings.json")
    saved = save_settings(modified, path=path)
    loaded = load_settings(base, path=path)
    check(
        "1. settings persistence round-trips lmstudio_base_url",
        saved is True
        and isinstance(loaded, Config)
        and loaded.lmstudio_base_url == "http://127.0.0.1:9999",
        "saved={!r} url={!r}".format(saved, getattr(loaded, "lmstudio_base_url", None)),
    )

    # --------------------------------- 2. a corrupt saved field is skipped
    corrupt = Path(tmp) / "corrupt.json"
    corrupt.write_text(json.dumps({
        "lmstudio_base_url": "http://127.0.0.1:9999",
        "local_context_tokens": "not-a-number",
    }))
    try:
        loaded2 = load_settings(base, path=str(corrupt))
        raised = None
    except Exception as exc:  # a corrupt file must never raise
        loaded2 = None
        raised = exc
    check(
        "2. a corrupt saved field is skipped, not fatal",
        raised is None
        and isinstance(loaded2, Config)
        and loaded2.lmstudio_base_url == "http://127.0.0.1:9999"
        and loaded2.local_context_tokens == base.local_context_tokens,
        "raised={!r} url={!r} tokens={!r} base_tokens={!r}".format(
            raised,
            getattr(loaded2, "lmstudio_base_url", None),
            getattr(loaded2, "local_context_tokens", None),
            base.local_context_tokens,
        ),
    )

    # --------------------------------------- 3. the stats row counts timings
    bar = StatsBar()
    bar.observe(0.0, "timing leg=local POST /v1/messages status=200 outcome=ok conn=reuse conns=12 reqs=418 avail=3/10 attempt=1 read=1.8 route=27.4 upstream=311.6 cfb=312.9 total=8744.1 in=812345 chunks=1043 gapmax=12.0")
    bar.observe(0.0, "timing leg=anthropic POST /v1/messages status=200 outcome=ok conn=new conns=13 reqs=419 avail=3/10 attempt=1 read=1.1 route=2.4 upstream=211.6 cfb=212.9 total=944.1 in=8123 chunks=43 gapmax=2.0")
    bar.observe(0.0, "timing leg=anthropic POST /v1/messages status=500 outcome=upstream_error conn=reuse conns=13 reqs=420 avail=3/10 attempt=1 read=1.1 route=2.4 upstream=- cfb=- total=44.1 in=8123 chunks=0 gapmax=-")
    bar.observe(0.0, "routing POST /v1/messages -> LM Studio")
    label = bar.summary_text()
    ok3 = (
        "requests 3" in label
        and "local 1" in label
        and "anthropic 2" in label
        and "errors 1" in label
    )
    check(
        "3. the stats row counts timing lines (3 requests, 1 local, 2 anthropic, 1 error)",
        ok3,
        "label={}".format(label),
    )

    # --------------------------------- 4. a quoted "false" is not coerced
    # The base must start False, or this check passes either way: the bug
    # (bool("false") is True) and the fix both yield True from a True base.
    strict_off = dataclasses.replace(base, local_model_strict=False)
    quoted = Path(tmp) / "quoted-false.json"
    quoted.write_text(json.dumps({"local_model_strict": "false"}))
    loaded3 = load_settings(strict_off, path=str(quoted))
    check(
        "4. a saved string \"false\" is skipped, not coerced to True",
        isinstance(loaded3, Config) and loaded3.local_model_strict is False,
        "loaded={!r} expected=False".format(
            getattr(loaded3, "local_model_strict", None),
        ),
    )

    # ------------------------------------------------------------------- summary
    print()
    fails = [r for r in results if not r[1]]
    print("passed {}/{}".format(len(results) - len(fails), len(results)))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
