"""
Connector sign-in: accept both standard ways an app proves who it is at /token and /revoke.

After the user enters their email code, the app (Claude, Figma, ...) swaps the one-time code for an
access key at POST /token, sending its client id and secret either inside the form body
("client_secret_post", what Claude does) or in a Basic Authorization header ("client_secret_basic").
The OAuth library we use (mcp) always reads client_id from the form body, so a Basic-header app
was turned away ("Missing client_id") and showed its own "Something went wrong" page (Figma).

This middleware copies the id and secret from a Basic header into the form when the form lacks
them, so either way works. It also logs each failed swap with the reason (never secrets), so a
connector app that still fails can be diagnosed from the Railway logs ("[oauth-compat]").
"""

import base64
import json
import logging
from urllib.parse import parse_qsl, unquote, urlencode

logger = logging.getLogger(__name__)

_PATHS = ("/token", "/revoke", "/register")


class OAuthClientCompat:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") != "POST" or scope.get("path") not in _PATHS:
            return await self.app(scope, receive, send)

        body = b""
        more = True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)

        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        path = scope["path"]
        note = {"path": path}

        if path == "/register":
            try:
                meta = json.loads(body or b"{}")
                note.update(auth_method=meta.get("token_endpoint_auth_method"),
                            client_name=meta.get("client_name"),
                            redirect_uris=meta.get("redirect_uris"))
            except ValueError:
                note["body"] = "not json"
        else:
            ctype = headers.get(b"content-type", b"").decode("latin-1").lower()
            auth = headers.get(b"authorization", b"").decode("latin-1")
            if ctype.startswith("application/x-www-form-urlencoded"):
                form = parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True)
                keys = {k for k, _ in form}
                note.update(grant_type=dict(form).get("grant_type"),
                            sent=("basic header" if auth.startswith("Basic ") else
                                  "form secret" if "client_secret" in keys else "no secret"))
                if auth.startswith("Basic "):
                    try:
                        cid, secret = base64.b64decode(auth[6:]).decode("utf-8").split(":", 1)
                        cid, secret = unquote(cid), unquote(secret)
                        added = []
                        if "client_id" not in keys:
                            form.append(("client_id", cid))
                            added.append("client_id")
                        if "client_secret" not in keys and secret:
                            form.append(("client_secret", secret))
                            added.append("client_secret")
                        if added:
                            body = urlencode(form).encode()
                            note["copied_from_header"] = added
                    except (ValueError, UnicodeDecodeError):
                        note["basic_header"] = "unreadable"
                note["client_id"] = (dict(parse_qsl(body.decode("utf-8", "replace"))).get("client_id") or "")[:12]

        # Pass the (possibly rewritten) body on, with a matching Content-Length.
        new_headers = [(k, v) for k, v in scope.get("headers", []) if k.lower() != b"content-length"]
        new_headers.append((b"content-length", str(len(body)).encode()))
        scope = dict(scope, headers=new_headers)
        sent_body = False

        async def new_receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        status = {"code": 0}
        error_body = bytearray()

        async def new_send(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            elif message["type"] == "http.response.body" and status["code"] >= 400 and len(error_body) < 600:
                error_body.extend(message.get("body", b"")[:600])
            await send(message)

        await self.app(scope, new_receive, new_send)

        if status["code"] >= 400:
            logger.warning("[oauth-compat] %s failed %s: %s | %s", path, status["code"], note,
                           bytes(error_body).decode("utf-8", "replace")[:300])
        else:
            logger.info("[oauth-compat] %s ok %s: %s", path, status["code"], note)
