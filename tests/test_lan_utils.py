import re
from PIL import Image
from tracker.lan_utils import (
    detect_lan_ipv4_candidates,
    filter_and_rank_lan_ips,
    generate_lan_token,
    generate_pair_code,
    is_loopback_ip,
    render_qr_pil,
    render_qr_svg,
    render_qr_terminal,
)


def test_is_loopback_ip():
    assert is_loopback_ip("127.0.0.1") is True
    assert is_loopback_ip("127.0.0.2") is True
    assert is_loopback_ip("::1") is True
    assert is_loopback_ip("::ffff:127.0.0.1") is True
    assert is_loopback_ip("192.168.1.10") is False
    assert is_loopback_ip("10.0.0.5") is False
    assert is_loopback_ip("") is False
    assert is_loopback_ip(None) is False


def test_filter_and_rank_lan_ips():
    ranked = filter_and_rank_lan_ips(
        [
            "127.0.0.1",
            "169.254.12.34",
            "8.8.8.8",
            "172.24.16.1",
            "192.168.1.20",
            "10.0.0.8",
            "192.168.1.20",
        ],
        primary_ip="10.0.0.8",
    )
    assert ranked == ["10.0.0.8", "192.168.1.20", "172.24.16.1"]


def test_detect_lan_ipv4_candidates_returns_private_ips():
    ips = detect_lan_ipv4_candidates()
    assert isinstance(ips, list)
    for ip in ips:
        assert not is_loopback_ip(ip)


def test_tokens_and_qr_renderers():
    tok = generate_lan_token()
    assert len(tok) == 16
    assert re.fullmatch(r"[A-Za-z0-9_-]{16}", tok)

    code = generate_pair_code()
    assert re.fullmatch(r"\d{6}", code)

    url = f"http://192.168.0.5:18765/map?token={tok}"
    svg = render_qr_svg(url)
    assert "<svg" in svg and "</svg>" in svg

    img = render_qr_pil(url, scale=5, border=2)
    assert isinstance(img, Image.Image)
    assert img.width == img.height
    assert img.width >= 100

    term = render_qr_terminal(url)
    assert "\n" in term and len(term.strip()) > 40
