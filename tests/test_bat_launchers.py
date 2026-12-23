from pathlib import Path
import re


def test_unified_bat_launcher_crlf_and_ascii_flow():
    repo_root = Path(__file__).resolve().parent.parent
    bat = repo_root / "白银之城导航.bat"
    assert bat.exists(), "Primary unified launcher 白银之城导航.bat missing"
    raw = bat.read_bytes()
    assert b"\r\n" in raw
    assert b"\n" not in raw.replace(b"\r\n", b""), "Contains bare LF"

    text = raw.decode("utf-8")
    assert "tracker.desktop_app" in text
    assert "pythonw.exe" in text
    assert "segno" in text
    # Ensure no non-ASCII characters inside parenthesized if (...) blocks
    for block in re.findall(r"\([^)]*\)", text):
        assert all(ord(ch) < 128 for ch in block), f"Non-ASCII inside parens: {block!r}"
