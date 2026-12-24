"""Rules for links shown to users, shared by the parser, digests and screens."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit

_DNS_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_MAX_URL_LENGTH = 2048
# RFC 3986 fragment characters; anything else is dropped rather than passed on.
_URL_FRAGMENT = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=:@/?%-]*")


def normalize_http_url(value: str, *, keep_fragment: bool = False) -> str | None:
    candidate = value.strip()
    if (
        not candidate
        or len(candidate) > _MAX_URL_LENGTH
        or any(
            character.isspace() or ord(character) < 32 or ord(character) == 127
            for character in candidate
        )
        or "\\" in candidate
    ):
        return None
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except (UnicodeError, ValueError):
        return None
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port == 0
    ):
        return None
    try:
        hostname = parsed.hostname.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError:
        return None
    if not hostname or len(hostname) > 253 or "%" in hostname:
        return None
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        labels = hostname.split(".")
        if len(labels) < 2 or any(_DNS_LABEL.fullmatch(label) is None for label in labels):
            return None
    else:
        if not address.is_global:
            return None
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    netloc = hostname
    if port is not None:
        netloc += f":{port}"
    fragment = (
        parsed.fragment
        if keep_fragment and _URL_FRAGMENT.fullmatch(parsed.fragment) is not None
        else ""
    )
    return urlunsplit((parsed.scheme.lower(), netloc, parsed.path or "/", parsed.query, fragment))


def registration_link(registration_url: str | None, details_url: str | None) -> str | None:
    """Prefer the site registration form over the external short link.

    The form is only offered while the source reports open registration; without an
    event anchor the bare theme page is less useful than the external link.
    """
    external = normalize_http_url(registration_url or "")
    if external is None:
        return None
    site = normalize_http_url(details_url or "", keep_fragment=True)
    if site is not None and urlsplit(site).fragment:
        return site
    return external
