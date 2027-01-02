from __future__ import annotations

import io
import ipaddress
import secrets
import socket
from typing import Iterable

import segno
from PIL import Image


def is_loopback_ip(remote: str | None) -> bool:
    """Return True if remote address is IPv4/IPv6 loopback (including IPv4-mapped IPv6)."""
    if not remote:
        return False
    host = remote.strip()
    if host.startswith("[") and "]" in host:
        host = host[1 : host.index("]")]
    if "%" in host:
        host = host.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def _ipv4_rank_key(ip_str: str, primary_ip: str | None) -> tuple[int, int, str]:
    if primary_ip and ip_str == primary_ip:
        return (0, 0, ip_str)
    if ip_str.startswith("192.168."):
        return (1, 0, ip_str)
    if ip_str.startswith("10."):
        return (2, 0, ip_str)
    # 172.16.0.0/12 is commonly used by WSL/Hyper-V/Docker virtual switches on Windows
    return (3, 0, ip_str)


def filter_and_rank_lan_ips(
    candidates: Iterable[str],
    primary_ip: str | None = None,
) -> list[str]:
    """Filter to private, non-loopback, non-link-local IPv4s and rank real LAN NICs first."""
    valid: dict[str, None] = {}
    all_raw = list(candidates)
    if primary_ip:
        all_raw.insert(0, primary_ip)
    for raw in all_raw:
        if not raw:
            continue
        s = raw.strip()
        try:
            addr = ipaddress.ip_address(s)
        except ValueError:
            continue
        if not isinstance(addr, ipaddress.IPv4Address):
            continue
        if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
            continue
        if not addr.is_private:
            continue
        valid[str(addr)] = None

    return sorted(valid.keys(), key=lambda ip: _ipv4_rank_key(ip, primary_ip))


def _probe_default_route_ipv4() -> str | None:
    for target in (("1.1.1.1", 80), ("8.8.8.8", 80), ("192.168.1.1", 80)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(0.2)
            sock.connect(target)
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
        except OSError:
            continue
        finally:
            sock.close()
    return None


def detect_lan_ipv4_candidates() -> list[str]:
    """Discover private LAN IPv4 addresses on this machine, default-route NIC first."""
    primary = _probe_default_route_ipv4()
    found: list[str] = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if isinstance(ip, str):
                found.append(ip)
    except OSError:
        pass
    try:
        _, _, addrs = socket.gethostbyname_ex(socket.gethostname())
        found.extend(addrs)
    except OSError:
        pass
    return filter_and_rank_lan_ips(found, primary_ip=primary)


def generate_lan_token() -> str:
    """Generate a 16-character URL-safe pairing token (~96 bits of entropy)."""
    return secrets.token_urlsafe(12)[:16]


def generate_pair_code() -> str:
    """Generate an ephemeral 6-digit numeric pairing code."""
    return f"{secrets.randbelow(1_000_000):06d}"


def render_qr_svg(content: str, scale: int = 5, border: int = 3) -> str:
    qr = segno.make(content, error="m")
    buf = io.BytesIO()
    # omitsize=True emits a proper viewBox="0 0 N N" so CSS width/height:100% scales
    # the entire QR cleanly instead of cropping the right/bottom finder squares!
    qr.save(buf, kind="svg", scale=1, border=border, xmldecl=False, omitsize=True, dark="#111622", light="#f7f4eb")
    svg = buf.getvalue().decode("utf-8")
    # Also attach intrinsic pixel width/height alongside viewBox for contexts without CSS sizing.
    w, h = qr.symbol_size(scale=scale, border=border)
    return svg.replace("<svg ", f'<svg width="{w}" height="{h}" preserveAspectRatio="xMidYMid meet" ', 1)


def render_qr_pil(content: str, scale: int = 6, border: int = 2) -> Image.Image:
    qr = segno.make(content, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="png", scale=scale, border=border, dark="#111622", light="#f7f4eb")
    buf.seek(0)
    img = Image.open(buf)
    img.load()
    return img.convert("RGB")


def render_qr_terminal(content: str) -> str:
    qr = segno.make(content, error="m")
    buf = io.StringIO()
    qr.terminal(out=buf, compact=True, border=1)
    return buf.getvalue()
