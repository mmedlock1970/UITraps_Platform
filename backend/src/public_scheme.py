"""Keep redirects on https, and answer /mcp without a redirect.

Railway ends https at its edge and talks plain http to us. If the edge's
X-Forwarded-Proto header doesn't reach the app (or isn't trusted), every
automatic trailing-slash redirect points at http://... . Strict MCP clients
(e.g. Go-based agents) refuse a redirect from https to http, so connecting to
https://<host>/mcp failed with "redirect not followed: target is outside the
origin" (Ahmed, 2026-12-21).

Two fixes, both harmless when things are already right:
  1. A request for exactly /mcp is served as /mcp/ directly, with no redirect.
  2. A request that arrives on our public https host name is treated as https,
     so any other redirect we send keeps the https address.
"""

from urllib.parse import urlsplit


class PublicSchemeMiddleware:
    def __init__(self, app, public_base_url: str, mcp_path: str = "/mcp"):
        self.app = app
        parts = urlsplit(public_base_url or "")
        self.public_host = (parts.hostname or "").lower() if parts.scheme == "https" else ""
        self.mcp_path = mcp_path.rstrip("/")

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            if scope.get("path") == self.mcp_path:
                scope = dict(scope)
                scope["path"] = self.mcp_path + "/"
                if scope.get("raw_path") == self.mcp_path.encode():
                    scope["raw_path"] = (self.mcp_path + "/").encode()
            if self.public_host and scope.get("scheme") in ("http", "ws"):
                host = ""
                for k, v in scope.get("headers") or []:
                    if k == b"host":
                        host = v.decode("latin-1").split(":")[0].lower()
                        break
                if host == self.public_host:
                    scope = dict(scope)
                    scope["scheme"] = "https" if scope["type"] == "http" else "wss"
        await self.app(scope, receive, send)
