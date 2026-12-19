import ipaddress
import socket
from urllib.parse import urlsplit

import httpx


class UnsafeTargetError(Exception):
    pass


def is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def resolve_public(host: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if not host:
        raise UnsafeTargetError("missing host")
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError) as exc:
        raise UnsafeTargetError("host cannot be resolved") from exc
    ips = [ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos]
    if not ips or not all(is_public_ip(ip) for ip in ips):
        raise UnsafeTargetError("host does not resolve to a public address")
    return min(ips, key=lambda ip: ip.version)


def pinned_get(url: str, timeout: float, headers: dict) -> httpx.Response:
    parts = urlsplit(url)
    ip = resolve_public(parts.hostname)
    ip_host = f"[{ip}]" if ip.version == 6 else str(ip)
    name = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    port = f":{parts.port}" if parts.port else ""
    pinned_url = parts._replace(netloc=ip_host + port).geturl()
    with httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False) as client:
        return client.get(
            pinned_url,
            headers={**headers, "Host": name + port},
            extensions={"sni_hostname": parts.hostname},
        )
