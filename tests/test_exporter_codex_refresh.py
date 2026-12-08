from webui import exporter


def test_refresh_codex_credentials_keeps_web_session_and_rotates_tokens(monkeypatch):
    monkeypatch.setattr(
        exporter,
        "refresh_codex_token",
        lambda _rt, timeout=0: {
            "access_token": "codex-access",
            "refresh_token": "rotated-refresh",
            "id_token": "codex-id",
        },
    )
    cred = {
        "email": "user@example.com",
        "access_token": "web-access",
        "session_token": "web-session",
        "refresh_token": "old-refresh",
    }

    refreshed, fresh = exporter.refresh_codex_credentials(cred)

    assert refreshed["access_token"] == "codex-access"
    assert refreshed["refresh_token"] == "rotated-refresh"
    assert refreshed["session_token"] == "web-session"
    assert refreshed["client_id"] == exporter.CODEX_CLIENT_ID
    assert fresh["refresh_token"] == "rotated-refresh"


def test_run_exports_notifies_caller_about_rotated_refresh_token(monkeypatch):
    monkeypatch.setattr(
        exporter,
        "refresh_codex_token",
        lambda _rt, timeout=0: {
            "access_token": "codex-access",
            "refresh_token": "rotated-refresh",
            "id_token": "codex-id",
        },
    )
    monkeypatch.setattr(
        exporter,
        "export_to_sub2api",
        lambda cred, _cfg, **_kwargs: {
            "ok": cred["access_token"] == "codex-access",
        },
    )
    persisted = []

    result = exporter.run_exports(
        {"email": "user@example.com", "refresh_token": "old-refresh"},
        sub2api_cfg={"enabled": True},
        on_refresh=persisted.append,
    )

    assert result["sub2api"]["ok"] is True
    assert persisted[0]["refresh_token"] == "rotated-refresh"
