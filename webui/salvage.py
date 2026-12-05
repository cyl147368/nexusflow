from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from auth_flow import AuthFlow
from config import Config

from . import db, integration, token_refresh
from .account_recovery import recover_account

logger = logging.getLogger("webui.salvage")

STATUS_KEY = "registered_salvage_status"
RESULT_KEY = "registered_salvage_result"
_THREAD: threading.Thread | None = None


class EmailOtpRequired(RuntimeError):
    pass


class _NoEmailOtp:
    def set_otp_mode(self, _mode: str) -> None:
        return None

    def wait_for_otp(self, *_args, **_kwargs):
        raise EmailOtpRequired("EMAIL_OTP_REQUIRED")


def _save_status(payload: dict) -> dict:
    payload["updated_at"] = time.time()
    db.set_setting(STATUS_KEY, json.dumps(payload, ensure_ascii=False))
    return payload


def status() -> dict:
    raw = db.get_setting(STATUS_KEY, "{}")
    try:
        data = json.loads(raw)
    except Exception:
        data = {}
    data["thread_alive"] = bool(_THREAD and _THREAD.is_alive())
    return data


def _backup_database() -> str:
    source_path = Path(db.DB_PATH)
    backup_dir = source_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"webui-before-salvage-{int(time.time())}.db"
    with sqlite3.connect(source_path) as source:
        with sqlite3.connect(target) as destination:
            source.backup(destination)
    try:
        target.chmod(0o600)
    except OSError:
        pass
    return str(target)


def _network_error(message: str) -> bool:
    text = message.lower()
    return any(marker in text for marker in (
        "timeout",
        "timed out",
        "connection",
        "connect error",
        "curl:",
        "curl (",
        "tls",
        "ssl",
        "proxy",
        "cloudflare",
        "warmup",
    ))


def _probe_password_totp(row: dict, proxy: str) -> dict:
    email = str(row.get("email") or "").strip().lower()
    password = str(row.get("password") or "").strip()
    totp_secret = str(row.get("totp_secret") or "").strip()
    if not email or not password or not totp_secret:
        return {"ok": False, "kind": "missing_credentials"}

    cfg = Config()
    cfg.proxy = proxy.strip() or None
    flow = AuthFlow(
        cfg,
        env_overrides={
            "WEBUI_ALLOW_LOGIN": "1",
            "OTP_TIMEOUT": "2",
            "OTP_MAX_DELIVERIES": "1",
            "SKIP_OAUTH_TOKEN_EXCHANGE": "1",
            "OAUTH_CODEX_RT_EXCHANGE": "0",
            "OAUTH_CODEX_RT_BEFORE_CALLBACK": "0",
            "OAUTH_SECONDARY_AUTHORIZE_EXCHANGE": "0",
            "AUTH_IP_ROTATIONS": "1",
            "CHATGPT_AUTH_BOOTSTRAP_ENABLED": "0",
        },
        account_callback=lambda _email: {
            "password": password,
            "totp_secret": totp_secret,
        },
    )
    try:
        result = flow.run_protocol_login(
            _NoEmailOtp(),
            email,
            password=password,
        ).to_dict()
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        if "EMAIL_OTP_REQUIRED" in message or "email-verification" in message.lower():
            kind = "email_otp_required"
        elif _network_error(message):
            kind = "network"
        else:
            kind = "auth_failed"
        return {"ok": False, "kind": kind, "error": message[:300]}

    access_token = str(result.get("access_token") or "").strip()
    if not access_token:
        return {"ok": False, "kind": "missing_access_token"}
    db.update_registered_tokens(
        email,
        access_token=access_token,
        session_token=str(result.get("session_token") or "").strip(),
        refresh_token=str(result.get("refresh_token") or "").strip(),
        refreshed_at=time.time(),
        method="password_totp_salvage",
        expires=result.get("expires"),
        device_id=str(result.get("device_id") or "").strip(),
        cookie_header=str(result.get("cookie_header") or "").strip(),
        id_token=str(result.get("id_token") or "").strip(),
        csrf_token=str(result.get("csrf_token") or "").strip(),
    )
    return {
        "ok": True,
        "kind": "password_totp",
        "at_len": len(access_token),
    }


def _ensure_relay(row: dict, cfg: dict) -> dict | None:
    email = str(row.get("email") or "").strip().lower()
    stored = db.get_account(email)
    if stored and str(stored.get("relay_url") or "").strip():
        return stored
    mailbox = integration._create_mailbox_link(
        cfg,
        address=email,
        account_id=str(cfg.get("icloud_account_id") or ""),
        label=f"Salvage {email}",
    )
    db.import_accounts(
        f"{email}----{mailbox['internal_relay_url']}",
        kind="icloud_relay",
        workflow_scope=str(row.get("workflow_scope") or "integration"),
    )
    return db.get_account(email)


def _recover_with_active_alias(row: dict, cfg: dict) -> dict:
    email = str(row.get("email") or "").strip().lower()
    account = _ensure_relay(row, cfg)
    if not account:
        return {"ok": False, "kind": "missing_relay"}
    account = dict(account)
    account.update(
        email=email,
        kind="icloud_relay",
        workflow_scope=str(row.get("workflow_scope") or "integration"),
    )
    try:
        result = recover_account(
            account,
            {
                "relay_url": account.get("relay_url") or "",
                "proxy": "",
                "otp_timeout": 90,
                "want_2fa": True,
                "new_password": (
                    str(row.get("password") or "").strip()
                    or "qweasd123456"
                ),
                "workflow_scope": account["workflow_scope"],
                "delete_alias_on_failure": False,
            },
        )
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        return {
            "ok": False,
            "kind": "network" if _network_error(message) else "auth_failed",
            "error": message[:300],
        }
    if result.get("ok"):
        return {"ok": True, "kind": "active_alias"}
    return {
        "ok": False,
        "kind": "auth_failed",
        "error": str(result.get("error") or "active alias recovery failed")[:300],
    }


def _try_refresh_token(row: dict, proxy: str) -> dict:
    email = str(row.get("email") or "").strip().lower()
    result = token_refresh.refresh_registered_access_token(email, proxy)
    if result.get("ok"):
        return {"ok": True, "kind": "refresh_token"}
    message = str(result.get("error") or "refresh failed")
    return {
        "ok": False,
        "kind": "network" if _network_error(message) else "auth_failed",
        "error": message[:300],
    }


def _salvage_one(
    row: dict,
    active_aliases: set[str],
    cfg: dict,
    proxy: str,
) -> tuple[str, dict]:
    email = str(row.get("email") or "").strip().lower()
    if email in active_aliases:
        result = _recover_with_active_alias(row, cfg)
        if result.get("ok"):
            return email, result
    if int(row.get("rt_len") or 0) > 0:
        result = _try_refresh_token(row, proxy)
        if result.get("ok"):
            return email, result
    else:
        result = {"ok": False, "kind": "no_refresh_token"}

    password = str(row.get("password") or "").strip()
    totp_secret = str(row.get("totp_secret") or "").strip()
    if password and totp_secret:
        probe = _probe_password_totp(row, proxy)
        if probe.get("ok"):
            return email, probe
        return email, probe
    return email, {"ok": False, "kind": "missing_credentials"}


def start(
    *,
    delete_unrecoverable: bool = False,
    workers: int = 2,
    proxy: str = "",
    limit: int = 0,
) -> dict:
    global _THREAD
    if _THREAD and _THREAD.is_alive():
        raise RuntimeError("批量找回任务正在运行")
    payload = {
        "status": "running",
        "stage": "preparing",
        "started_at": time.time(),
        "finished_at": None,
        "total": 0,
        "processed": 0,
        "recovered": 0,
        "recoverable_failed": 0,
        "deleted": 0,
        "kept_for_retry": 0,
        "delete_unrecoverable": bool(delete_unrecoverable),
        "workers": max(1, min(4, int(workers))),
        "proxy": bool(str(proxy or "").strip()),
        "limit": max(0, int(limit)),
        "error": "",
    }
    _save_status(payload)

    def worker() -> None:
        try:
            _run(
                payload,
                proxy=str(proxy or "").strip(),
                limit=max(0, int(limit)),
            )
        except Exception as exc:
            payload.update(
                status="failed",
                stage="failed",
                error=f"{type(exc).__name__}: {exc}"[:500],
                finished_at=time.time(),
            )
            _save_status(payload)
            logger.exception("[salvage] failed")

    _THREAD = threading.Thread(
        target=worker,
        name="registered-salvage",
        daemon=True,
    )
    _THREAD.start()
    return payload


def _run(payload: dict, *, proxy: str, limit: int = 0) -> None:
    payload["stage"] = "backup"
    _save_status(payload)
    backup_path = _backup_database()
    payload["backup_path"] = backup_path

    rows = db.list_registered_full(
        limit=50000,
        filter_rt="token_invalid",
    )
    if limit > 0:
        rows = rows[:limit]
    cfg = db.get_integration_internal_config()
    account_id = str(cfg.get("icloud_account_id") or "").strip()
    aliases = integration.list_icloud_aliases(account_id).get("aliases") or []
    active_aliases = {
        str(item.get("email") or "").strip().lower()
        for item in aliases
        if item.get("active")
    }
    payload.update(
        stage="salvaging",
        total=len(rows),
        active_alias_total=len(active_aliases),
    )
    _save_status(payload)

    results: dict[str, dict] = {}
    workers = int(payload["workers"])
    with ThreadPoolExecutor(
        max_workers=workers,
        thread_name_prefix="account-salvage",
    ) as pool:
        futures = {
            pool.submit(_salvage_one, row, active_aliases, cfg, proxy): row
            for row in rows
        }
        for index, future in enumerate(as_completed(futures), 1):
            row = futures[future]
            email = str(row.get("email") or "").strip().lower()
            try:
                _, result = future.result()
            except Exception as exc:
                result = {
                    "ok": False,
                    "kind": "network",
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                }
            results[email] = result
            payload["processed"] = index
            if result.get("ok"):
                payload["recovered"] += 1
            elif result.get("kind") in {"network", "missing_relay"}:
                payload["kept_for_retry"] += 1
            else:
                payload["recoverable_failed"] += 1
            if index % 5 == 0 or index == len(rows):
                _save_status(payload)

    delete_candidates = []
    for email, result in results.items():
        if result.get("ok"):
            continue
        if result.get("kind") in {"network", "missing_relay"}:
            continue
        if email in active_aliases:
            continue
        delete_candidates.append(email)

    payload["stage"] = "cleanup"
    payload["delete_candidates"] = len(delete_candidates)
    _save_status(payload)
    if payload["delete_unrecoverable"] and delete_candidates:
        deleted = 0
        pool_deleted = 0
        for start_at in range(0, len(delete_candidates), 200):
            chunk = delete_candidates[start_at:start_at + 200]
            deleted += db.delete_registered_by_emails(chunk)
            pool_deleted += db.delete_accounts_by_emails(chunk)
        payload["deleted"] = deleted
        payload["pool_deleted"] = pool_deleted

    result_path = (
        Path(db.DB_PATH).parent
        / "logs"
        / f"salvage-{int(payload['started_at'])}.json"
    )
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(
        json.dumps(
            {
                "summary": payload,
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    payload.update(
        status="completed",
        stage="completed",
        result_path=str(result_path),
        finished_at=time.time(),
    )
    _save_status(payload)
    db.set_setting(
        RESULT_KEY,
        json.dumps({
            "summary": payload,
            "unrecoverable": [
                email
                for email, result in results.items()
                if not result.get("ok")
                and result.get("kind") not in {"network", "missing_relay"}
                and email not in active_aliases
            ],
        }, ensure_ascii=False),
    )
