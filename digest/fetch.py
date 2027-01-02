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


client = httpx.Client(trust_env=False, headers={
    "Accept-Encoding": "identity",
    "User-Agent": "DailyDigest/0.1 (+https://github.com/alexslep04/daily-digest)",
}, limits=httpx.Limits(max_keepalive_connections=0))
_total = threading.Semaphore(8)
_sites = defaultdict(lambda: threading.Semaphore(2))
_paces = {"news.google.com": 1.0, "export.arxiv.org": 3.0}
_pace_lock = threading.Lock()
_last_hit: dict[str, float] = {}


def _site_semaphore(host):
    if host in _paces and host not in _sites:
        _sites[host] = threading.Semaphore(1)
    return _sites[host]


def _wait_pace(host):
    gap = _paces.get(host)
    if not gap:
        return
    with _pace_lock:
        now = time.monotonic()
        wait = gap - (now - _last_hit.get(host, 0))
        if wait > 0:
            time.sleep(wait)
        _last_hit[host] = time.monotonic()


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
            with _site_semaphore(target.host), _total:
                # Pin the validated address while retaining the hostname for TLS and HTTP.
                address = _public_ip(target.host)
                if target.host in _paces:
                    _wait_pace(target.host)
                    deadline = time.monotonic() + (30 if target.host == "export.arxiv.org" else 15)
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
                    if response.status_code in (429, 503) and target.host in _paces:
                        time.sleep(1.5)
                        remaining = deadline - time.monotonic()
                        if remaining > 0:
                            with client.stream("GET", target.copy_with(host=address),
                                               headers={"Host": target.netloc.decode()},
                                               extensions={"sni_hostname": target.host},
                                               timeout=remaining) as retry:
                                if retry.has_redirect_location:
                                    url = urljoin(str(target), retry.headers["location"])
                                    continue
                                retry.raise_for_status()
                                data = bytearray()
                                for chunk in retry.iter_bytes():
                                    if len(data) + len(chunk) > 3_000_000 or time.monotonic() > deadline:
                                        raise FetchError()
                                    data.extend(chunk)
                                return bytes(data)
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
