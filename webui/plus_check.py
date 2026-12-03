"""Read-only ChatGPT Plus eligibility check for standalone tools."""

from __future__ import annotations

import base64
import json
import re
import uuid

from http_client import create_http_session

from .token_refresh import USER_AGENT


ACCOUNTS_URL = (
    "https://chatgpt.com/backend-api/accounts/check/v4-2023-04-27"
)
PLUS_COUPON_URL = (
    "https://chatgpt.com/backend-api/promo_campaign/check_coupon"
)


def _decode_jwt(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _account_id(access_token: str) -> str:
    claims = _decode_jwt(access_token)
    auth = claims.get("https://api.openai.com/auth")
    if not isinstance(auth, dict):
        auth = {}
    return str(
        auth.get("chatgpt_account_id")
        or auth.get("account_id")
        or claims.get("chatgpt_account_id")
        or ""
    ).strip()


def _headers(
    access_token: str,
    cookie_header: str,
    device_id: str,
) -> dict:
    if not device_id and cookie_header:
        match = re.search(
            r"(?:^|;\s*)oai-did=([^;]+)",
            cookie_header,
            re.IGNORECASE,
        )
        if match:
            device_id = match.group(1).strip()
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        "Origin": "https://chatgpt.com",
        "Referer": "https://chatgpt.com/",
        "Accept-Language": "en-US,en;q=0.9",
        "OAI-Device-Id": device_id or str(uuid.uuid4()),
    }
    account_id = _account_id(access_token)
    if account_id:
        headers["ChatGPT-Account-ID"] = account_id
    if cookie_header:
        headers["Cookie"] = cookie_header
    return headers


def _classify_accounts(payload: dict) -> dict:
    accounts = payload.get("accounts")
    if not isinstance(accounts, dict):
        return {"status": "unknown", "label": "账户数据异常"}
    active_plus = False
    for info in accounts.values():
        if not isinstance(info, dict):
            continue
        account = info.get("account")
        if not isinstance(account, dict):
            account = {}
        if account.get("is_deactivated") is True:
            continue
        entitlement = info.get("entitlement")
        if not isinstance(entitlement, dict):
            entitlement = {}
        plan = str(account.get("plan_type") or "free").lower()
        if (
            plan in {"plus", "pro"}
            or entitlement.get("has_active_subscription") is True
        ):
            active_plus = True
    if active_plus:
        return {"status": "plus_active", "label": "Plus已生效"}

    usable = [
        info
        for info in accounts.values()
        if isinstance(info, dict)
        and not (
            isinstance(info.get("account"), dict)
            and info["account"].get("is_deactivated") is True
        )
    ]
    if not usable:
        return {"status": "banned", "label": "封号"}
    return {"status": "free", "label": "Free"}


def check_plus_eligibility(
    access_token: str,
    *,
    proxy: str = "",
    cookie_header: str = "",
    device_id: str = "",
) -> dict:
    """Use the same read-only endpoints as the WebUI Plus checker."""
    token = str(access_token or "").strip()
    if not token:
        return {"status": "no_at", "label": "无AT", "plus": False}
    session = create_http_session(
        proxy=proxy.strip() or None,
        impersonate="chrome110",
    )
    try:
        headers = _headers(token, cookie_header, device_id)
        response = session.get(ACCOUNTS_URL, headers=headers, timeout=20)
        if response.status_code in (401, 403):
            return {
                "status": "token_invalid",
                "label": "凭证失效",
                "plus": False,
                "http_status": response.status_code,
                "body": (response.text or "")[:240],
            }
        if response.status_code != 200:
            return {
                "status": "error",
                "label": f"HTTP {response.status_code}",
                "plus": False,
            }
        try:
            payload = response.json()
        except Exception:
            return {
                "status": "error",
                "label": "响应不是 JSON",
                "plus": False,
            }
        base = _classify_accounts(payload)
        if base["status"] == "plus_active":
            return {**base, "plus": True}
        if base["status"] == "banned":
            return {**base, "plus": False}

        coupon = session.get(
            PLUS_COUPON_URL,
            headers=headers,
            params={
                "coupon": "plus-1-month-free",
                "is_coupon_from_query_param": "true",
            },
            timeout=20,
        )
        if coupon.status_code != 200:
            return {
                "status": "unknown",
                "label": f"Plus资格检测失败 HTTP {coupon.status_code}",
                "plus": False,
                "trial_hint": base["status"] == "plus_eligible",
            }
        try:
            coupon_data = coupon.json()
        except Exception:
            coupon_data = {}
        state = str(
            coupon_data.get("state")
            or coupon_data.get("status")
            or ""
        ).lower()
        redemption = coupon_data.get("redemption")
        redeemed = (
            isinstance(redemption, dict)
            and redemption.get("redeemed") is True
        )
        if state == "eligible" and not redeemed:
            return {
                "status": "plus_eligible",
                "label": "可领Plus试用",
                "plus": True,
                "coupon_state": state,
                "trial_hint": True,
            }
        if state in {"not_eligible", "ineligible"} or redeemed:
            return {
                "status": "free",
                "label": "Free",
                "plus": False,
                "coupon_state": state,
            }
        return {
            "status": "unknown",
            "label": "Plus资格状态未知",
            "plus": False,
            "coupon_state": state,
        }
    except Exception as exc:
        return {
            "status": "error",
            "label": f"Plus网络失败: {type(exc).__name__}",
            "plus": False,
        }
    finally:
        try:
            session.close()
        except Exception:
            pass
