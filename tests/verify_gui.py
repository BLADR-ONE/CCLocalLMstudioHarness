#!/usr/bin/env python3
"""Verify the gui/ package: console, log bridge, health, settings form,
override, and the main window's start/stop/apply/toggle/close behaviour.

Re-runnable:    QT_QPA_PLATFORM=offscreen PYTHONPATH=. python3 tests/verify_gui.py
Exit 0 on pass, 1 on any failure. Follows tests/smoke_lmstudio.py style:
plain Python, no pytest, one PASS/FAIL line per check.

Constraints honoured while writing this:
- never writes the real ~/.claude/settings.json (temp files only);
- never touches port 8787 (the live proxy) -- only port 0;
- never mutates gui/ sources.
"""
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from PySide6.QtCore import QCoreApplication  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

import lmstudio_proxy  # noqa: E402
from lmstudio_proxy import Config  # noqa: E402
import gui.override as ov  # noqa: E402
from gui.console import ConsoleWidget  # noqa: E402
from gui.health import HealthPoller, _short_error  # noqa: E402
from gui.log_bridge import LogBridge  # noqa: E402
from gui import main_window as mw  # noqa: E402
from gui.main_window import MainWindow  # noqa: E402
from gui.settings_form import SettingsForm  # noqa: E402

import requests  # noqa: E402

MODEL_ID = "qwen/qwen3.8-27b"

results = []


def _digest(path):
    """SHA-256 of a file, or None if it does not exist. Used to prove this
    suite left the user's real settings file untouched."""
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print("PASS  {}" .format(name) if ok else "FAIL  {}".format(name), end="")
    if detail:
        print("\n      " + detail)
    else:
        print()
    sys.stdout.flush()


def main():
    # Safety net. This suite once wrote to the real ~/.claude/settings.json and
    # repointed a live Claude Code session. write_override() resolves its
    # default path from this module global at call time, so redirecting it
    # sends any write -- including one a mis-targeted patch fails to intercept
    # -- into a temp directory instead of the user's real settings.
    real_settings = ov.CLAUDE_SETTINGS_PATH
    sandbox_dir = tempfile.mkdtemp(prefix="verify_gui_sandbox_")
    ov.CLAUDE_SETTINGS_PATH = Path(sandbox_dir) / "settings.json"
    assert ov.CLAUDE_SETTINGS_PATH != real_settings
    real_digest_before = _digest(real_settings)

    app = QApplication.instance() or QApplication(sys.argv)

    # Save the live config; the window tests swap it.
    saved_cfg = lmstudio_proxy.get_config()
    saved_sinks = list(lmstudio_proxy._log_sinks)
    # ------------------------------------------------------------------ console
    console = ConsoleWidget()

    # 1. Non-GUI thread -> sink -> queued signal -> widget text after processEvents.
    bridge = LogBridge()
    bridge.line.connect(console.append_line)
    bridge.attach()
    try:
        marker = "verify-marker-{}".format(int(time.time()))

        def log_from_worker():
            lmstudio_proxy._log("%s", marker)

        t = threading.Thread(target=log_from_worker)
        t.start()
        t.join(timeout=5)
        deadline = time.time() + 5
        seen = ""
        while time.time() < deadline:
            app.processEvents()
            seen = console._text.toPlainText()
            if marker in seen:
                break
        check("1. log line from a worker thread reaches the console",
              marker in seen,
              "marker {!r} not in widget text {!r}".format(marker, seen[-200:]) if marker not in seen else "")
    finally:
        bridge.detach()

    # 2. Filter hides non-matching lines, and clears to restore them.
    c2 = ConsoleWidget()
    c2.append_line(time.time(), "alpha one")
    c2.append_line(time.time(), "beta two")
    c2._filter.setText("alpha")
    filtered = c2._text.toPlainText()
    c2._filter.setText("")
    restored = c2._text.toPlainText()
    check("2. filter hides non-matching lines, clear restores them",
          "alpha" in filtered and "beta" not in filtered and "alpha" in restored and "beta" in restored,
          "filtered={!r} restored={!r}".format(filtered, restored))

    # 3. Buffer is bounded.
    c3 = ConsoleWidget()
    for i in range(6000):
        c3.append_line(time.time(), "line-{:06d}".format(i))
    ok3 = len(c3._lines) <= ConsoleWidget.MAX_LINES and c3._text.blockCount() <= ConsoleWidget.MAX_LINES
    check("3. 6000 appends stay within MAX_LINES",
          ok3,
          "deque={} blocks={} MAX={}".format(len(c3._lines), c3._text.blockCount(), ConsoleWidget.MAX_LINES))

    # 4. attach twice -> one sink; detach -> none.
    b4 = LogBridge()
    b4.attach()
    b4.attach()
    # `==`, not `is`: attribute access creates a fresh bound-method object each
    # time, so identity never matches. Equality is also what remove_log_sink uses.
    n_attached = sum(1 for s in lmstudio_proxy._log_sinks if s == b4._sink)
    b4.detach()
    n_after = sum(1 for s in lmstudio_proxy._log_sinks if s == b4._sink)
    check("4. attach() twice registers one sink, detach() removes it",
          n_attached == 1 and n_after == 0,
          "attached={} after_detach={}".format(n_attached, n_after))

    # --------------------------------------------------------------------- health
    # 5. Against the real LM Studio.
    lmstudio_proxy.set_config(Config(lmstudio_base_url="http://127.0.0.1:1234"))
    h5 = HealthPoller(interval_ms=100)
    h5.start()
    got5 = _wait_signal(app, h5, lambda d: d.get("reachable") is True, timeout=10)
    h5.stop(timeout=2.0)
    check("5. HealthPoller sees LM Studio, model loaded, stop() True",
          got5 is not None
          and any(m.get("id") == MODEL_ID for m in got5.get("loaded") or [])
          and h5.stop() is True,
          "payload={}".format(got5))

    # 6. Dead port.
    lmstudio_proxy.set_config(Config(lmstudio_base_url="http://127.0.0.1:1"))
    h6 = HealthPoller(interval_ms=100)
    h6.start()
    got6 = _wait_signal(app, h6, lambda d: d.get("reachable") is False, timeout=10)
    h6.stop(timeout=2.0)
    check("6. dead port -> reachable=False, short_error 'Not running'",
          got6 is not None and bool(got6.get("error")) and got6.get("short_error") == "Not running",
          "payload={}".format(got6))

    # 7. _short_error classification, order-sensitive.
    from requests.exceptions import (
        ConnectTimeout,
        ConnectionError as ReqConnError,
        ReadTimeout,
        RequestException,
    )
    mappings = [
        (ConnectTimeout("ct"), "Timed out"),
        (ReadTimeout("rt"), "Timed out"),
        (ReqConnError("ce"), "Not running"),
        (ValueError("ve"), "Bad response"),
        (RequestException("re"), "Unreachable"),
    ]
    got7 = [(type(exc).__name__, _short_error(exc)) for exc, _ in mappings]
    want7 = [(type(exc).__name__, want) for exc, want in mappings]
    check("7. _short_error maps timeout/conn/value/generic correctly",
          got7 == want7,
          "got={} want={}".format(got7, want7))

    # --------------------------------------------------------------- settings form
    # 8. load(Config()) round-trips, no changed signal.
    f8 = SettingsForm()
    fired8 = 0
    f8.changed.connect(lambda: fired8.__add__(1) if hasattr(fired8, "_x") else None)
    # simpler counter
    counter8 = {"n": 0}
    f8.changed.connect(lambda: counter8.__setitem__("n", counter8["n"] + 1))
    f8.load(Config())
    cfg8 = f8.values()
    check("8. load(Config()) round-trips, no changed signal",
          cfg8 == Config() and counter8["n"] == 0,
          "values={} fired={}".format(cfg8, counter8["n"]))

    # 9. Non-default round trip incl. the two non-env fields.
    nondefault = Config(
        lmstudio_base_url="http://127.0.0.1:9999",
        local_model_prefix="lcl/",
        anthropic_upstream_base_url="https://example.test",
        proxy_host="0.0.0.0",
        proxy_port=1234,
        local_model_strict=False,
        local_context_guard=False,
        local_context_tokens=42,
        local_context_margin=0.5,
        default_chars_per_token=2.25,
        local_context_reply_floor=1024,
    )
    f9 = SettingsForm()
    f9.load(nondefault)
    cfg9 = f9.values()
    check("9. non-default Config round-trips incl. default_chars_per_token/local_context_reply_floor",
          cfg9 == nondefault,
          "got={}\nwant={}".format(cfg9, nondefault))

    # 10. Invalid inputs raise ValueError.
    def expect_value_error(fn):
        try:
            fn()
        except ValueError:
            return True, ""
        except Exception as e:  # noqa: BLE001
            return False, "raised {} instead of ValueError".format(type(e).__name__)
        return False, "no exception raised"

    f10 = SettingsForm()
    f10.load(Config())
    f10._lmstudio_base_url.setText("ftp://nope")
    ok10a, d10a = expect_value_error(f10.values)

    f10b = SettingsForm()
    f10b.load(Config())
    f10b._local_model_prefix.setText("")
    ok10b, d10b = expect_value_error(f10b.values)

    f10c = SettingsForm()
    f10c.load(Config())
    f10c._proxy_host.setText("   ")
    ok10c, d10c = expect_value_error(f10c.values)

    check("10. invalid URL / empty prefix / whitespace host all raise ValueError",
          ok10a and ok10b and ok10c,
          "url:{} prefix:{} host:{}".format(d10a or "ok", d10b or "ok", d10c or "ok"))

    # 11. Clamped notes: one for 1.5, cleared by a later load.
    f11 = SettingsForm()
    f11.load(Config(local_context_margin=1.5))
    notes11 = f11.clamped_notes()
    f11.load(Config())
    notes11b = f11.clamped_notes()
    check("11. load(margin=1.5) -> one clamped note; load(Config()) clears it",
          len(notes11) == 1 and notes11b == [],
          "notes1={}\nnotes2={}".format(notes11, notes11b))

    # -------------------------------------------------------------------- override
    tmp = Path(tempfile.mkdtemp(prefix="verify_gui_", dir=str(REPO / "tests" / "scratch") if False else None))
    os.makedirs(tmp, exist_ok=True)

    # 12. write_override preserves unrelated keys and returns a backup.
    p12 = tmp / "settings12.json"
    p12.write_text(json.dumps({
        "model": "claude-x",
        "hooks": {"PostToolUse": ["x"]},
        "theme": "dark",
        "env": {"FOO": "bar", "ANTHROPIC_BASE_URL": "http://old:1"},
    }))
    backup12 = ov.write_override("http://new:2", path=str(p12))
    s12 = json.loads(p12.read_text())
    ok12 = (
        backup12 is not None and Path(backup12).exists()
        and s12.get("model") == "claude-x"
        and s12.get("hooks") == {"PostToolUse": ["x"]}
        and s12.get("theme") == "dark"
        and s12.get("env", {}).get("FOO") == "bar"
        and s12.get("env", {}).get("ANTHROPIC_BASE_URL") == "http://new:2"
    )
    check("12. write_override preserves other keys, backup exists",
          ok12,
          "settings={} backup={}".format(s12, backup12))

    # 13. write_override(None) drops the key; env removed when empty.
    ov.write_override(None, path=str(p12))
    s13 = json.loads(p12.read_text())
    ok13 = (
        s12.get("model") == s13.get("model")
        and "ANTHROPIC_BASE_URL" not in s13.get("env", {})
        and s13.get("env", {}).get("FOO") == "bar"
    )
    check("13a. write_override(None) removes only the pointer, keeps env.FOO",
          ok13, "settings={}".format(s13))

    p13 = tmp / "settings13.json"
    p13.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://old:1"}}))
    ov.write_override(None, path=str(p13))
    s13b = json.loads(p13.read_text())
    ok13b = "env" not in s13b
    check("13b. write_override(None) removes the env key when it becomes empty",
          ok13b, "settings={}".format(s13b))

    # 14. Unparseable file: OverrideError and byte-identical.
    p14 = tmp / "settings14.json"
    bad = b"this is not json {{{{"
    p14.write_bytes(bad)
    try:
        ov.write_override("http://x:1", path=str(p14))
        ok14, d14 = False, "no OverrideError raised"
    except ov.OverrideError:
        ok14 = p14.read_bytes() == bad
        d14 = "" if ok14 else "file changed: {!r}".format(p14.read_bytes())
    check("14. unparseable settings file raises OverrideError, left byte-identical",
          ok14, d14)

    # 15. read_override: missing file / non-dict / no key -> None.
    ok15 = (
        ov.read_override(str(tmp / "missing.json")) is None
        and _read_non_dict(tmp) is None
        and _read_no_key(tmp) is None
    )
    check("15. read_override returns None for missing/non-dict/keyless files",
          ok15, "see scratch files under {}".format(tmp))

    # ------------------------------------------------------------------ main window
    # Shared window for checks 16-21; use port 0, a throwaway host.
    base_cfg = Config(proxy_host="127.0.0.1", proxy_port=0,
                      anthropic_upstream_base_url="https://api.anthropic.com",
                      lmstudio_base_url="http://127.0.0.1:1234")
    lmstudio_proxy.set_config(base_cfg)

    with mock.patch.object(mw, "read_override", return_value=None), \
         mock.patch.object(mw, "blocking_credentials", return_value=[]), \
         mock.patch.object(mw, "api_key_helper", return_value=None), \
         mock.patch.object(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok), \
         mock.patch.object(QMessageBox, "critical", lambda *a, **k: QMessageBox.StandardButton.Ok), \
         mock.patch.object(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes):
        win = MainWindow()
        win._form.load(base_cfg)

        # 16. Start binds a port; Stop drops the ref; Start again works.
        threads_before = threading.active_count()
        win._start()
        s1 = win._server
        bound1 = s1 is not None and s1.running and s1.address[1] != 0
        win._stop()
        dropped = win._server is None
        win._start()
        s2 = win._server
        bound2 = s2 is not None and s2.running and s2.address[1] != 0
        fresh = s2 is not s1
        check("16. Start binds, Stop drops ref, Start again binds a fresh server",
              bool(bound1 and dropped and bound2 and fresh),
              "first={} second={} fresh={}".format(
                  (s1.address if s1 else None, bool(s1.running) if s1 else None),
                  (s2.address if s2 else None, bool(s2.running) if s2 else None),
                  fresh))

        # 17. Apply & Restart enabled iff running AND dirty.
        enabled_clean_running = win._apply_btn.isEnabled()
        win._on_form_changed()
        enabled_dirty_running = win._apply_btn.isEnabled()
        win._stop()
        win._on_form_changed()
        enabled_dirty_stopped = win._apply_btn.isEnabled()
        win._on_form_changed.__self__._dirty = False
        check("17. Apply & Restart: off when clean, on when dirty+running, off when stopped",
              enabled_clean_running is False
              and enabled_dirty_running is True
              and enabled_dirty_stopped is False,
              "clean_running={} dirty_running={} dirty_stopped={}".format(
                  enabled_clean_running, enabled_dirty_running, enabled_dirty_stopped))

        # 18. _on_apply_restart with an invalid setting leaves a running proxy running.
        win._start()  # fresh run, clean
        srv18 = win._server
        win._form._lmstudio_base_url.setText("ftp://invalid")
        win._on_form_changed()
        win._on_apply_restart()
        still_running = win._server is not None and win._server is srv18 and win._server.running
        check("18. _on_apply_restart with invalid setting leaves proxy running",
              still_running,
              "server={} running={}".format(
                  win._server.address if win._server else None,
                  win._server.running if win._server else None))
        win._form._lmstudio_base_url.setText(base_cfg.lmstudio_base_url)
        win._dirty = False

        # 19. Status row + switch button agree with override==app address, proxy stopped.
        win._stop()
        app_address = "http://{}:{}".format(base_cfg.proxy_host, 127)  # anything stable
        with mock.patch.object(mw, "read_override", return_value="http://127.0.0.1:1234"), \
             mock.patch.object(mw, "blocking_credentials", return_value=[]), \
             mock.patch.object(mw, "api_key_helper", return_value=None):
            # make the form's port/host match the override so _override_matches_proxy is True
            win._form.load(Config(proxy_host="127.0.0.1", proxy_port=1234,
                                  lmstudio_base_url="http://127.0.0.1:1234",
                                  anthropic_upstream_base_url="https://api.anthropic.com"))
            win._refresh_status()
            row19 = win._claude_label.text()
            btn19 = win._switch_btn.text()
        ok19 = "proxy is not running" in row19 and "Disconnect" in btn19
        check("19. stopped proxy + matching override -> 'not running' row, Disconnect button",
              ok19, "row={!r} button={!r}".format(row19, btn19))

        # 20. blocking_credentials -> _on_toggle_override writes NOTHING.
        win._form.load(Config(proxy_host="127.0.0.1", proxy_port=1234,
                              lmstudio_base_url="http://127.0.0.1:1234",
                              anthropic_upstream_base_url="https://api.anthropic.com"))
        win._stop()
        calls20 = []
        with mock.patch.object(mw, "read_override", return_value=None), \
             mock.patch.object(mw, "blocking_credentials", return_value=["ANTHROPIC_API_KEY"]), \
             mock.patch.object(mw, "api_key_helper", return_value=None), \
             mock.patch.object(mw, "write_override", side_effect=lambda *a, **k: calls20.append((a, k))), \
             mock.patch.object(QMessageBox, "critical", lambda *a, **k: QMessageBox.StandardButton.Ok):
            win._refresh_status()
            win._on_toggle_override()
        check("20. blocking_credentials set -> _on_toggle_override writes nothing",
              calls20 == [],
              "write_override calls={!r}".format(calls20))

        # 21. closeEvent stops the server and leaves no extra threads.
        threads_before_close = threading.active_count()
        win._form._proxy_port.setValue(0)  # OS picks a free port; never 8787
        win._start()
        assert win._server is not None
        win.close()
        app.processEvents()
        # Give the serve thread a moment to be joined (stop() joins with a timeout).
        deadline = time.time() + 3
        while time.time() < deadline:
            if threading.active_count() <= threads_before_close + 1:
                break
            time.sleep(0.05)
            app.processEvents()
        threads_after = threading.active_count()
        check("21. closeEvent stops server; thread count returns to baseline (+/-1)",
              win._server is None and threads_after <= threads_before_close + 1,
              "before={} after={}".format(threads_before_close, threads_after))

    check("22. the real ~/.claude/settings.json was not modified by this run",
          _digest(real_settings) == real_digest_before,
          "path={}".format(real_settings))

    # Restore shared module state: this process ran the real proxy module, and
    # the window checks swapped its config and attached log sinks.
    ov.CLAUDE_SETTINGS_PATH = real_settings
    lmstudio_proxy.set_config(saved_cfg)
    while lmstudio_proxy._log_sinks:
        lmstudio_proxy.remove_log_sink(lmstudio_proxy._log_sinks[0])

    # ------------------------------------------------------------------- summary
    print()
    fails = [r for r in results if not r[1]]
    print("passed {}/{}".format(len(results) - len(fails), len(results)))
    return 1 if fails else 0


def _wait_signal(app, poller, predicate, timeout=10):
    """Spin the event loop until `predicate(status_dict)` is true or timeout."""
    payload = {}

    def on_status(d):
        payload.clear()
        payload.update(d)

    poller.status.connect(on_status)
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if payload and predicate(payload):
            return dict(payload)
        time.sleep(0.02)
    return dict(payload) if payload else None


def _read_non_dict(tmp):
    p = tmp / "settings15a.json"
    p.write_text(json.dumps([1, 2, 3]))
    return ov.read_override(str(p))


def _read_no_key(tmp):
    p = tmp / "settings15b.json"
    p.write_text(json.dumps({"env": {"FOO": "bar"}, "model": "x"}))
    return ov.read_override(str(p))


if __name__ == "__main__":
    sys.exit(main())
