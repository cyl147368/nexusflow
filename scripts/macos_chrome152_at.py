#!/usr/bin/env python3
"""Collect a ChatGPT session from real macOS Chrome and exchange it for an AT.

The login browser is started normally, without Playwright or CDP. After the
user finishes sign-in, the isolated profile is reopened headlessly only to read
its cookies. The HTTP session endpoint is then called outside the browser.
"""

from __future__ import annotations

import argparse
import os
import platform
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from webui import external_tokens, token_refresh  # noqa: E402


DEFAULT_CHROME = Path(
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
)


def _chrome_version(chrome: Path) -> str:
    output = subprocess.check_output(
        [str(chrome), "--version"],
        text=True,
        stderr=subprocess.STDOUT,
        timeout=15,
    ).strip()
    return output


def _terminate_process_group(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=15)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    process.wait(timeout=10)


def _clear_profile_locks(profile: Path) -> None:
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        path = profile / name
        if path.is_symlink() or path.exists():
            path.unlink(missing_ok=True)


def _capture_cookie_header(profile: Path, chrome: Path) -> str:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile),
            executable_path=str(chrome),
            headless=True,
            args=[
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
            ],
        )
        try:
            # This phase only reads the local profile. It never talks to
            # ChatGPT or an identity provider.
            context.route("**/*", lambda route: route.abort())
            cookies = context.cookies(["https://chatgpt.com/"])
        finally:
            context.close()

    return "; ".join(
        f"{cookie['name']}={cookie['value']}"
        for cookie in cookies
        if cookie.get("domain", "").endswith("chatgpt.com")
    )


def _upsert_output(
    output: Path,
    email: str,
    access_token: str,
    session_token: str,
) -> None:
    lines = []
    if output.exists():
        lines = output.read_text(encoding="utf-8").splitlines()
    prefix = email.lower() + "----"
    lines = [line for line in lines if not line.lower().startswith(prefix)]
    lines.append(
        "----".join(filter(None, [
            email,
            access_token,
            session_token,
        ]))
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        output.chmod(0o600)
    except OSError:
        pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Use a real macOS Chrome login, capture its ChatGPT session, "
            "then refresh and validate an access token by protocol."
        )
    )
    parser.add_argument("--email", required=True, help="ChatGPT account email")
    parser.add_argument(
        "--chrome",
        default=str(DEFAULT_CHROME),
        help="Google Chrome executable path",
    )
    parser.add_argument(
        "--chrome-major",
        type=int,
        default=152,
        help="Required Chrome major version (default: 152)",
    )
    parser.add_argument(
        "--output",
        default="mac_chrome152_at.txt",
        help="Output file; one email----AT----ST line per account",
    )
    parser.add_argument("--proxy", default="", help="Optional HTTP/SOCKS proxy")
    parser.add_argument(
        "--keep-profile",
        action="store_true",
        help="Keep the temporary Chrome profile for troubleshooting",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if platform.system() != "Darwin":
        print("此脚本只能在 macOS 上运行。", file=sys.stderr)
        return 2

    chrome = Path(args.chrome).expanduser().resolve()
    if not chrome.is_file():
        print(f"找不到 Chrome: {chrome}", file=sys.stderr)
        return 2
    version = _chrome_version(chrome)
    match = re.search(r"(\d+)\.", version)
    major = int(match.group(1)) if match else 0
    if major != args.chrome_major:
        print(
            f"需要 Chrome {args.chrome_major}，当前为 {version}",
            file=sys.stderr,
        )
        return 2

    email = args.email.strip().lower()
    profile = Path(tempfile.mkdtemp(prefix="nexusflow-chrome152-"))
    process = None
    keep_profile = args.keep_profile
    try:
        print(f"Chrome: {version}")
        print(f"独立临时 Profile: {profile}")
        print("请在打开的 Chrome 中完成 ChatGPT 登录；不要关闭窗口。")
        process = subprocess.Popen(
            [
                str(chrome),
                f"--user-data-dir={profile}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-sync",
                "--disable-extensions",
                "https://chatgpt.com/",
            ],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        input(
            "确认页面已进入 ChatGPT 且账号登录成功后，按 Enter 继续："
        )
        _terminate_process_group(process)
        process = None
        time.sleep(2)
        _clear_profile_locks(profile)

        cookie_header = _capture_cookie_header(profile, chrome)
        session_token = external_tokens._session_token_from_cookie_header(
            cookie_header
        )
        if not cookie_header or not session_token:
            print(
                "没有读到 ChatGPT Session Cookie；登录可能未完成。",
                file=sys.stderr,
            )
            return 3

        result = token_refresh.refresh_with_cookie_header(
            cookie_header,
            args.proxy.strip() or None,
        )
        if not result.get("ok"):
            print(
                f"换取 AT 失败: {result.get('error') or 'unknown'}",
                file=sys.stderr,
            )
            return 4

        access_token = str(result.get("access_token") or "").strip()
        refreshed_session = (
            str(result.get("session_token") or "").strip()
            or session_token
        )
        validation = token_refresh.validate_access_token(
            access_token,
            args.proxy.strip() or None,
        )
        if validation.get("status") in (401, 403):
            print(
                "新 AT 验证失败: "
                f"HTTP {validation.get('status')}",
                file=sys.stderr,
            )
            return 5

        output = Path(args.output).expanduser().resolve()
        _upsert_output(output, email, access_token, refreshed_session)
        print(
            f"成功: email={email} "
            f"AT长度={len(access_token)} "
            f"验证HTTP={validation.get('status') or 0}"
        )
        print(f"已写入: {output}")
        return 0
    finally:
        if process is not None:
            _terminate_process_group(process)
        if not keep_profile and profile.exists():
            import shutil

            shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
