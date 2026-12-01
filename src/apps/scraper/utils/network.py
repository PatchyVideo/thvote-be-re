"""Scraper network utilities.

Provides HTTP request functionality for scraping.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

# M-4: cap outbound response size and hops, and block private/loopback targets
# to mitigate SSRF and memory exhaustion when scraping external nomination URLs.
MAX_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MiB
MAX_REDIRECTS = 5


def _is_disallowed_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def assert_safe_outbound_url(url: str) -> None:
    """Validate that *url* is http(s) and does not point to a non-public host."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Disallowed URL scheme: {parsed.scheme!r}")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("URL missing hostname")
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        raise ValueError(f"Disallowed internal hostname: {host!r}")

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None

    if literal is not None:
        if _is_disallowed_ip(literal):
            raise ValueError(f"Disallowed non-public IP target: {host}")
        return

    try:
        infos = socket.getaddrinfo(host, parsed.port or 80, type=socket.SOCK_STREAM)
    except socket.gaierror:
        # Let httpx surface DNS failures naturally (and avoid breaking offline
        # unit tests that inject mock transports for synthetic hostnames).
        return

    for info in infos:
        ip_str = info[4][0]
        try:
            resolved = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if _is_disallowed_ip(resolved):
            raise ValueError(
                f"Hostname {host!r} resolves to disallowed non-public IP"
            )


async def _send_bounded(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    timeout: float,
    follow_redirects: bool,
    max_bytes: int = MAX_RESPONSE_BYTES,
    **req_kwargs: Any,
) -> httpx.Response:
    """Execute an HTTP request with per-hop SSRF validation and body size cap."""
    current_url = url
    current_method = method.upper()
    hops = 0

    while True:
        assert_safe_outbound_url(current_url)
        async with client.stream(
            current_method, current_url, timeout=timeout, **req_kwargs
        ) as resp:
            if (
                follow_redirects
                and resp.is_redirect
                and resp.headers.get("Location")
            ):
                hops += 1
                if hops > MAX_REDIRECTS:
                    raise ValueError(f"Too many redirects (> {MAX_REDIRECTS})")
                current_url = urljoin(current_url, resp.headers["Location"])
                if resp.status_code in (301, 302, 303):
                    current_method = "GET"
                    req_kwargs.pop("data", None)
                    req_kwargs.pop("json", None)
                continue

            content_length = resp.headers.get("Content-Length")
            if content_length:
                try:
                    if int(content_length) > max_bytes:
                        raise ValueError(
                            f"Response exceeds max allowed size ({max_bytes} bytes)"
                        )
                except ValueError as exc:
                    if "exceeds max allowed size" in str(exc):
                        raise

            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(
                        f"Response exceeds max allowed size ({max_bytes} bytes)"
                    )
                chunks.append(chunk)

            return httpx.Response(
                status_code=resp.status_code,
                headers=resp.headers,
                content=b"".join(chunks),
                request=resp.request,
            )


async def get_redirect_url(url: str) -> str | None:
    """Get redirect URL from short URLs (like b23.tv).

    Args:
        url: Short URL to resolve

    Returns:
        Redirected URL or None
    """
    try:
        assert_safe_outbound_url(url)
    except ValueError:
        return None
    async with httpx.AsyncClient(follow_redirects=False) as client:
        try:
            response = await client.head(url, timeout=10.0)
            location = response.headers.get("Location")
            if location:
                resolved = urljoin(url, location)
                assert_safe_outbound_url(resolved)
                return location
            return None
        except Exception:
            return None


async def request_website(url: str, **kwargs: Any) -> httpx.Response:
    """Send HTTP request to a website (no proxy).

    Args:
        url: Target URL
        **kwargs: Additional httpx arguments

    Returns:
        HTTP response
    """
    timeout = kwargs.pop("timeout", 30.0)
    follow_redirects = bool(kwargs.pop("follow_redirects", False))
    method = kwargs.pop("method", None)
    req_kwargs: dict[str, Any] = {}
    for key in ("params", "data", "json"):
        if key in kwargs:
            req_kwargs[key] = kwargs.pop(key)
    if req_kwargs.get("data") or req_kwargs.get("json") or method == "post":
        http_method = "POST"
    else:
        http_method = "GET"

    async with httpx.AsyncClient(follow_redirects=False, **kwargs) as client:
        return await _send_bounded(
            client,
            http_method,
            url,
            timeout=timeout,
            follow_redirects=follow_redirects,
            **req_kwargs,
        )


async def request_api(url: str, **kwargs: Any) -> dict[str, Any]:
    """Send HTTP request to an API endpoint (no proxy).

    Args:
        url: Target API URL
        **kwargs: Additional httpx arguments (headers, cookies, etc.)

    Returns:
        JSON response as dict
    """
    timeout = kwargs.pop("timeout", 30.0)
    method = kwargs.pop("method", None)
    if kwargs.get("data") or kwargs.get("json") or method == "post":
        http_method = "POST"
    else:
        http_method = "GET"

    async with httpx.AsyncClient(follow_redirects=False) as client:
        response = await _send_bounded(
            client,
            http_method,
            url,
            timeout=timeout,
            follow_redirects=True,
            **kwargs,
        )

        # Debug: check if response is valid JSON
        text = response.text
        if not text or not text.strip():
            raise ValueError(
                f"Empty response from {url}, status={response.status_code}"
            )

        try:
            return response.json()
        except Exception:
            raise ValueError(f"Invalid JSON from {url}: {text[:200]}")


async def wait_for_rate_limit(site: str, limit: float) -> None:
    """Wait for rate limit interval.

    Args:
        site: Site name for rate limiting
        limit: Minimum interval between requests in seconds
    """
    from src.apps.scraper.utils.cache import get_rate_limit_last, set_rate_limit_last

    last = await get_rate_limit_last(site)
    if last:
        elapsed = time.time() - last
        if elapsed < limit:
            await asyncio.sleep(limit - elapsed)

    await set_rate_limit_last(site, time.time())


# Aliases for sites that were "abroad" in the old backend
# In the new backend there is no proxy distinction - same client is used
request_abroad_website = request_website
request_abroad_api = request_api
