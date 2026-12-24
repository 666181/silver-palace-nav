from __future__ import annotations

import asyncio
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from tracker.config import AppConfig, load_config, save_config
from tracker.server import LanAuthManager, create_app


class _DummySM:
    state = "idle"
    scale = None

    class _Pose:
        state = "idle"
        x = 0.0
        y = 0.0
        heading = 0.0
        confidence = 0.0

        def to_dict(self) -> dict:
            return {"type": "pose", "state": "idle", "x": 0.0, "y": 0.0, "heading": 0.0, "confidence": 0.0}

    last_pose = _Pose()

    def handle_command(self, action: str) -> None:
        pass


def test_language_config_and_api(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg = AppConfig(language="ja")
    save_config(cfg, cfg_path)
    reloaded = load_config(cfg_path)
    assert reloaded.language == "ja"

    async def _run() -> None:
        saved_langs: list[str] = []

        def on_set_lang(lang: str) -> str:
            saved_langs.append(lang)
            cfg.language = lang
            return lang

        auth = LanAuthManager("tok1234567890123")
        app = create_app(
            _DummySM(),  # type: ignore[arg-type]
            config=cfg,
            auth_manager=auth,
            on_set_language=on_set_lang,
            loopback_checker=lambda req: req.headers.get("X-Test-LAN") != "1",
        )
        async with TestClient(TestServer(app)) as cli:
            # LAN forbidden from mutating desktop language
            r_lan = await cli.post("/api/ui/language", json={"language": "en"}, headers={"X-Test-LAN": "1"})
            assert r_lan.status == 403

            # Loopback updates language cleanly
            r_ok = await cli.post("/api/ui/language", json={"language": "en"})
            assert r_ok.status == 200
            assert (await r_ok.json())["language"] == "en"
            assert saved_langs == ["en"]

            # Invalid language falls back to "auto"
            r_inv = await cli.post("/api/ui/language", json={"language": "xx-BAD"})
            assert r_inv.status == 200
            assert (await r_inv.json())["language"] == "auto"

            # /api/meta exposes current language
            r_meta = await cli.get("/api/meta")
            assert r_meta.status == 200
            assert (await r_meta.json())["language"] == "auto"

            # /sp-nav/i18n.js and /static/i18n.js are served cleanly (both loopback and LAN for /pair)
            for url in ("/sp-nav/i18n.js", "/static/i18n.js"):
                r_js = await cli.get(url)
                assert r_js.status == 200
                body = await r_js.text()
                assert "__SP_NAV_I18N__" in body
                assert "日本語" in body

            r_lan_js = await cli.get("/static/i18n.js", headers={"X-Test-LAN": "1"})
            assert r_lan_js.status == 200
            r_lan_app = await cli.get("/static/app.js", headers={"X-Test-LAN": "1"})
            assert r_lan_app.status == 403

    asyncio.run(_run())
