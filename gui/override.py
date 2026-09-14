"""Read the Claude Code proxy override without ever mutating it.

Writing `ANTHROPIC_BASE_URL` into `~/.claude/settings.json` is a later phase;
this module only reports what is there and which credential variables would
defeat the point of the proxy.
"""

import json
import os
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
