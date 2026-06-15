# @beacon[
#   id=broker@protocol-constants,
#   role=shared broker protocol constants (host/port/version/token) - single source of truth,
#   slice_labels=ra-websocket,nexus--broker,nexus--config,
#   kind=span,
#   show_span=true,
#   comment=One place for the broker's network defaults, protocol identity, and shared-secret env var so broker.py and server.py never duplicate them.,
# ]
"""Shared protocol constants for the WorkFlowy GLIMPSE broker.

Single source of truth imported by BOTH ``broker.py`` (the broker process)
and ``server.py`` (the MCP-server broker client), so the host/port, protocol
identity, and shared-secret configuration are never duplicated or allowed to
drift between the two sides of the connection.

All values are overridable via environment variables so non-programmer
installers can configure them through the MCP host's JSON ``env`` block (and
the broker inherits the same env when auto-launched by the MCP server).
"""

from __future__ import annotations

import os

# ---------------------------------------------------------------------------
# Network location of the singleton broker.
# ---------------------------------------------------------------------------
BROKER_HOST: str = os.getenv("WORKFLOWY_BROKER_HOST", "127.0.0.1")
BROKER_PORT: int = int(os.getenv("WORKFLOWY_BROKER_PORT", "8765"))


def broker_url() -> str:
    """Return the ws:// URL clients should dial."""
    return f"ws://{BROKER_HOST}:{BROKER_PORT}"


# ---------------------------------------------------------------------------
# Protocol identity. Both sides advertise these in the hello handshake so a
# version/identity mismatch (or an unrelated process squatting on the port)
# is detected instead of silently misbehaving.
# ---------------------------------------------------------------------------
PROTOCOL_NAME: str = "workflowy-glimpse-broker"
PROTOCOL_VERSION: int = 1


# ---------------------------------------------------------------------------
# Max WebSocket frame size. Mirrors the historical server default; large
# as_markdown GLIMPSEs against whole-repo Cartographer maps can exceed 1 MiB.
# ---------------------------------------------------------------------------
MAX_SIZE_BYTES: int = int(
    os.getenv("WORKFLOWY_WS_MAX_SIZE_BYTES", str(16 * 1024 * 1024))
)


# ---------------------------------------------------------------------------
# Shared secret (localhost auth). Localhost is NOT a strong security boundary:
# any local process can otherwise connect to the broker and ask the browser
# extension to extract the current Workflowy DOM. A shared token closes that.
#
# Configuration (installer-friendly, in priority order):
#   1. WORKFLOWY_BROKER_TOKEN env var (set in the MCP host JSON `env` block;
#      the auto-launched broker inherits it from the spawning MCP server).
#   2. A token file at WORKFLOWY_BROKER_TOKEN_FILE, or the default path below.
#
# If NO token is configured anywhere, the broker runs in OPEN mode (token not
# required) and logs a one-time warning. This keeps first-run UX frictionless
# for non-programmers while making it trivial to lock down: set one env var.
# ---------------------------------------------------------------------------
TOKEN_ENV_VAR: str = "WORKFLOWY_BROKER_TOKEN"
TOKEN_FILE_ENV_VAR: str = "WORKFLOWY_BROKER_TOKEN_FILE"


def _default_token_file() -> str:
    """Per-user default token file path (created/used if no env token set)."""
    base = (
        os.getenv("LOCALAPPDATA")
        or os.getenv("XDG_CONFIG_HOME")
        or os.path.expanduser("~/.config")
    )
    return os.path.join(base, "workflowy-mcp", "broker_token")


def get_configured_token() -> str | None:
    """Resolve the shared secret, or None if running in open mode.

    Resolution order: env var -> explicit token file -> default token file.
    Returns the trimmed token string, or None if nothing is configured.
    """
    tok = os.getenv(TOKEN_ENV_VAR)
    if tok and tok.strip():
        return tok.strip()

    path = os.getenv(TOKEN_FILE_ENV_VAR) or _default_token_file()
    try:
        with open(path, encoding="utf-8") as f:
            content = f.read().strip()
            return content or None
    except OSError:
        return None
