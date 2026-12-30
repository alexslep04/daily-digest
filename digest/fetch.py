import ipaddress
import socket
import threading
import time
from collections import defaultdict
from urllib.parse import urljoin

import httpx
import trafilatura


class FetchError(Exception):
    pass


client = httpx.Client(trust_env=False, headers={"Accept-Encoding": "identity"},
                      limits=httpx.Limits(max_keepalive_connections=0))
_total = threading.Semaphore(8)
_sites = defaultdict(lambda: threading.Semaphore(2))


def _public_ip(host):
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        addresses = [ipaddress.ip_address(row[4][0])
                     for row in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)]
    if not addresses or any(not a.is_global or a.is_multicast or a.is_reserved for a in addresses):
        raise FetchError()
    return str(next((a for a in addresses if a.version == 4), addresses[0]))


def get(url: str) -> bytes:
    deadline = time.monotonic() + 15
    try:
        for _ in range(6):
            target = httpx.URL(url)
            if target.scheme not in {"http", "https"} or not target.host or target.userinfo:
                raise FetchError()
            with _sites[target.host], _total:
                # Pin the validated address while retaining the hostname for TLS and HTTP.
                address = _public_ip(target.host)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise FetchError()
                with client.stream("GET", target.copy_with(host=address),
                                   headers={"Host": target.netloc.decode()},
                                   extensions={"sni_hostname": target.host},
                                   timeout=remaining) as response:
                    if response.has_redirect_location:
                        url = urljoin(str(target), response.headers["location"])
                        continue
                    response.raise_for_status()
                    data = bytearray()
                    for chunk in response.iter_bytes():
                        if len(data) + len(chunk) > 3_000_000 or time.monotonic() > deadline:
                            raise FetchError()
                        data.extend(chunk)
                    return bytes(data)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError) as exc:
        raise FetchError() from exc
    raise FetchError()


def article_text(url: str) -> str | None:
    try:
        text = trafilatura.extract(get(url), include_comments=False, include_tables=False)
        return text if text and len(text.split()) >= 100 else None
    except (FetchError, ValueError, TypeError):
        return None
