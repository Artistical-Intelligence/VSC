"""Explicit provider callbacks and connection help, shared by UI and gateway."""
from urllib.parse import urlsplit
import re

PROVIDERS = {
    'ChatGPT': {'url': 'https://chatgpt.com/plugins',
                'steps': 'Open Add custom MCP server. Name: Video Screenshot Compiler. Connection: Server URL (not Tunnel). Server URL: paste the VSC address. Authentication: OAuth. Check I understand and want to continue, then Create as a plugin. The pairing code goes on the later VSC approval page.'},
    'Claude': {'url': 'https://claude.ai/new?modal=add-custom-connector#customize/connectors',
               'steps': 'This link opens Add custom connector directly. Name: Video Screenshot Compiler. MCP server URL: paste the VSC address, then Continue. If authentication options appear, choose Sign in now and Register automatically for OAuth client. Continue/Add as shown. The pairing code goes on the later VSC approval page.'},
}


def safe_redirect(value):
    if not isinstance(value, str):
        return False
    try:
        u = urlsplit(value)
        if u.scheme != 'https' or u.query or u.fragment or u.username or u.password:
            return False
        # Exact host, path, no explicit port; no wildcard or open redirect.
        if u.netloc in ('claude.ai', 'claude.com'):
            return u.path == '/api/mcp/auth_callback'
        if u.netloc in ('chatgpt.com', 'chat.openai.com'):
            return u.path in ('/connector_platform_oauth_redirect', '/connector_platform/oauth_redirect') or bool(re.fullmatch(r'/connector/oauth/[A-Za-z0-9_-]{1,160}', u.path))
        return False
    except (ValueError, TypeError):
        return False

def provider_for_redirect(value):
    if not safe_redirect(value):
        return 'Unknown client'
    return 'Claude' if urlsplit(value).netloc in ('claude.ai', 'claude.com') else 'ChatGPT'

CONNECTION_OPTIONS = (
    ('Local MCP', 'Desktop App only', 'Supported local MCP clients (Claude Desktop / OpenAI local Codex sessions). No public server or tunnel. Does not connect ordinary browser chats. CLI clients also supported.'),
    ('Quick Tunnel', 'unstable', 'ChatGPT and Claude in a browser. Free, no account. Temporary address can change after restart; update/reconnect each provider. No uptime guarantee. Local jobs and results survive tunnel loss.'),
    ('Cloudflare Stable', 'account required', 'ChatGPT and Claude in a browser. Stable workers.dev address. One-time account authorization/deployment; Workers Free quotas apply. PC and VSC must remain running.'),
)
