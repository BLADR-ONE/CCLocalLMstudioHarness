"""Read the Claude Code proxy override without ever mutating it.

Writing `ANTHROPIC_BASE_URL` into `~/.claude/settings.json` is a later phase;
this module only reports what is there and which credential variables would
defeat the point of the proxy.
"""

import json
import os
import shutil
import tempfile
import time
from pathlib import Path

CLAUDE_SETTINGS_PATH = Path.home() / ".claude" / "settings.json"

_BLOCKING_CREDENTIAL_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def _load_settings(path):
    """Load the settings file as a dict, or None on any failure."""
    if path is None:
        path = CLAUDE_SETTINGS_PATH
    try:
        settings = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(settings, dict):
        return None
    return settings


def read_override(path=None):
    """Return the ANTHROPIC_BASE_URL Claude Code is currently pointed at, or
    None if it is not overridden."""
    settings = _load_settings(path)
    if settings is None:
        return None
    env = settings.get("env")
    if not isinstance(env, dict):
        return None
    url = env.get("ANTHROPIC_BASE_URL")
    if not isinstance(url, str):
        return None
    return url


def api_key_helper(path=None):
    """The `apiKeyHelper` command from the settings file, or None.

    Claude Code runs this command to obtain an API key, which takes it off the
    claude.ai subscription and onto per-token billing just as
    ANTHROPIC_API_KEY does. Detected separately because it lives in the
    settings file rather than the environment.
    """
    settings = _load_settings(path)
    if settings is None:
        return None
    helper = settings.get("apiKeyHelper")
    if not isinstance(helper, str) or not helper:
        return None
    return helper


def blocking_credentials(env=None):
    """Names of the credential variables that would take Claude Code off the
    subscription and onto per-token billing.

    Either variable switches Claude Code off the claude.ai subscription onto
    per-token API billing, the outcome this whole project exists to avoid.
    A later phase refuses to proceed when this returns anything.

    This inspects THIS process's environment only. Claude Code may run from a
    different shell with different exports, so an empty result is not proof
    that no credential is in play -- it only means this process cannot see one.
    """
    if env is None:
        env = os.environ
    return sorted(name for name in _BLOCKING_CREDENTIAL_VARS if env.get(name))

class OverrideError(Exception):
    """Raised when the settings file cannot be updated safely."""


def write_override(url, path=None):
    """Point Claude Code at `url`, or remove the pointer when `url` is None.

    Returns the path of the backup written, or None when there was no
    existing file to back up.
    """
    if path is None:
        path = CLAUDE_SETTINGS_PATH
    target = Path(path)
    existed = target.exists()

    if existed:
        try:
            settings = json.loads(target.read_text())
        except (OSError, ValueError) as exc:
            raise OverrideError(
                f"Refusing to overwrite {target}: its contents could not be "
                f"parsed ({exc}); overwriting would destroy the settings file."
            )
        if not isinstance(settings, dict):
            raise OverrideError(
                f"Refusing to overwrite {target}: its top level is not a JSON "
                f"object; overwriting would destroy the settings file."
            )
        try:
            backup = target.with_name(
                f"settings.json.bak-{time.strftime('%Y%m%d-%H%M%S')}"
            )
            shutil.copy2(target, backup)
        except OSError as exc:
            raise OverrideError(f"Could not back up {target}: {exc}")
    else:
        settings = {}
        backup = None

    if url is not None:
        env = settings.get("env")
        if "env" in settings and not isinstance(env, dict):
            raise OverrideError(
                f"The existing 'env' value in {target} is not a JSON object; "
                f"refusing to clobber it."
            )
        settings.setdefault("env", {})["ANTHROPIC_BASE_URL"] = url
    else:
        env = settings.get("env")
        if isinstance(env, dict):
            env.pop("ANTHROPIC_BASE_URL", None)
            if not env:
                del settings["env"]

    try:
        os.makedirs(target.parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent)
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(json.dumps(settings, indent=2) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            # os.replace is atomic within a filesystem: a reader sees either the
            # old file or the new one, never a partial write. The temp file must
            # therefore live in the same directory as the target, or it would be a
            # cross-filesystem move and lose that guarantee.
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as exc:
        raise OverrideError(f"Could not write {target}: {exc}")
    return backup
