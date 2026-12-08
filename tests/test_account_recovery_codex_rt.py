from webui.account_recovery import _recovery_env_overrides


def test_recovery_keeps_web_session_only_by_default():
    overrides = _recovery_env_overrides(180, want_codex_rt=False)

    assert overrides["SKIP_OAUTH_TOKEN_EXCHANGE"] == "1"
    assert overrides["OAUTH_CODEX_RT_EXCHANGE"] == "0"
    assert overrides["OAUTH_CODEX_RT_BEFORE_CALLBACK"] == "0"


def test_recovery_can_request_codex_refresh_token_after_callback():
    overrides = _recovery_env_overrides(240, want_codex_rt=True)

    assert overrides["OTP_TIMEOUT"] == "240"
    assert overrides["SKIP_OAUTH_TOKEN_EXCHANGE"] == "1"
    assert overrides["OAUTH_CODEX_RT_EXCHANGE"] == "1"
    assert overrides["OAUTH_CODEX_RT_BEFORE_CALLBACK"] == "0"
