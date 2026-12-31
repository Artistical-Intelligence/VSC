"""Retired transport marker for drop-in updates.

This replaces the previous SSH implementation when an update is merged into an
existing installation. No forwarding process, gateway, or credential access is
provided. Saved profiles and unrelated SSH/WinSCP data are not modified.
"""

REMOVED = True


def __getattr__(name):
    raise AttributeError(
        "VSC's SSH transport has been removed. Use Local MCP, Quick Tunnel, "
        "or Cloudflare Stable."
    )
