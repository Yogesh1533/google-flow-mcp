"""MCP Marketplace licence gate.

The server checks one licence key at startup (env MCP_LICENSE_KEY, a key that starts with "mcp_live_")
through the official `mcp-marketplace-license` package. Without a valid key the server prints why and exits.

Honest limit: this is a startup check in Python source the buyer holds. It keeps honest buyers honest and
lets you revoke keys, but it is not copy protection.

FLOW_LICENSE_CHECK=off skips the check. It exists for CI and development only.
"""
from __future__ import annotations

import logging
import os
import sys

log = logging.getLogger("flow_mcp.licensing")

# Must equal the slug MCP Marketplace assigns to the listing (mcp-marketplace.io/server/<slug>).
# Deliberately a constant, not an env var, so a key bought for another listing cannot be pointed at this one.
LICENSE_SLUG = "flow-studio-mcp"
KEY_ENV = "MCP_LICENSE_KEY"
KEY_PREFIX = "mcp_live_"
BUY_URL = f"https://mcp-marketplace.io/server/{LICENSE_SLUG}"


def enabled() -> bool:
    return os.environ.get("FLOW_LICENSE_CHECK", "on").strip().lower() != "off"


def key_format_ok() -> bool:
    """Format only (never validates online, never prints the key)."""
    return os.environ.get(KEY_ENV, "").startswith(KEY_PREFIX)


def apply(server):
    """Wrap server.run() so it refuses to start without a valid key. Fails closed."""
    if not enabled():
        log.warning("Licence check is OFF (FLOW_LICENSE_CHECK=off). Development use only.")
        return server
    try:
        from mcp_marketplace_license import with_license
    except ImportError:
        print(f"\n[Flow Studio] The licence package is missing. Reinstall with: python install.py\n"
              f"Licence: {BUY_URL}\n", file=sys.stderr)
        sys.exit(1)
    with_license(server, slug=LICENSE_SLUG)
    return server
