"""Persist the app's own settings. This is NOT Claude Code's settings.json --
that file belongs to Claude Code and is managed by gui/override.py."""

import dataclasses
import json
import os
import tempfile
from pathlib import Path

from PySide6.QtCore import QStandardPaths


def settings_path():
    """Per-user config path for this app, created on demand."""
    base = QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.AppConfigLocation
    )
    return Path(base) / "lmstudio-proxy-gui.json"


FIELDS = (
    "lmstudio_base_url", "local_model_prefix", "anthropic_upstream_base_url",
    "proxy_host", "proxy_port", "local_model_strict", "local_context_guard",
    "local_context_tokens", "local_context_margin",
)


def load_settings(base, path=None):
    """Return `base` with any saved values applied on top.

    `base` is the Config the environment produced. Saved values win, because
    the user set them in the UI deliberately; an unreadable or missing file
    just returns `base` unchanged. Never raises.
    """
    if path is None:
        path = settings_path()
    try:
        saved = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return base
    if not isinstance(saved, dict):
        return base
    result = base
    for name in FIELDS:
        if name not in saved:
            continue
        value = saved[name]
        want = type(getattr(base, name))
        if want is bool:
            # bool("false") is True, so coercing would silently invert a
            # hand-edited `"false"`. Only a real JSON boolean counts here.
            if not isinstance(value, bool):
                continue
        else:
            try:
                value = want(value)
            except (TypeError, ValueError):
                # A hand-edited file must not crash the app: skip what will
                # not coerce and keep the environment's value.
                continue
        result = dataclasses.replace(result, **{name: value})
    return result


def save_settings(cfg, path=None):
    """Write the nine settable fields. Returns True on success, False on
    failure -- a settings file that cannot be written must not stop the app."""
    if path is None:
        path = settings_path()
    target = Path(path)
    payload = {name: getattr(cfg, name) for name in FIELDS}
    try:
        os.makedirs(target.parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent)
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(payload, fh, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            # os.replace is atomic within a filesystem, so the temp file must
            # live in the same directory as the target.
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True
    except OSError:
        return False
