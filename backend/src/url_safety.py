"""
Is a web address safe for our server to open?

The connector's analyze_website tool loads pages from our server. Without a check, someone could
point it at addresses only our server can reach (Railway's private network, the database, cloud
metadata). Only public http(s) addresses are allowed.
"""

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
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror:
        return f"We couldn't find {host}. Check the address."
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global or ip.is_multicast:
            return "Only public web pages can be analyzed."
    return None
