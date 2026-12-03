"""Refresh ChatGPT access tokens from pasted browser credentials."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from . import token_refresh


SESSION_COOKIE = "__Secure-next-auth.session-token"
SESSION_COOKIE_PREFIX = SESSION_COOKIE + "."


def _normalize_email(value: str) -> str:
    return str(value or "").strip().lower()


def _cookie_header(items) -> str:
    pairs = []
    if isinstance(items, dict):
        for name, value in items.items():
            if name and value is not None:
                pairs.append((str(name), str(value)))
    elif isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            value = item.get("value")
            if name and value is not None:
                pairs.append((str(name), str(value)))
    return "; ".join(f"{name}={value}" for name, value in pairs)


def _session_token_from_cookie_header(cookie_header: str) -> str:
    values = {}
    for part in str(cookie_header or "").split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if name == SESSION_COOKIE or name.startswith(SESSION_COOKIE_PREFIX):
            values[name] = value.strip()
    base = values.get(SESSION_COOKIE)
    if base:
        return base
    chunks = []
    for name, value in values.items():
        suffix = name[len(SESSION_COOKIE_PREFIX):]
        if suffix.isdigit():
            chunks.append((int(suffix), value))
    return "".join(value for _, value in sorted(chunks))


def _from_json_payload(payload: dict, fallback_email: str = "") -> Optional[dict]:
    user = payload.get("user")
    if not isinstance(user, dict):
        user = {}
    email = _normalize_email(
        fallback_email
        or payload.get("email")
        or user.get("email")
        or ""
    )
    if not email:
        return None

    cookie_header = str(
        payload.get("cookie_header")
        or payload.get("cookieHeader")
        or ""
    ).strip()
    if not cookie_header:
        cookie_header = _cookie_header(payload.get("cookies"))
    session_token = str(
        payload.get("sessionToken")
        or payload.get("session_token")
        or ""
    ).strip()
    if not session_token and cookie_header:
        session_token = _session_token_from_cookie_header(cookie_header)
    access_token = str(
        payload.get("accessToken")
        or payload.get("access_token")
        or ""
    ).strip()
    if not session_token and not cookie_header and not access_token:
        return None
    return {
        "email": email,
        "session_token": session_token,
        "cookie_header": cookie_header,
        "access_token": access_token,
        "source": "json",
    }


def _from_value(email: str, values: list[str]) -> Optional[dict]:
    email = _normalize_email(email)
    if not email or "@" not in email or not values:
        return None
    joined = "----".join(values).strip()
    if joined.startswith("{"):
        try:
            payload = json.loads(joined)
        except Exception:
            payload = None
        if isinstance(payload, dict):
            return _from_json_payload(payload, email)

    cleaned = [str(value or "").strip() for value in values]
    cleaned = [value for value in cleaned if value]
    if not cleaned:
        return None
    if len(cleaned) >= 2 and all(
        "=" not in value and ";" not in value
        for value in cleaned
    ):
        cookie_header = "; ".join(
            f"{SESSION_COOKIE_PREFIX}{index}={value}"
            for index, value in enumerate(cleaned)
        )
        return {
            "email": email,
            "session_token": "".join(cleaned),
            "cookie_header": cookie_header,
            "access_token": "",
            "source": "split_session_token",
        }

    value = cleaned[0]
    if value.lower().startswith("cookie:"):
        value = value.split(":", 1)[1].strip()
    if ";" in value or (
        "=" in value
        and SESSION_COOKIE in value
    ):
        session_token = _session_token_from_cookie_header(value)
        return {
            "email": email,
            "session_token": session_token,
            "cookie_header": value,
            "access_token": "",
            "source": "cookie_header",
        }
    return {
        "email": email,
        "session_token": value,
        "cookie_header": (
            f"{SESSION_COOKIE}={value}"
            if value
            else ""
        ),
        "access_token": "",
        "source": "session_token",
    }


def parse_external_inputs(text: str) -> tuple[list[dict], list[str]]:
    """Parse pasted credentials.

    Supported line formats:
      email----session_token
      email----session-token.0----session-token.1
      email----Cookie: __Secure-next-auth.session-token=...
      email----{"sessionToken": "...", "cookies": [...]}
    """
    records: list[dict] = []
    errors: list[str] = []
    for line_number, raw_line in enumerate(str(text or "").splitlines(), 1):
        line = raw_line.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        try:
            if line.startswith("{"):
                payload = json.loads(line)
                record = (
                    _from_json_payload(payload)
                    if isinstance(payload, dict)
                    else None
                )
            elif "----" in line:
                parts = [part.strip() for part in line.split("----")]
                record = _from_value(parts[0], parts[1:])
            elif "\t" in line:
                parts = [part.strip() for part in line.split("\t")]
                record = _from_value(parts[0], parts[1:])
            else:
                record = None
        except Exception as exc:
            record = None
            errors.append(f"第 {line_number} 行解析失败: {exc}")

        if record:
            records.append(record)
        elif not any(
            message.startswith(f"第 {line_number} 行")
            for message in errors
        ):
            errors.append(f"第 {line_number} 行缺少有效的 email----凭证")

    deduped: dict[str, dict] = {}
    for record in records:
        deduped[record["email"]] = record
    return list(deduped.values()), errors


def _refresh_one(
    record: dict,
    proxy: str,
    validate: bool,
    retries: int,
) -> dict:
    email = str(record.get("email") or "")
    result = {}
    last_error = ""
    for attempt in range(max(0, int(retries)) + 1):
        if record.get("session_token") or record.get("cookie_header"):
            if record.get("cookie_header"):
                result = token_refresh.refresh_with_cookie_header(
                    str(record["cookie_header"]),
                    proxy.strip() or None,
                )
            else:
                result = token_refresh._refresh_with_session_token(
                    str(record["session_token"]),
                    proxy.strip() or None,
                )
        elif record.get("access_token"):
            result = {
                "ok": True,
                "access_token": str(record["access_token"]),
                "session_token": "",
                "method": "provided_access_token",
            }
        else:
            result = {"ok": False, "error": "没有 Session Token、Cookie 或 AT"}

        if result.get("ok"):
            break
        last_error = str(result.get("error") or "刷新失败")
        status = int(result.get("status") or 0)
        retryable = status == 429 or status >= 500
        if not retryable and "429" not in last_error:
            break
        if attempt < retries:
            time.sleep(min(15, 2 * (attempt + 1)))

    if not result.get("ok"):
        return {
            "email": email,
            "ok": False,
            "status": "failed",
            "error": last_error or "刷新失败",
            "source": record.get("source") or "",
        }

    access_token = str(result.get("access_token") or "").strip()
    validation = (
        token_refresh.validate_access_token(
            access_token,
            proxy.strip() or None,
        )
        if validate
        else {"ok": True, "status": 0}
    )
    if validation.get("status") in (401, 403):
        return {
            "email": email,
            "ok": False,
            "status": "invalid_access_token",
            "error": (
                "新 AT 验证失败: "
                f"HTTP {validation.get('status')}"
            ),
            "source": record.get("source") or "",
        }
    return {
        "email": email,
        "ok": True,
        "status": "success",
        "access_token": access_token,
        "session_token": (
            str(result.get("session_token") or "").strip()
            or str(record.get("session_token") or "").strip()
        ),
        "cookie_header": str(record.get("cookie_header") or ""),
        "method": result.get("method") or "",
        "at_len": len(access_token),
        "validated": bool(validation.get("ok")),
        "validation_status": int(validation.get("status") or 0),
        "source": record.get("source") or "",
    }


def refresh_external_inputs(
    text: str,
    proxy: str = "",
    workers: int = 4,
    validate: bool = True,
    retries: int = 2,
) -> dict:
    records, parse_errors = parse_external_inputs(text)
    if not records:
        return {
            "ok": False,
            "error": "没有可处理的凭证",
            "parse_errors": parse_errors,
            "results": [],
        }

    used_workers = min(8, max(1, int(workers)), len(records))
    with ThreadPoolExecutor(max_workers=used_workers) as pool:
        results = list(pool.map(
            lambda record: _refresh_one(
                record,
                proxy,
                validate,
                retries,
            ),
            records,
        ))

    success_rows = [row for row in results if row.get("ok")]
    export_text = "\n".join(
        "----".join(filter(None, [
            str(row.get("email") or ""),
            str(row.get("access_token") or ""),
            str(row.get("session_token") or ""),
        ]))
        for row in success_rows
    )
    return {
        "ok": True,
        "total": len(results),
        "success": len(success_rows),
        "failed": len(results) - len(success_rows),
        "workers": used_workers,
        "parse_errors": parse_errors,
        "results": results,
        "text": export_text,
    }
