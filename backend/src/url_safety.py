"""
Is a web address safe for our server to open?

The connector's analyze_website tool loads pages from our server. Without a check, someone could
point it at addresses only our server can reach (Railway's private network, the database, cloud
metadata). Only public http(s) addresses are allowed.
"""

import functools
import ipaddress
import socket
from typing import Optional
from urllib.parse import urlparse

_BLOCKED_SUFFIXES = (".internal", ".local", ".localhost", ".lan", ".home", ".corp")


def problem_with(url: str) -> Optional[str]:
    """None if the address is a public web page; otherwise a plain-language reason."""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return "That doesn't look like a web address."
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "Give a full web address starting with https://"
    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith(_BLOCKED_SUFFIXES):
        return "Only public web pages can be analyzed."
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return "That web address has an invalid port number. Check the address."
    try:
        infos = socket.getaddrinfo(host, port)
    except (socket.gaierror, UnicodeError, ValueError):
        return f"We couldn't find {host}. Check the address."
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global or ip.is_multicast:
            return "Only public web pages can be analyzed."
    return None


@functools.lru_cache(maxsize=512)
def host_is_public(host: str) -> bool:
    """True if every address the host name points to is a public internet address.

    Used by the crawler's browser to refuse requests a page makes to private addresses (a redirect,
    an image or a script pointing at the server's own network), not just the first address.
    """
    host = (host or "").lower().strip("[]").rstrip(".")
    if not host or host == "localhost" or host.endswith(_BLOCKED_SUFFIXES):
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError, ValueError):
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global or ip.is_multicast:
            return False
    return bool(infos)


def request_allowed(url: str) -> bool:
    """For the crawler's browser: may it fetch this address? Non-network addresses (data:, blob:,
    about:) never leave the browser, so they're fine; http(s) must go to a public host."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme in ("data", "blob", "about"):
        return True
    if parsed.scheme not in ("http", "https", "ws", "wss"):
        return False
    return host_is_public(parsed.hostname or "")
