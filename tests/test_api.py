from __future__ import annotations

from fastapi.testclient import TestClient

from backend.main import app


client = TestClient(app)


def test_index_and_health():
    resp = client.get("/")
    assert resp.status_code == 200
    assert "PureMedia" in resp.text
    assert "/static/app.js?v=" in resp.text
    assert "/static/styles.css?v=" in resp.text
    assert "no-store" in resp.headers.get("cache-control", "")

    js_resp = client.get("/static/app.js")
    assert js_resp.status_code == 200
    assert "no-store" in js_resp.headers.get("cache-control", "")

    health = client.get("/api/health")
    assert health.status_code == 200
    data = health.json()
    assert data["ok"] is True
    assert data["ytdlp_available"] is True
    assert data["ffmpeg_available"] is True


def test_detect_endpoint():
    resp = client.post(
        "/api/detect",
        json={"input": "分享一段小红书内容 http://xhslink.com/a/abc123，快来看吧"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["detected"] is True
    assert data["platform"] == "xiaohongshu"
    assert data["urls"] == ["http://xhslink.com/a/abc123"]


def test_invalid_url_and_expired_token_rejected():
    resp = client.post("/api/extract", json={"input": "http://127.0.0.1:8080/internal"})
    assert resp.status_code == 400

    dl = client.get("/api/download/nonexistent-token")
    assert dl.status_code == 404

    prev = client.get("/api/preview/nonexistent-token")
    assert prev.status_code == 404


def test_settings_endpoint_never_leaks_cookie_values():
    resp = client.get("/api/settings")
    assert resp.status_code == 200
    data = resp.json()
    assert set(data["configured_cookies"].keys()) == {"youtube", "x", "tiktok", "douyin", "xiaohongshu"}
    for v in data["configured_cookies"].values():
        assert isinstance(v, bool)
    assert isinstance(data["allow_third_party_apis"], bool)


def test_third_party_toggle_defaults_off_and_persists(tmp_path, monkeypatch):
    import backend.extractors as extractors_pkg
    import backend.main as main_mod
    from backend.config import SettingsManager

    settings_file = tmp_path / "settings.json"
    isolated = SettingsManager(path=settings_file)
    monkeypatch.setattr(main_mod, "settings_manager", isolated)
    monkeypatch.setattr(extractors_pkg, "settings_manager", isolated)

    assert isolated.allow_third_party_apis is False
    assert client.get("/api/settings").json()["allow_third_party_apis"] is False
    assert client.get("/api/health").json()["allow_third_party_apis"] is False

    enable_resp = client.post("/api/settings", json={"allow_third_party_apis": True})
    assert enable_resp.status_code == 200
    assert enable_resp.json()["allow_third_party_apis"] is True
    assert client.get("/api/health").json()["allow_third_party_apis"] is True

    # Reload from disk to verify persistence
    reloaded = SettingsManager(path=settings_file)
    assert reloaded.allow_third_party_apis is True

    disable_resp = client.post("/api/settings", json={"allow_third_party_apis": False})
    assert disable_resp.status_code == 200
    assert disable_resp.json()["allow_third_party_apis"] is False
    assert SettingsManager(path=settings_file).allow_third_party_apis is False


def test_browser_cookie_import_filters_domains_and_never_leaks_secrets(tmp_path, monkeypatch):
    from http.cookiejar import Cookie, CookieJar
    import time

    import backend.extractors as extractors_pkg
    import backend.main as main_mod
    import backend.utils.browser_cookies as bc_mod
    from backend.config import SettingsManager
    from backend.models import Platform

    def _mk_cookie(domain: str, name: str, value: str, *, expires: int | None = None) -> Cookie:
        return Cookie(
            version=0,
            name=name,
            value=value,
            port=None,
            port_specified=False,
            domain=domain,
            domain_specified=True,
            domain_initial_dot=domain.startswith("."),
            path="/",
            path_specified=True,
            secure=True,
            expires=expires,
            discard=False,
            comment=None,
            comment_url=None,
            rest={},
            rfc2109=False,
        )

    future = int(time.time()) + 86400
    past = int(time.time()) - 3600
    jar = CookieJar()
    for c in (
        _mk_cookie(".douyin.com", "sessionid", "SECRET_DY_SESS", expires=future),
        _mk_cookie(".douyin.com", "expired_tok", "SHOULD_SKIP", expires=past),
        _mk_cookie(".x.com", "auth_token", "SECRET_X_AUTH", expires=future),
        _mk_cookie(".twitter.com", "auth_token", "OLD_TWITTER_AUTH", expires=future),
        _mk_cookie(".youtube.com", "SAPISID", "SECRET_YT_SAPISID", expires=future),
        _mk_cookie(".notyoutube.com", "evil", "SHOULD_NOT_MATCH", expires=future),
        _mk_cookie(".mybank.com", "bank_secret", "NEVER_IMPORT", expires=future),
    ):
        jar.set_cookie(c)

    settings_file = tmp_path / "settings.json"
    isolated = SettingsManager(path=settings_file)
    isolated.update(cookies={"tiktok": "EXISTING_TIKTOK_COOKIE"})
    monkeypatch.setattr(main_mod, "settings_manager", isolated)
    monkeypatch.setattr(extractors_pkg, "settings_manager", isolated)
    monkeypatch.setattr(bc_mod, "_load_browser_cookie_jar_sync", lambda browser, profile=None: jar)

    resp = client.post("/api/settings/import-browser-cookies", json={"browser": "firefox"})
    assert resp.status_code == 200
    body_text = resp.text
    # Ensure ZERO raw cookie secrets are ever returned in API responses
    for secret in ("SECRET_DY_SESS", "SECRET_X_AUTH", "SECRET_YT_SAPISID", "NEVER_IMPORT", "EXISTING_TIKTOK_COOKIE"):
        assert secret not in body_text

    data = resp.json()
    assert data["imported"]["douyin"] == {"found": True, "count": 1, "logged_in_hint": True}
    assert data["imported"]["x"] == {"found": True, "count": 1, "logged_in_hint": True}
    assert data["imported"]["youtube"] == {"found": True, "count": 1, "logged_in_hint": True}
    assert data["imported"]["tiktok"] == {"found": False, "count": 0, "logged_in_hint": False}

    # Verify saved formats & domain priority
    assert isolated.get_cookie(Platform.DOUYIN) == "sessionid=SECRET_DY_SESS"
    assert isolated.get_cookie(Platform.X) == "auth_token=SECRET_X_AUTH"
    yt_saved = isolated.get_cookie(Platform.YOUTUBE) or ""
    assert yt_saved.startswith("# Netscape HTTP Cookie File")
    assert "SECRET_YT_SAPISID" in yt_saved
    assert "SHOULD_NOT_MATCH" not in yt_saved
    # Pre-existing TikTok cookie preserved even though browser had none
    assert isolated.get_cookie(Platform.TIKTOK) == "EXISTING_TIKTOK_COOKIE"

    bad = client.post("/api/settings/import-browser-cookies", json={"browser": "invalid_browser"})
    assert bad.status_code == 400


def test_chromium_multi_profile_picks_logged_in_profile_and_converts_filetime(tmp_path, monkeypatch):
    import os
    import sqlite3
    import time

    import yt_dlp.cookies as ytdlp_cookies
    import backend.utils.browser_cookies as bc_mod

    browser_dir = tmp_path / "Chrome"
    p1 = browser_dir / "Profile 1"
    p4 = browser_dir / "Profile 4"
    p1.mkdir(parents=True)
    p4.mkdir(parents=True)

    now = int(time.time())
    future_filetime = (now + 86400 + 11_644_473_600) * 1_000_000
    expired_filetime = (now - 3600 + 11_644_473_600) * 1_000_000

    def _create_db(db_path, rows):
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE meta (key TEXT, value TEXT)")
        conn.execute("INSERT INTO meta VALUES ('version', '24')")
        conn.execute(
            "CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, "
            "path TEXT, expires_utc INTEGER, is_secure INTEGER)"
        )
        conn.executemany("INSERT INTO cookies VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        conn.commit()
        conn.close()

    # Profile 1 (older mtime): has logged-in Xiaohongshu cookies + expired cookie + YouTube FILETIME cookie
    _create_db(
        p1 / "Cookies",
        [
            (".xiaohongshu.com", "web_session", "XHS_LOGGED_IN", b"", "/", future_filetime, 1),
            (".xiaohongshu.com", "a1", "XHS_A1", b"", "/", future_filetime, 1),
            (".xiaohongshu.com", "old_tok", "EXPIRED", b"", "/", expired_filetime, 1),
            (".youtube.com", "SAPISID", "YT_SAPI", b"", "/", future_filetime, 1),
        ],
    )
    # Profile 4 (newer mtime): has NO Xiaohongshu cookies, only guest YouTube
    _create_db(
        p4 / "Cookies",
        [
            (".youtube.com", "VISITOR_INFO1_LIVE", "GUEST_ONLY", b"", "/", future_filetime, 1),
        ],
    )
    os.utime(p1 / "Cookies", (now - 600, now - 600))
    os.utime(p4 / "Cookies", (now, now))

    class _DummyDecryptor:
        def decrypt(self, val):
            return None

    monkeypatch.setattr(
        ytdlp_cookies,
        "_get_chromium_based_browser_settings",
        lambda b: {"browser_dir": str(browser_dir), "keyring_name": "Chrome", "supports_profiles": True},
    )
    monkeypatch.setattr(
        ytdlp_cookies,
        "get_cookie_decryptor",
        lambda *args, **kwargs: _DummyDecryptor(),
    )

    res = bc_mod._extract_chromium_multi_profile_sync("chrome", ["xiaohongshu", "youtube"])
    assert res["xiaohongshu"].found is True
    assert res["xiaohongshu"].logged_in_hint is True
    assert res["xiaohongshu"].count == 2
    assert "web_session=XHS_LOGGED_IN" in (res["xiaohongshu"].cookie_value or "")
    assert "EXPIRED" not in (res["xiaohongshu"].cookie_value or "")

    # For YouTube, Profile 1 (logged_in_hint=True) beats Profile 4 (newer mtime but guest-only),
    # and FILETIME expires_utc is converted to valid Unix epoch seconds (10 digits, not 17!)
    assert res["youtube"].found is True
    assert res["youtube"].logged_in_hint is True
    yt_val = res["youtube"].cookie_value or ""
    assert "YT_SAPI" in yt_val
    assert str(now + 86400) in yt_val


def test_chromium_permission_error_is_not_swallowed_as_not_found(tmp_path, monkeypatch):
    import pytest

    import backend.utils.browser_cookies as bc_mod

    browser_dir = tmp_path / "Chrome"
    browser_dir.mkdir()

    def _deny_iterdir(self):
        raise PermissionError(1, "Operation not permitted", str(self))

    monkeypatch.setattr(type(browser_dir), "iterdir", _deny_iterdir)

    with pytest.raises(PermissionError):
        bc_mod._find_chromium_cookie_dbs(browser_dir)


def test_public_mode_isolates_settings_blocks_server_browser_and_ignores_server_cookies(tmp_path, monkeypatch):
    import backend.extractors as extractors_pkg
    import backend.main as main_mod
    from backend.config import SettingsManager
    from backend.models import ExtractResult, Platform
    from backend.utils.url_parser import ParsedTarget

    # Pretend the server has sensitive local settings stored on disk
    settings_file = tmp_path / "server_settings.json"
    server_settings = SettingsManager(path=settings_file)
    server_settings.update(
        cookies={"x": "SERVER_OWNER_SECRET_COOKIE"},
        browser_cookies="chrome",
        browser_cookies_set=True,
        allow_third_party_apis=True,
    )
    monkeypatch.setattr(main_mod, "settings_manager", server_settings)
    monkeypatch.setattr(extractors_pkg, "settings_manager", server_settings)
    monkeypatch.setenv("PUREMEDIA_MODE", "public")
    monkeypatch.setenv("PUREMEDIA_RATE_LIMIT_PER_MIN", "0")

    # 1. Health & Settings never reveal server's local state
    health = client.get("/api/health").json()
    assert health["deploy_mode"] == "public"
    assert health["allow_third_party_apis"] is False

    settings_data = client.get("/api/settings").json()
    assert settings_data["deploy_mode"] == "public"
    assert settings_data["detected_browsers"] == []
    assert settings_data["browser_cookies"] is None
    assert settings_data["allow_third_party_apis"] is False
    assert all(v is False for v in settings_data["configured_cookies"].values())

    # 2. Mutating server settings or reading server browser cookies is strictly forbidden (403)
    assert client.post("/api/settings", json={"allow_third_party_apis": True}).status_code == 403
    assert client.post("/api/settings/import-browser-cookies", json={"browser": "chrome"}).status_code == 403

    # 3. Extraction ignores server settings AND ignores any client-supplied browser_cookies,
    #    using ONLY that client's per-request cookies & allow_third_party_apis
    captured: dict[str, object] = {}

    async def fake_parse_and_resolve(raw: str):
        return ParsedTarget(
            original_input=raw,
            extracted_url=raw,
            resolved_url=raw,
            platform=Platform.X,
            content_id="123",
        )

    class _FakeExtractor:
        async def extract(self, target, *, cookie=None, browser_cookies=None, allow_third_party_apis=False, on_progress=None):
            captured["cookie"] = cookie
            captured["browser_cookies"] = browser_cookies
            captured["allow_third_party_apis"] = allow_third_party_apis
            return ExtractResult(
                platform=Platform.X,
                platform_name="X (Twitter)",
                original_input=target.original_input,
                canonical_url=target.resolved_url,
                title="Isolated",
                media_items=[],
                extractor_used="test",
            )

    monkeypatch.setattr(extractors_pkg, "parse_and_resolve", fake_parse_and_resolve)
    monkeypatch.setitem(extractors_pkg.EXTRACTORS, Platform.X, _FakeExtractor())

    # Visitor sends NO cookies, tries to sneak browser_cookies="chrome"
    r1 = client.post(
        "/api/extract",
        json={"input": "https://x.com/u/status/123", "browser_cookies": "chrome"},
    )
    assert r1.status_code == 200
    assert captured["cookie"] is None
    assert captured["browser_cookies"] is None
    assert captured["allow_third_party_apis"] is False

    # Visitor sends their OWN cookie & opt-in third-party toggle from their browser localStorage
    r2 = client.post(
        "/api/extract",
        json={
            "input": "https://x.com/u/status/123",
            "cookies": {"x": "VISITOR_OWN_COOKIE"},
            "allow_third_party_apis": True,
        },
    )
    assert r2.status_code == 200
    assert captured["cookie"] == "VISITOR_OWN_COOKIE"
    assert captured["browser_cookies"] is None
    assert captured["allow_third_party_apis"] is True


def test_public_mode_rate_limit_enforced(monkeypatch):
    import backend.main as main_mod

    monkeypatch.setenv("PUREMEDIA_MODE", "public")
    monkeypatch.setenv("PUREMEDIA_RATE_LIMIT_PER_MIN", "2")
    main_mod._rate_limiter._hits.clear()

    # Use invalid localhost URL (fast 400 after passing rate limiter) to test 3rd call hits 429
    assert client.post("/api/extract", json={"input": "http://127.0.0.1/a"}).status_code == 400
    assert client.post("/api/extract", json={"input": "http://127.0.0.1/b"}).status_code == 400
    assert client.post("/api/extract", json={"input": "http://127.0.0.1/c"}).status_code == 429
    main_mod._rate_limiter._hits.clear()
