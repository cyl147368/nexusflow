#!/usr/bin/env python3
"""Batch-login ChatGPT accounts with real macOS Chrome 152.

Input format (the same account export used by the WebUI):
  email----password----totp_secret----relay_url

The script automatically enters email, password, TOTP and email OTP. It writes
one successful account per line:
  email----access_token----session_token
"""

from __future__ import annotations

import argparse
import logging
import os
import platform
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from auth_flow import AuthFlow, _totp_now  # noqa: E402
from browser_fallback import BrowserFallback  # noqa: E402
from config import Config  # noqa: E402
from mail_providers.icloud_relay import ICloudRelayProvider  # noqa: E402
from webui import external_tokens, plus_check, token_refresh  # noqa: E402


MAC_CHROME_152_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/152.0.0.0 Safari/537.36"
)

logger = logging.getLogger("macos_batch_login")


@dataclass(frozen=True)
class AccountInput:
    email: str
    password: str = ""
    totp_secret: str = ""
    relay_url: str = ""

    @property
    def key(self) -> str:
        return self.email.strip().lower()


def parse_accounts(path: Path) -> tuple[list[AccountInput], list[str]]:
    rows: list[AccountInput] = []
    errors: list[str] = []
    seen = set()
    for line_number, raw_line in enumerate(
        path.read_text(encoding="utf-8").splitlines(),
        1,
    ):
        line = raw_line.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("----")]
        if len(parts) == 3:
            parts.append("")
        if len(parts) < 2:
            errors.append(f"第 {line_number} 行至少需要 email----password")
            continue
        email = parts[0].strip().lower()
        if "@" not in email:
            errors.append(f"第 {line_number} 行邮箱格式无效")
            continue
        if email in seen:
            continue
        seen.add(email)
        rows.append(AccountInput(
            email=email,
            password=parts[1].strip(),
            totp_secret=parts[2].strip() if len(parts) >= 3 else "",
            relay_url=parts[3].strip() if len(parts) >= 4 else "",
        ))
    return rows, errors


def chrome_version(chrome: Path) -> str:
    return subprocess.check_output(
        [str(chrome), "--version"],
        text=True,
        stderr=subprocess.STDOUT,
        timeout=15,
    ).strip()


def chrome_candidates(home: Path | None = None) -> list[Path]:
    home = home or Path.home()
    return [
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        Path(
            "/Applications/Google Chrome for Testing.app/Contents/MacOS/"
            "Google Chrome for Testing"
        ),
        home / (
            "Applications/Google Chrome for Testing.app/Contents/MacOS/"
            "Google Chrome for Testing"
        ),
        home / (
            "Downloads/chrome-mac-arm64/Google Chrome for Testing.app/"
            "Contents/MacOS/Google Chrome for Testing"
        ),
        home / (
            "Downloads/chrome-mac-x64/Google Chrome for Testing.app/"
            "Contents/MacOS/Google Chrome for Testing"
        ),
        home / (
            "Downloads/Google Chrome for Testing.app/Contents/MacOS/"
            "Google Chrome for Testing"
        ),
    ]


def find_chrome(major: int, explicit: str = "") -> tuple[Path, str]:
    candidates = (
        [Path(explicit).expanduser().resolve()]
        if explicit
        else chrome_candidates()
    )
    found = []
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            version = chrome_version(candidate)
        except Exception:
            continue
        found.append((candidate, version))
        match = re.search(r"(\d+)\.", version)
        if match and int(match.group(1)) == major:
            return candidate, version
    if found:
        versions = ", ".join(
            f"{path} ({version})"
            for path, version in found
        )
        raise RuntimeError(
            f"没有找到 Chrome {major}；检测到: {versions}"
        )
    raise RuntimeError(
        f"没有找到 Chrome {major}。请下载 Chrome for Testing 152 "
        "并解压到 Downloads，或使用 --chrome 指定可执行文件。"
    )


def make_mail_provider(account: AccountInput, timeout: int):
    if not account.relay_url:
        return None
    provider = ICloudRelayProvider(
        email=account.email,
        relay_url=account.relay_url,
        timeout=timeout,
    )
    provider.set_otp_mode("login")
    return provider


def make_flow(account: AccountInput, proxy: str, otp_timeout: int) -> AuthFlow:
    cfg = Config()
    cfg.proxy = proxy.strip() or None
    return AuthFlow(
        cfg,
        env_overrides={
            "WEBUI_ALLOW_LOGIN": "1",
            "OTP_MAX_DELIVERIES": "2",
            "OTP_TIMEOUT": str(max(60, otp_timeout)),
            "SKIP_OAUTH_TOKEN_EXCHANGE": "1",
            "OAUTH_CODEX_RT_EXCHANGE": "0",
            "OAUTH_CODEX_RT_BEFORE_CALLBACK": "0",
        },
        account_callback=lambda _email: {
            "password": account.password,
            "totp_secret": account.totp_secret,
        },
    )


def _cookie_header(cookies: list[dict]) -> str:
    return "; ".join(
        f"{cookie.get('name')}={cookie.get('value')}"
        for cookie in cookies
        if cookie.get("name")
        and cookie.get("value")
        and "chatgpt.com" in str(cookie.get("domain") or "")
    )


def _exchange_browser_session(result, proxy: str) -> dict:
    cookie_header = _cookie_header(result.cookies)
    session_token = external_tokens._session_token_from_cookie_header(
        cookie_header
    )
    if not session_token:
        return {
            "ok": False,
            "error": f"浏览器登录未拿到 Session，页面={result.final_url}",
            "stage": result.stage,
        }
    exchange = token_refresh.refresh_with_cookie_header(
        cookie_header,
        proxy.strip() or None,
    )
    if exchange.get("ok"):
        exchange["session_token"] = (
            str(exchange.get("session_token") or "").strip()
            or session_token
        )
        exchange["cookie_header"] = cookie_header
        return exchange
    if result.access_token:
        validation = token_refresh.validate_access_token(
            result.access_token,
            proxy.strip() or None,
        )
        if validation.get("ok"):
            return {
                "ok": True,
                "access_token": result.access_token,
                "session_token": session_token,
                "cookie_header": cookie_header,
                "method": "mac_chrome_152_browser",
            }
    return exchange


def login_with_macos_chrome(
    account: AccountInput,
    chrome: Path,
    proxy: str,
    otp_timeout: int,
    browser_timeout: float,
) -> dict:
    mail = make_mail_provider(account, otp_timeout)
    flow = make_flow(account, proxy, otp_timeout)
    if not flow.warmup():
        return {"ok": False, "error": "warmup 未取得 chatgpt.com Cookie"}
    csrf = flow.get_csrf_token()
    auth_url = flow.get_auth_url(csrf, email=account.email)
    started_at = time.time() - 2

    def otp_provider() -> str:
        if mail is None:
            raise RuntimeError("账号没有取件 URL，无法获取邮箱验证码")
        return str(mail.wait_for_otp(
            account.email,
            timeout=max(60, otp_timeout),
            issued_after=started_at,
        ) or "")

    browser = BrowserFallback(
        proxy=proxy,
        enabled=True,
        driver="playwright",
        headless=False,
        timeout=max(60.0, float(browser_timeout)),
        user_agent=MAC_CHROME_152_UA,
        locale="en-US",
        screen="1440x900",
        executable_path=str(chrome),
    )
    result = browser.bootstrap(
        auth_url,
        account.email,
        account.password,
        cookies=flow._export_protocol_cookies(
            include_auth_state=False,
        ),
        otp_provider=otp_provider if mail is not None else None,
        totp_provider=(
            lambda: _totp_now(account.totp_secret)
            if account.totp_secret
            else ""
        ),
        capture_auth=False,
    )
    logger.info(
        "%s Chrome 登录结束: stage=%s url=%s email=%s password=%s otp=%s",
        account.email,
        result.stage,
        result.final_url[:180],
        result.email_submitted,
        True,
        result.access_token != "",
    )
    exchanged = _exchange_browser_session(result, proxy)
    if exchanged.get("ok"):
        exchanged["method"] = "mac_chrome_152_browser"
    return exchanged


def login_with_protocol_fallback(
    account: AccountInput,
    proxy: str,
    otp_timeout: int,
) -> dict:
    mail = make_mail_provider(account, otp_timeout)
    if mail is None:
        return {
            "ok": False,
            "error": "账号没有取件 URL，无法走协议兜底",
        }
    flow = make_flow(account, proxy, otp_timeout)
    try:
        result = flow.run_protocol_login(
            mail,
            account.email,
            password=account.password,
            force_email_otp=not bool(account.password),
        ).to_dict()
    except Exception as exc:
        return {
            "ok": False,
            "error": f"协议兜底失败: {type(exc).__name__}: {exc}",
        }
    access_token = str(result.get("access_token") or "").strip()
    session_token = str(result.get("session_token") or "").strip()
    if not access_token or not session_token:
        return {
            "ok": False,
            "error": "协议兜底完成但缺少 AT 或 ST",
        }
    validation = token_refresh.validate_access_token(
        access_token,
        proxy.strip() or None,
    )
    if validation.get("status") in (401, 403):
        return {
            "ok": False,
            "error": (
                "协议兜底 AT 验证失败: "
                f"HTTP {validation.get('status')}"
            ),
        }
    return {
        "ok": True,
        "access_token": access_token,
        "session_token": session_token,
        "cookie_header": str(result.get("cookie_header") or ""),
        "method": "protocol_fallback",
    }


def load_successful(output: Path) -> dict[str, tuple[str, str]]:
    rows: dict[str, tuple[str, str]] = {}
    if not output.exists():
        return rows
    for raw_line in output.read_text(encoding="utf-8").splitlines():
        parts = raw_line.split("----")
        if len(parts) < 2 or "@" not in parts[0] or len(parts[1]) < 20:
            continue
        rows[parts[0].strip().lower()] = (
            parts[1].strip(),
            parts[2].strip() if len(parts) >= 3 else "",
        )
    return rows


def load_results(
    path: Path,
) -> dict[str, tuple[str, str, str, str]]:
    rows: dict[str, tuple[str, str, str, str]] = {}
    if not path.exists():
        return rows
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        parts = [part.strip() for part in raw_line.split("----")]
        if len(parts) < 3 or "@" not in parts[0]:
            continue
        rows[parts[0].lower()] = (
            parts[1],
            parts[2],
            parts[3] if len(parts) >= 4 else "",
            parts[4] if len(parts) >= 5 else "",
        )
    return rows


def write_success(
    output: Path,
    successes: dict[str, tuple[str, str]],
) -> None:
    lines = [
        "----".join(filter(None, [email, access_token, session_token]))
        for email, (access_token, session_token) in successes.items()
    ]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    try:
        output.chmod(0o600)
    except OSError:
        pass


def write_results(
    output: Path,
    results: dict[str, tuple[str, str, str, str]],
) -> None:
    lines = [
        "----".join([
            email,
            status,
            label,
            access_token,
            session_token,
        ])
        for email, (status, label, access_token, session_token)
        in results.items()
    ]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    try:
        output.chmod(0o600)
    except OSError:
        pass


def write_plus(
    output: Path,
    results: dict[str, tuple[str, str, str, str]],
) -> None:
    plus_statuses = {"plus_eligible", "plus_active"}
    lines = [
        "----".join([email, status, label, access_token, session_token])
        for email, (status, label, access_token, session_token)
        in results.items()
        if status in plus_statuses
    ]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    try:
        output.chmod(0o600)
    except OSError:
        pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="批量使用真实 macOS Chrome 152 登录并导出 AT/ST"
    )
    parser.add_argument(
        "--accounts",
        required=True,
        help="账号文件：email----password----2FA----取件url",
    )
    parser.add_argument(
        "--output",
        default="mac_chrome152_at.txt",
        help="成功结果：email----AT----ST",
    )
    parser.add_argument(
        "--failed-output",
        default="mac_chrome152_failed.txt",
        help="失败邮箱列表，便于复查",
    )
    parser.add_argument(
        "--plus-output",
        default="mac_chrome152_plus.txt",
        help="只含可领/已生效 Plus 的账号",
    )
    parser.add_argument(
        "--results-output",
        default="mac_chrome152_results.txt",
        help="登录和 Plus 检测明细",
    )
    parser.add_argument(
        "--check-plus",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="登录后自动检测 Plus 资格",
    )
    parser.add_argument(
        "--chrome",
        default="",
        help="Chrome 可执行文件；留空自动扫描系统中的 Chrome 152",
    )
    parser.add_argument(
        "--chrome-major",
        type=int,
        default=152,
        help="要求的 Chrome 主版本，默认 152",
    )
    parser.add_argument("--proxy", default="", help="可选代理")
    parser.add_argument(
        "--otp-timeout",
        type=int,
        default=180,
        help="单个账号等待邮箱验证码秒数",
    )
    parser.add_argument(
        "--browser-timeout",
        type=float,
        default=240,
        help="单个账号浏览器登录超时",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=5,
        help="账号之间等待秒数",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="本次最多处理多少个，0 表示全部",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="已成功账号也重新登录",
    )
    parser.add_argument(
        "--protocol-fallback",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Chrome 失败后允许现有协议流程兜底",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if platform.system() != "Darwin":
        print("此批量浏览器登录只能在 macOS 运行。", file=sys.stderr)
        return 2

    try:
        chrome, version = find_chrome(
            args.chrome_major,
            args.chrome,
        )
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    accounts_path = Path(args.accounts).expanduser().resolve()
    accounts, parse_errors = parse_accounts(accounts_path)
    for error in parse_errors:
        print(error, file=sys.stderr)
    if not accounts:
        print("账号文件里没有可处理记录。", file=sys.stderr)
        return 2

    output = Path(args.output).expanduser().resolve()
    failed_output = Path(args.failed_output).expanduser().resolve()
    plus_output = Path(args.plus_output).expanduser().resolve()
    results_output = Path(args.results_output).expanduser().resolve()
    successes = {} if args.force else load_successful(output)
    result_rows = {} if args.force else load_results(results_output)
    for email, (access_token, session_token) in successes.items():
        result_rows.setdefault(
            email,
            ("login_only", "已登录", access_token, session_token),
        )

    if args.check_plus:
        definitive = {
            "plus_eligible",
            "plus_active",
            "free",
            "banned",
        }
        for email, (access_token, session_token) in successes.items():
            current = result_rows.get(email)
            if current and current[0] in definitive:
                continue
            info = plus_check.check_plus_eligibility(
                access_token,
                proxy=args.proxy,
                cookie_header="",
            )
            result_rows[email] = (
                str(info.get("status") or "unknown"),
                str(info.get("label") or "Plus状态未知"),
                access_token,
                session_token,
            )
        write_results(results_output, result_rows)
        write_plus(plus_output, result_rows)

    pending = [
        account
        for account in accounts
        if args.force or account.email not in successes
    ]
    if args.limit > 0:
        pending = pending[:args.limit]

    print(
        f"Chrome: {version}\n"
        f"账号: {len(accounts)}，待处理: {len(pending)}，"
        f"已有成功: {len(successes)}"
    )
    failed: list[tuple[str, str]] = []
    for index, account in enumerate(pending, 1):
        print(f"[{index}/{len(pending)}] 登录 {account.email}", flush=True)
        result = {}
        try:
            result = login_with_macos_chrome(
                account,
                chrome,
                args.proxy,
                args.otp_timeout,
                args.browser_timeout,
            )
        except Exception as exc:
            result = {
                "ok": False,
                "error": f"Chrome 登录异常: {type(exc).__name__}: {exc}",
            }
            logger.warning("%s %s", account.email, result["error"])

        if not result.get("ok") and args.protocol_fallback:
            print(f"[{index}/{len(pending)}] Chrome 未成功，走协议兜底", flush=True)
            try:
                result = login_with_protocol_fallback(
                    account,
                    args.proxy,
                    args.otp_timeout,
                )
            except Exception as exc:
                result = {
                    "ok": False,
                    "error": f"协议兜底异常: {type(exc).__name__}: {exc}",
                }

        if result.get("ok"):
            access_token = str(result.get("access_token") or "").strip()
            session_token = str(result.get("session_token") or "").strip()
            successes[account.email] = (access_token, session_token)
            plus_info = {"status": "unchecked", "label": "未检测Plus"}
            if args.check_plus:
                plus_info = plus_check.check_plus_eligibility(
                    access_token,
                    proxy=args.proxy,
                    cookie_header=str(
                        result.get("cookie_header") or ""
                    ),
                )
            result_rows[account.email] = (
                str(plus_info.get("status") or "unknown"),
                str(plus_info.get("label") or "Plus状态未知"),
                access_token,
                session_token,
            )
            write_success(output, successes)
            write_results(results_output, result_rows)
            write_plus(plus_output, result_rows)
            print(
                f"成功 {account.email} method={result.get('method')} "
                f"AT={len(access_token)} ST={len(session_token)} "
                f"Plus={plus_info.get('label')}",
                flush=True,
            )
        else:
            error = str(result.get("error") or "未知失败")
            failed.append((account.email, error))
            print(f"失败 {account.email}: {error}", flush=True)

        if index < len(pending) and args.delay > 0:
            time.sleep(max(0, args.delay))

    failed_output.parent.mkdir(parents=True, exist_ok=True)
    failed_output.write_text(
        "\n".join(email for email, _error in failed) + (
            "\n" if failed else ""
        ),
        encoding="utf-8",
    )
    write_results(results_output, result_rows)
    write_plus(plus_output, result_rows)
    plus_count = sum(
        1
        for status, _label, _at, _st in result_rows.values()
        if status in {"plus_eligible", "plus_active"}
    )
    print(
        f"完成：成功 {len(pending) - len(failed)}，失败 {len(failed)}；"
        f"Plus {plus_count}；结果 {output}"
    )
    print(f"Plus 列表: {plus_output}")
    print(f"检测明细: {results_output}")
    for email, error in failed:
        print(f"FAILED {email}: {error}")
    return 0 if not failed else 1


if __name__ == "__main__":
    logging.basicConfig(
        level=os.getenv("NEXUSFLOW_LOG_LEVEL", "INFO"),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    raise SystemExit(main())
