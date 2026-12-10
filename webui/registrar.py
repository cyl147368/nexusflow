"""注册 worker：调 auth_flow.run_register，并把日志/状态实时推到队列。

每个注册任务跑在独立线程；通过 `RunLogger` 把 `logging` 记录 + tail 状态推
到队列，前端用 SSE 实时收日志。
"""
from __future__ import annotations

import logging
import os
import queue
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]  # gpt-outlook-register/
sys.path.insert(0, str(ROOT))

from config import Config  # noqa: E402
from auth_flow import AuthFlow  # noqa: E402
from mail_providers import (  # noqa: E402
    MailProviderError,
    create_mail_provider,
    get_provider_class,
)
from sms_provider import PhoneCallbackController  # noqa: E402

from . import db  # noqa: E402

# run_id -> queue of log strings; sentinel = None 表示流结束
_run_queues: dict[str, queue.Queue] = {}
_recovery_active: dict[str, str] = {}
_recovery_batch_active: set[str] = set()
_lock = threading.Lock()

# 当前线程正在跑哪个 run。
# ⚠️ 为什么需要这个：QueueLogHandler 是挂在 **root logger** 上的，而 root logger
#    是进程全局的。auto_loop 并发时 N 个 run 各挂一个 handler，每条日志会被
#    广播进**所有** run 的文件和 SSE 流 —— 实测 2026-08-04 三 worker 并发，
#    一个号的记录同时出现在 3 个 .log 里，WebUI 上三个号的日志搅在一起，
#    而 "[4/10] 获取 Sentinel Token..." 这类行不带邮箱，根本分不清是谁的。
#
#    注册链路（auth_flow / mail_providers / sentinel）内部不开任何线程，
#    一个 run 的日志全在自己那条线程上产生，所以线程绑定就能干净切开。
_current_run = threading.local()

LOG_DIR = Path(os.getenv("NEXUSFLOW_LOG_DIR", Path(__file__).resolve().parent / "logs"))
LOG_DIR.mkdir(parents=True, exist_ok=True)


class QueueLogHandler(logging.Handler):
    """把 logging 记录扔进 run queue + 写 log 文件。

    只收**本 run 线程**产生的日志，见 emit 里的过滤。
    """

    def __init__(self, run_id: str, log_file: Path):
        super().__init__()
        self.run_id = run_id
        self._fh = open(log_file, "a", encoding="utf-8")
        self.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%H:%M:%S",
        ))

    def emit(self, record: logging.LogRecord):
        try:
            # emit 是在**打日志的那条线程**里同步跑的，所以这里读到的就是
            # 日志产生者的 run_id。别人 run 的日志直接丢掉。
            rid = getattr(_current_run, "run_id", None)
            if rid is not None and rid != self.run_id:
                return
            # rid is None = 不属于任何 run（webui 请求线程、启动期日志等）。
            # 这类照旧广播给所有 handler —— 宁可多收也不能丢，日志文件
            # 开头那句 "webui: [run] xxx -> email@..." 就是这么来的。
            msg = self.format(record)
            self._fh.write(msg + "\n")
            self._fh.flush()
            q = _run_queues.get(self.run_id)
            if q is not None:
                q.put(msg)
        except Exception:
            pass

    def close(self):
        try:
            self._fh.close()
        except Exception:
            pass
        super().close()


def _emit_status(run_id: str, kind: str, payload: dict | str = ""):
    """前端约定：以 `__EVENT__:` 开头的行被解析成 JSON 状态事件。"""
    import json as _json
    q = _run_queues.get(run_id)
    if q is None:
        return
    body = payload if isinstance(payload, dict) else {"message": str(payload)}
    body["kind"] = kind
    q.put("__EVENT__:" + _json.dumps(body, ensure_ascii=False))


# 网络/环境层错误特征：命中任一就把号放回 available（号本身没问题，是环境炸了）
_NETWORK_ERROR_PATTERNS = [
    "tls", "ssl", "sslerror", "connection", "connect error", "timeout", "timed out",
    "proxy", "socks", "dns", "name resolution", "name or service",
    "cloudflare", "just a moment", "403 forbidden",
    "csrf token 获取失败", "csrf token 失败",
    "/sentinel/req", "sentinel /req", "sentinel quickjs",
    "check_proxy 失败", "网络预检查",
    "curl: (35)", "curl: (28)", "curl: (6)", "curl: (7)",
    "remote disconnected", "connection reset", "connection aborted",
    "max retries exceeded",
    "invalid_state",
]


def classify_error(err: str, mail_source: str = "") -> str:
    """分类错误：'network'（环境/代理问题，号无辜）/ 'account'（号本身有问题）/ 'unknown'。

    mail_source 用来问 provider 要不要豁免某些模式 —— 比如 iCloud 中转号
    本来就是买的老号，"已有账号"是正常流程不是失败（见
    MailProvider.accepts_existing_account）。留空则按最严格的规则判。
    """
    s = (err or "").lower()

    account_patterns = [
        "wrong_email_otp_code", "invalid_grant", "imap xoauth2",
        "outlook imap account unusable", "user is authenticated but not connected",
        "outlook refresh failed", "authentication failed", "authenticate failed",
        "outlook otp timeout", "registration_disallowed",
        "已有账号", "账号被", "refresh_token 失效",
    ]
    if mail_source:
        try:
            exempt = get_provider_class(mail_source).accepts_existing_account
        except MailProviderError:
            exempt = False  # 未知来源 —— 按默认最严格规则走
        # ⚠️ 用 if-in 而不是裸 remove()：上面的模式表将来被人改动/重排后，
        #    remove 抛的 ValueError 会跟 get_provider_class 的错混在同一个
        #    except 里被一起吞掉，豁免静默失效且没人看得出来。
        if exempt and "已有账号" in account_patterns:
            account_patterns.remove("已有账号")

    # 先匹配 account 特征（更具体），避免子串误命中（如 "outlook OTP timeout" 含 "timeout"）
    if any(p in s for p in account_patterns):
        return "account"
    if any(p in s for p in _NETWORK_ERROR_PATTERNS):
        return "network"
    return "unknown"


def _is_rate_limit_error(message: str) -> bool:
    text = (message or "").lower()
    return any(
        marker in text
        for marker in (
            "too many requests",
            "rate_limit_exceeded",
            "http 429",
            "status=429",
        )
    )


def _recovery_retry_kind(message: str) -> str:
    """Return the retry strategy for transient recovery failures."""
    if "password_already_set" in str(message or "").lower():
        # The email/TOTP login already succeeded and saved the available
        # credentials. Repeating OTP only creates more messages and cannot
        # reveal or reset the unknown existing password.
        return ""
    if _is_rate_limit_error(message):
        return "rate_limit"
    if classify_error(message) == "network":
        return "network"
    return ""


def _do_register(
    run_id: str,
    account: dict,
    options: dict,
    log_file: Path,
):
    """实际注册任务。

    options:
        want_access_token: bool
        want_session_token: bool
        want_refresh_token: bool
        proxy: Optional[str]
        otp_timeout: int
        allow_existing_login: bool
        want_password: bool   # 默认 True = 注册时设置密码
        registration_password: str  # 默认 qweasd123456
        want_2fa: bool        # 默认 False = 不绑 TOTP
        browser_fallback: bool
    """
    # 先认领本线程，再挂 handler —— 顺序不能反：中间要是有日志产生，
    # 没打标记的话会被广播到其他并发 run 的日志里去。
    _current_run.run_id = run_id

    handler = QueueLogHandler(run_id, log_file)
    handler.setLevel(logging.INFO)
    root_logger = logging.getLogger()
    root_logger.addHandler(handler)
    # 第一次需要的话提到 INFO 级别
    if root_logger.level > logging.INFO or root_logger.level == 0:
        root_logger.setLevel(logging.INFO)

    email = account["email"]
    workflow_scope = str(options.get("workflow_scope") or "legacy").strip().lower()
    if workflow_scope not in {"integration", "legacy"}:
        workflow_scope = "legacy"
    # 提前读取，避免在 try 块前异常时 except 引用未定义
    mail_source = db.get_setting("mail_source", "outlook")
    # 要不要操作号池（mark_done / mark_failed / release）由 provider 声明的
    # pooled 决定。未知 kind 时保守当池化处理 —— 号池里真有这行的话
    # 至少不会漏掉状态回写，把号永远卡在 in_use。
    try:
        is_pooled = get_provider_class(mail_source).pooled
    except MailProviderError:
        is_pooled = True

    try:
        # 本次注册专属的配置覆盖。
        # ⚠️ 以前是写 os.environ + finally 还原，但 auto_loop 并发跑多个 worker，
        #    os.environ 是**进程全局**的：A 设的 OTP_TIMEOUT/WEBUI_ALLOW_LOGIN 会被
        #    B 读到，B 跑完还原成 A 之前的值，A 后半程就用上别人的配置了。
        #    现在整个 dict 直接传给 AuthFlow，只挂在实例上，谁都污染不到谁。
        env_overrides = {}
        # outlook 接码邮箱常被 OpenAI 走 passwordless_signup 流程（新号收码而非设密码），
        # auth_flow 会误判为"已有账号"分支 → 不设 WEBUI_ALLOW_LOGIN 会 fast-fail。
        # 单号 WebUI 场景下 fast-fail 没意义（批量跑才需要"跳过被识别的号"），故强制 ON。
        env_overrides["WEBUI_ALLOW_LOGIN"] = "1"
        env_overrides["OTP_TIMEOUT"] = str(int(options.get("otp_timeout") or 180))
        # 注册密码默认开启。password 为空时也回落到 qweasd123456，确保新号可密码登录。
        env_overrides["REGISTER_SET_PASSWORD"] = (
            "1" if options.get("want_password", True) else "0"
        )
        env_overrides["REGISTER_REQUIRE_PASSWORD"] = (
            "1" if options.get("want_password", True) else "0"
        )
        env_overrides["REGISTER_PASSWORD"] = str(
            options.get("registration_password") or "qweasd123456"
        ).strip()
        env_overrides["BROWSER_FALLBACK_ENABLED"] = (
            "1" if options.get("browser_fallback", True) else "0"
        )
        # 用户不要 refresh_token → 直接跳过 Codex OAuth（每次都失败浪费 ~10s + 一堆告警）
        if not options.get("want_refresh_token", True):
            env_overrides["SKIP_OAUTH_TOKEN_EXCHANGE"] = "1"
            env_overrides["OAUTH_CODEX_RT_EXCHANGE"] = "0"
            env_overrides["OAUTH_CODEX_RT_BEFORE_CALLBACK"] = "0"
        # PROXY 走 cfg.proxy，无需 env

        cfg = Config()
        cfg.proxy = (options.get("proxy") or "").strip() or None

        # ─ 邮箱来源路由 ─
        # 原来是 if cf_temp / else outlook 的写死分支，加一种邮箱就得回来改。
        # 现在交给注册表工厂：provider 自己从 settings + account 里取需要的字段。
        mail = create_mail_provider(mail_source, db.get_mail_settings(), account)
        logging.getLogger("registrar").info(
            f"[register] 邮箱来源: {mail_source} ({mail.display_name})"
        )

        # ─ 2FA 绑定钩子：插在「拿到 session」和「Codex 授权」之间 ─
        #   主人指定的顺序：注册完 → 绑 2FA → Codex 授权 → 接码。
        #   2FA 必须有 access_token 才能打 mfa/enroll，而 at 只能从 get_auth_session 拿，
        #   所以这是唯一「已有 at 且 Codex 还没跑」的位置（见 auth_flow.py 那处注释）。
        #   钩子里绑成了就把结果存进 _tfa_box，run_register 返回后直接取，不再重绑。
        _tfa_box: dict = {}

        def _bind_2fa_hook(_flow, at: str) -> None:
            # ⚠️ 这里**不查密码**。快路径 bind_totp_2fa_inline 只拿 access_token 打
            #    mfa_info / enroll / activate，全程不碰密码（two_factor.py:153）。
            #    以前拿 flow.result.password 当门禁，把**重跑的老号全挡在门外**：
            #    老号被 OpenAI 认成已有账号 → 本轮不走 register_password →
            #    内存里密码是空的（真密码在库里，靠下面那段回读补），于是 at 明明齐活
            #    也绑不上（实测一个重跑的老号：at 长度 1762 齐活，却被跳过）。
            from .two_factor import bind_totp_2fa_inline
            info = bind_totp_2fa_inline(_flow, at)
            if info and info.get("secret"):
                _tfa_box.update(info)
                # ★ 一拿到 secret 立刻落盘，别等后面 Codex 授权 + 接码那几分钟。
                #   接码太久用户一关进程，_tfa_box 内存里的 secret 就永久没了，
                #   而 secret 一次性下发、服务端取不回（跟 _save_password_early 同理）。
                #   ⚠️ 必须用【真正的注册邮箱】flow.result.email，绝不能用外层 email：
                #      非池化 provider（CF 等）外层 email 是占位符
                #      xxx_placeholder_N@placeholder.local，用它落盘会跟后面 save_registered
                #      的真实邮箱对不上 —— 库里凭空多出一条占位垃圾行（两行）。
                #      run_register 一开头就设了 result.email（auth_flow.py:3102），
                #      走到这个钩子时它必然已是真实邮箱；取不到再退回外层 email 兜底。
                #   这里绝不能拖垮注册，包一层 try：落盘失败也还有 _tfa_box 兜着。
                try:
                    real_email = getattr(getattr(_flow, "result", None), "email", "") or email
                    db.save_totp_early(
                        real_email,
                        info["secret"],
                        info.get("factor_id", ""),
                        workflow_scope=workflow_scope,
                    )
                    logging.getLogger("registrar").info(
                        f"[register] 2FA secret 已早落盘 email={real_email}"
                    )
                except Exception as e:
                    logging.getLogger("registrar").warning(
                        f"[register] 2FA secret 早落盘失败（内存仍保留）: {e}"
                    )

        def _account_callback_for_flow(email: str) -> dict:
            """从数据库加载账号凭证（密码和 totp_secret）供 AuthFlow 登录时使用。

            用于既有账号登录场景：当服务端返回 mfa-challenge 时，AuthFlow 需要
            totp_secret 来计算 6 位动态码完成 2FA 验证。
            """
            try:
                data = db.get_registered(email)
                if data:
                    return {
                        "password": data.get("password", ""),
                        "totp_secret": data.get("totp_secret", ""),
                    }
            except Exception as e:
                logging.getLogger("registrar").warning(f"[register] account_callback 异常: {e}")
            return {}

        flow = AuthFlow(
            cfg,
            sms_callback=_build_sms_callback(run_id),
            env_overrides=env_overrides,
            on_password=lambda address, password: _save_password_early(
                address,
                password,
                workflow_scope,
            ),
            on_session_ready=_bind_2fa_hook if options.get("want_2fa") else None,
            account_callback=_account_callback_for_flow,
        )
        _emit_status(run_id, "phase", {"phase": "starting", "email": email})
        logging.getLogger("registrar").info(f"[register] 开始: {email}")

        partial = False
        d: dict
        try:
            result = flow.run_register(mail)
            d = result.to_dict()
        except RuntimeError as e:
            # 部分凭证也算成功（OTP 验证通过 + create_account 成功 → flow.result 有 token）
            d = flow.result.to_dict()
            need_access = options.get("want_access_token", True)
            need_session = options.get("want_session_token", True)
            need_refresh = options.get("want_refresh_token", True)
            # 用户勾选的凭证全拿到 → 算正常完成（不视为 partial）
            wanted_ok = (
                (not need_access or d.get("access_token"))
                and (not need_session or d.get("session_token"))
                and (not need_refresh or d.get("refresh_token"))
            )
            has_any = bool(
                d.get("access_token") or d.get("refresh_token") or d.get("session_token")
            )
            if wanted_ok and has_any:
                logging.getLogger("registrar").warning(
                    f"[register] 流程末段异常但用户勾选的凭证已齐: {e}"
                )
            elif has_any:
                partial = True
                logging.getLogger("registrar").warning(
                    f"[register] 部分凭证 (缺用户勾选的某项): {e}"
                )
            else:
                raise

        # ─ 用户选项过滤：未勾选的字段从结果里抹掉，DB 只存用户想要的
        full = d
        d = {
            "email": full.get("email", ""),
            "password": full.get("password", ""),
            "workflow_scope": workflow_scope,
            "credential_source": "registration",
            "credential_source_label": "自动注册",
        }
        if options.get("want_access_token", True):
            d["access_token"] = full.get("access_token", "")
        if options.get("want_session_token", True):
            d["session_token"] = full.get("session_token", "")
            d["cookie_header"] = full.get("cookie_header", "")  # 同样是浏览器注入用
        if options.get("want_refresh_token", True):
            d["refresh_token"] = full.get("refresh_token", "")
            d["id_token"] = full.get("id_token", "")

        # ─ 密码回读：必须在 2FA 之前 ─
        # ⚠️ d 是**本轮内存里**的结果，它不一定知道这个号有密码：
        #    重跑一个之前设过密码的邮箱时，OpenAI 会认成已有账号 → passwordless_login
        #    → register_password 根本不执行 → d["password"] 是空的，
        #    但上一轮 save_password_early 存的密码还在库里。
        #    两个下游都要它：① 2FA 慢路径要用密码重走 login 链；
        #    ② 前端 done 事件 `v-if="lastRunResult.password"` 判空会把密码行
        #       连同两个复制按钮一起藏掉，主人会以为密码丢了。
        #    以前这段在 2FA **之后**，于是老号在 2FA 眼里永远"无密码"→ 被跳过。
        #    只在 d 里密码为空时查一次，正常路径零额外开销。
        if not (d.get("password") or "").strip():
            try:
                _saved = db.get_registered(d.get("email") or "")
                _pw = ((_saved or {}).get("password") or "").strip()
                if _pw:
                    d["password"] = _pw
                    logging.getLogger("registrar").info(
                        "[register] 本轮未设密码，沿用库中已存密码（上一轮 register_password 留下的）"
                    )
            except Exception as e:
                logging.getLogger("registrar").warning(f"[register] 回读已存密码失败: {e}")

        # ─ 可选：绑定 TOTP 2FA（仅用户勾选 want_2fa 时才跑） ─
        #   正常情况上面的 on_session_ready 钩子已经在【Codex 授权之前】绑完了，
        #   这里只是兜底：钩子没跑到（run_register 中途抛异常走 partial 分支、
        #   或那时 access_token 还是空）时再补一次。
        #   兜底本身也是先快后慢两条路（见 two_factor.py 模块头）：
        #     快 bind_totp_2fa_inline —— 直接复用刚跑完注册的 flow + access_token，
        #        6.2s 搞定，零 PoW 零邮件（实测 2026-08-08 <测试号>@<自建域>
        #        四个请求全 200，mfa_enabled=true）。
        #     慢 bind_totp_2fa —— 新起 AuthFlow 重走 login 正式链，约 40s + 一次 PoW
        #        + 一封验证码邮件。只在快路径没成时兜底。
        #   失败仅告警、绝不废掉已注册成功的号；secret 一次性下发，成功即随 d 落库+推前端。
        #   ⚠️ 入口条件**不查密码**：快路径只要 access_token。密码只是慢路径
        #      （重走 login 链）的前提，所以判断挪到回落那一步再做。
        if options.get("want_2fa"):
            _emit_status(run_id, "phase", {"phase": "binding_2fa", "email": d.get("email")})
            try:
                from .two_factor import bind_totp_2fa, bind_totp_2fa_inline
                # 钩子（Codex 授权之前那次）已经绑好就直接用，别再打一遍 enroll
                tinfo = dict(_tfa_box) if _tfa_box.get("secret") else None
                if not tinfo:
                    tinfo = bind_totp_2fa_inline(flow, full.get("access_token", ""))
                if not (tinfo and tinfo.get("secret")):
                    # 慢路径要拿密码重登一次，没密码就只能到此为止
                    if (d.get("password") or "").strip():
                        logging.getLogger("registrar").info(
                            "[register] 2FA 快路径未成，回落重走登录链..."
                        )
                        tinfo = bind_totp_2fa(
                            cfg, d.get("email", ""), d.get("password", ""),
                            mail_provider=mail, env_overrides=env_overrides,
                        )
                    else:
                        logging.getLogger("registrar").warning(
                            "[register] 2FA 快路径未成，且该号无密码（库里也没有），"
                            "慢路径走不了，跳过绑定"
                        )
                if tinfo and tinfo.get("secret"):
                    d["totp_secret"] = tinfo["secret"]
                    d["totp_factor_id"] = tinfo.get("factor_id", "")
                    logging.getLogger("registrar").info(
                        f"[register] 2FA 绑定成功 email={d.get('email')}"
                    )
                    _emit_status(run_id, "phase", {"phase": "2fa_bound", "email": d.get("email")})
                else:
                    logging.getLogger("registrar").warning(
                        "[register] 2FA 绑定未成功（账号仍有效，仅未绑 2FA）"
                    )
            except Exception as e:
                logging.getLogger("registrar").warning(
                    f"[register] 2FA 绑定异常（账号仍有效）: {e}"
                )
        # 落库（密码已在 2FA 之前回读补齐，这里 d 里该有的都有了）
        db.save_registered(d)
        # 非池化 provider 的 email 是虚拟占位（xxx_placeholder_N@placeholder.local），
        # 号池里根本没这行，不能去 mark。判据用 provider 的 pooled，不写死 kind。
        if is_pooled:
            db.mark_done(email)

        # ─ 可选：导出到 CPA / SUB2API 面板（仅勾选启用时才执行） ─
        _try_export_to_panels(run_id, d)

        result_summary = {
            "email": d.get("email"),
            "credential_source": d.get("credential_source") or "registration",
            "credential_source_label": (
                d.get("credential_source_label") or "自动注册"
            ),
            # 密码走明文推给前端：token 只给长度是因为太长且必须点按钮复制，
            # 但密码是随机 16 位、用户注册完第一件事就是拿去登录，
            # 藏在「查看凭证」弹窗里等于每次都要多点两下。
            # 这是本机自用工具，SSE 只发给本地浏览器，不外传。
            "password": d.get("password") or "",
            "access_token_len": len(d.get("access_token") or ""),
            "session_token_len": len(d.get("session_token") or ""),
            "refresh_token_len": len(d.get("refresh_token") or ""),
            # 2FA secret 一次性下发、服务端取不回，明文推前端让用户当场导入验证器
            # （理由同密码；本机自用工具，SSE 只发本地浏览器）。未绑则为空串。
            "totp_secret": d.get("totp_secret") or "",
            "partial": partial,
        }
        _emit_status(run_id, "done", result_summary)
        logging.getLogger("registrar").info(
            f"[register] 完成 email={d.get('email')} "
            f"pw={d.get('password') or '(无)'} "
            f"at={result_summary['access_token_len']} "
            f"st={result_summary['session_token_len']} "
            f"rt={result_summary['refresh_token_len']}"
        )
        db.finish_run(run_id, "done")

    except Exception as e:
        err = str(e)
        category = classify_error(err, mail_source)
        logging.getLogger("registrar").error(f"[register] 失败 (category={category}): {err}")
        # ⚠️ 密码是在 register_password 里现生成的，只活在内存里。
        #    走到这里说明 save_registered 没执行过 —— 但 POST user/register 可能**已经成功**，
        #    OpenAI 那边账号连同这个密码已经建好了，只是后续步骤（发码/验证/建账户）挂了。
        #    不打出来的话这个号就成了谁也登不进去的孤儿。这里只写日志不落库，
        #    避免把没有任何 token 的半成品塞进「注册结果」表里。
        try:
            _pw = (flow.result.password or "").strip()
            if _pw:
                logging.getLogger("registrar").error(
                    f"[register] 该号已生成密码，请自行留存: {flow.result.email or email} / {_pw}"
                )
        except Exception:
            pass  # flow 还没建出来（异常发生在 AuthFlow 之前），没密码可救
        if category != "account":
            logging.getLogger("registrar").error(traceback.format_exc())
        # 非池化 provider 没有号池记录，不操作
        if is_pooled:
            if category == "network":
                db.release_unused(email)
                logging.getLogger("registrar").warning(
                    f"[register] {email} 判定为网络/环境错误，号已 release 回 available"
                )
            else:
                db.mark_failed(email, f"[{category}] {err}")
        db.finish_run(run_id, "failed", err, category=category)
        _emit_status(run_id, "error", {"message": err, "category": category})

    finally:
        # env 覆盖现在只挂在 AuthFlow 实例上，随实例一起回收，无需还原。
        # 关闭 handler
        try:
            root_logger.removeHandler(handler)
            handler.close()
        except Exception:
            pass
        q = _run_queues.get(run_id)
        if q is not None:
            q.put(None)  # sentinel: 流结束
        # 线程标记清掉。理论上线程跑完就回收了，但 threading.local 是绑在
        # 线程对象上的，万一以后换成线程池复用线程，残留的 run_id 会让下一个
        # 任务的日志全被投递到上一个 run 的（已关闭的）文件里去。
        _current_run.run_id = None


def _do_recovery(
    run_id: str,
    account: dict,
    options: dict,
    log_file: Path,
) -> None:
    """Run the email-OTP recovery workflow and publish it as a normal run."""
    _current_run.run_id = run_id
    handler = QueueLogHandler(run_id, log_file)
    handler.setLevel(logging.INFO)
    root_logger = logging.getLogger()
    root_logger.addHandler(handler)
    if root_logger.level > logging.INFO or root_logger.level == 0:
        root_logger.setLevel(logging.INFO)

    email = account["email"]
    try:
        from .account_recovery import RecoveryError, recover_account

        payload = recover_account(
            account,
            options,
            log=lambda message: logging.getLogger("recovery").info(message),
            phase=lambda name, data: _emit_status(
                run_id,
                "phase",
                {"phase": name, **(data or {})},
            ),
        )
        db.finish_run(run_id, "done")
        _emit_status(run_id, "done", payload)
        logging.getLogger("recovery").info(
            f"账号找回完成 email={email} 来源=邮箱验证码"
        )
    except Exception as exc:
        payload = dict(getattr(exc, "payload", {}) or {})
        error = str(exc)
        category = classify_error(error, account.get("kind") or "icloud_relay")
        db.finish_run(run_id, "failed", error, category=category)
        _emit_status(
            run_id,
            "error",
            {
                "message": error,
                "category": category,
                "email": email,
                **payload,
            },
        )
        logging.getLogger("recovery").error(
            f"账号找回失败 email={email}: {error}"
        )
    finally:
        try:
            root_logger.removeHandler(handler)
            handler.close()
        except Exception:
            pass
        q = _run_queues.get(run_id)
        if q is not None:
            q.put(None)
        _current_run.run_id = None
        with _lock:
            _recovery_active.pop(email, None)


def fail_orphaned_runs() -> int:
    """Close runs left by a previous process, preserving resumed batch queues."""
    with _lock:
        active_ids = set(_run_queues)
    active_ids.update(
        str(job.get("id") or "").strip()
        for job in db.list_resumable_recovery_batches()
        if str(job.get("id") or "").strip()
    )
    failed = 0
    for row in db.list_runs(1000):
        if row.get("status") != "running":
            continue
        run_id = str(row.get("run_id") or "").strip()
        if not run_id or run_id in active_ids:
            continue
        if db.fail_running_run(
            run_id,
            "服务已重启，旧进程中的任务已终止",
            category="network",
        ):
            failed += 1
    return failed


def _try_export_to_panels(run_id: str, cred: dict) -> None:
    """注册完成后可选地把凭证导出到 CPA / SUB2API 面板。

    - 任一目标的"启用"开关关闭时,该目标跳过(不发请求);两者都未启用时整段 no-op。
    - 任何异常都不抛,只 emit 日志/状态(不影响注册主流程)。
    """
    try:
        cfg = db.get_export_internal_config()
    except Exception as e:
        logging.getLogger("registrar").warning(f"[export] 读取配置失败: {e}")
        return

    cpa_enabled = bool(cfg.get("cpa", {}).get("enabled"))
    sub2api_enabled = bool(cfg.get("sub2api", {}).get("enabled"))
    if not (cpa_enabled or sub2api_enabled):
        return  # 用户没勾选任何目标 → 完全不执行

    from . import exporter  # 懒 import,避免未启用时强依赖

    explog = logging.getLogger("registrar")

    def _log(msg: str, level: str = "info") -> None:
        if level == "error":
            explog.error(f"[export] {msg}")
        elif level == "warn":
            explog.warning(f"[export] {msg}")
        else:
            explog.info(f"[export] {msg}")
        try:
            _emit_status(run_id, "phase", {"phase": "export", "message": msg, "level": level})
        except Exception:
            pass

    def _persist_rotated_codex_rt(fresh: dict) -> None:
        rotated = str(fresh.get("refresh_token") or "").strip()
        if not rotated:
            return
        db.update_registered_tokens(
            cred.get("email", ""),
            cred.get("access_token", ""),
            refresh_token=rotated,
            method="dashboard_export_refresh",
            id_token=str(fresh.get("id_token") or ""),
        )

    try:
        results = exporter.run_exports(
            cred,
            cpa_cfg=cfg.get("cpa") if cpa_enabled else None,
            sub2api_cfg=cfg.get("sub2api") if sub2api_enabled else None,
            log_fn=_log,
            on_refresh=_persist_rotated_codex_rt,
        )
    except Exception as e:
        _log(f"导出整体异常: {e}", "error")
        return

    # 汇总成一个事件给前端
    summary = {}
    if results.get("cpa") is not None:
        summary["cpa"] = {"ok": bool(results["cpa"].get("ok")),
                          "message": results["cpa"].get("message") or results["cpa"].get("error") or ""}
    if results.get("sub2api") is not None:
        summary["sub2api"] = {"ok": bool(results["sub2api"].get("ok")),
                              "message": results["sub2api"].get("message") or results["sub2api"].get("error") or ""}
    try:
        _emit_status(run_id, "phase", {"phase": "export_done", "summary": summary})
    except Exception:
        pass


def _save_password_early(
    email: str,
    password: str,
    workflow_scope: str = "legacy",
) -> None:
    """AuthFlow 的 on_password 回调：密码在 OpenAI 侧一生效就落盘。

    以前密码只在流程**全部**跑通后才随 save_registered 一起入库，
    中间任何一步失败（实测最常见的是 OTP 超时）密码就只剩一行 ERROR 日志兜底 ——
    换台机器、日志轮转、或者干脆没人去翻，号就废了。

    这里存的是"有密码、无凭证"的半成品行，跑通后 save_registered 会用
    同一个 email 主键覆盖补全，不会多出一行对不上的记录。
    """
    log = logging.getLogger("registrar")
    try:
        db.save_password_early(email, password, workflow_scope=workflow_scope)
        log.info(f"[register] 密码已落盘: {email}（凭证待补）")
    except Exception as e:
        # 落盘失败不能影响注册；下面 except 里那行 ERROR 日志仍然是兜底
        log.warning(f"[register] 密码落盘失败，仅剩日志兜底: {e}")


def _build_sms_callback(run_id: str) -> Optional[PhoneCallbackController]:
    """根据 webui 配置创建 SMS 接码 controller。

    未启用接码或未配置 API key 时返回 None，flow 会回退到环境变量路径。
    log_fn 把租号/等码的状态推到 SSE 流，前端可见。
    """
    cfg = db.get_sms_internal_config()
    if not cfg.get("sms_enabled"):
        return None
    api_key = (cfg.get("sms_api_key") or "").strip()
    if not api_key:
        logging.getLogger("registrar").warning("[sms] 已启用接码但未配置 sms_api_key，跳过")
        return None

    smslog = logging.getLogger("registrar")

    def _log(msg: str) -> None:
        # 既写日志、又通过 _emit_status 推 phase 事件给前端
        smslog.info(f"[sms] {msg}")
        try:
            _emit_status(run_id, "phase", {"phase": "sms", "message": msg})
        except Exception:
            pass

    try:
        return PhoneCallbackController(
            provider_key=cfg["sms_provider"],
            config=cfg,
            service=cfg.get("sms_service") or "openai",
            country=cfg.get("sms_country") or "52",
            log_fn=_log,
            auto_select_country=bool(cfg.get("sms_auto_country")),
        )
    except Exception as e:
        smslog.warning(f"[sms] 创建接码 controller 失败: {e}")
        return None


def start_registration(account: dict, options: dict) -> str:
    """启动一次注册任务，返回 run_id。"""
    run_id = uuid.uuid4().hex[:12]
    log_file = LOG_DIR / f"{run_id}.log"
    db.create_run(run_id, account["email"], str(log_file))

    q: queue.Queue = queue.Queue()
    with _lock:
        _run_queues[run_id] = q

    th = threading.Thread(
        target=_do_register,
        args=(run_id, account, options, log_file),
        daemon=True,
        name=f"register-{run_id}",
    )
    th.start()
    return run_id


def start_recovery(account: dict, options: dict) -> str:
    """Start an asynchronous email-OTP recovery run."""
    email = str(account.get("email") or "").strip().lower()
    run_id = uuid.uuid4().hex[:12]
    with _lock:
        current_run = _recovery_active.get(email)
        if current_run:
            raise RuntimeError(f"该邮箱已有找回任务在运行: {current_run}")
        _recovery_active[email] = run_id
    log_file = LOG_DIR / f"{run_id}.log"
    try:
        db.create_run(run_id, account["email"], str(log_file))
    except Exception:
        with _lock:
            _recovery_active.pop(email, None)
        raise

    q: queue.Queue = queue.Queue()
    with _lock:
        _run_queues[run_id] = q

    thread = threading.Thread(
        target=_do_recovery,
        args=(run_id, account, options, log_file),
        daemon=True,
        name=f"recovery-{run_id}",
    )
    thread.start()
    return run_id


def _save_recovery_batch(job: dict) -> None:
    job["updated_at"] = time.time()
    db.save_recovery_batch(job)


def _delete_alias_after_failed_recovery(
    item: dict,
    options: dict,
    result: dict,
) -> dict:
    """Delete an alias only after recovery failed and left no usable credential."""
    if result.get("ok") or not options.get("delete_alias_on_failure"):
        return result
    email = str(item.get("email") or "").strip().lower()
    anonymous_id = str(item.get("anonymous_id") or "").strip()
    if not anonymous_id:
        result["alias_deleted"] = False
        result["alias_delete_error"] = "missing_anonymous_id"
        return result
    stored = db.get_registered(email) or {}
    usable = any(
        str(stored.get(key) or "").strip()
        for key in ("password", "totp_secret", "access_token", "session_token")
    )
    if usable:
        result["alias_deleted"] = False
        result["alias_delete_error"] = "partial_credentials_present"
        return result
    try:
        from .integration import delete_icloud_alias

        delete_icloud_alias(
            str(options.get("icloud_account_id") or ""),
            anonymous_id,
        )
        result["alias_deleted"] = True
        result["alias_delete_error"] = ""
    except Exception as exc:  # noqa: BLE001
        result["alias_deleted"] = False
        result["alias_delete_error"] = str(exc)[:300]
    return result


def _do_recovery_batch(batch_id: str, log_file: Path, job: dict | None = None) -> None:
    """Process a persisted recovery queue in submission order."""
    from .account_recovery import RecoveryError, recover_account

    job = dict(job or db.get_recovery_batch(batch_id) or {})
    items = list(job.get("items") or [])
    results = list(job.get("results") or [])
    options = dict(job.get("options") or {})
    rotate_proxy = bool(options.get("rotate_proxy"))
    proxy_pool = [
        proxy for proxy in db.list_proxy_pool()
        if proxy and "189.24.104.127:1080" not in proxy
    ] if rotate_proxy else []
    _current_run.run_id = batch_id
    handler = QueueLogHandler(batch_id, log_file)
    handler.setLevel(logging.INFO)
    root_logger = logging.getLogger()
    root_logger.addHandler(handler)
    if root_logger.level > logging.INFO or root_logger.level == 0:
        root_logger.setLevel(logging.INFO)

    try:
        next_index = max(0, int(job.get("next_index") or 0))
        while next_index < len(items):
            item = dict(items[next_index] or {})
            email = str(item.get("email") or "").strip().lower()
            if not email:
                next_index += 1
                continue
            job.update(
                status="running",
                next_index=next_index,
                current_email=email,
                message=f"正在处理第 {next_index + 1}/{len(items)} 个邮箱",
            )
            _save_recovery_batch(job)
            _emit_status(
                batch_id,
                "phase",
                {
                    "phase": "batch_item_started",
                    "email": email,
                    "index": next_index + 1,
                    "total": len(items),
                },
            )
            account = dict(db.get_account(email) or {})
            account.update(
                {
                    "email": email,
                    "kind": "icloud_relay",
                    "relay_url": item.get("relay_url") or account.get("relay_url") or "",
                    "totp_secret": (
                        item.get("totp_secret")
                        or account.get("totp_secret")
                        or ""
                    ),
                    "workflow_scope": (
                        account.get("workflow_scope")
                        or options.get("workflow_scope")
                        or "legacy"
                    ),
                }
            )
            item_options = dict(options)
            item_options["relay_url"] = account["relay_url"]
            item_options["workflow_scope"] = account["workflow_scope"]
            retry_counts = dict(job.get("retry_counts") or {})
            retry_index = int(retry_counts.get(email) or 0)
            if proxy_pool:
                item_options["proxy"] = proxy_pool[
                    (next_index + retry_index) % len(proxy_pool)
                ]
                job["current_proxy"] = item_options["proxy"]
            else:
                item_options["proxy"] = str(options.get("proxy") or "")
            try:
                result = recover_account(account, item_options)
                result["ok"] = True
            except Exception as exc:
                result = dict(getattr(exc, "payload", {}) or {})
                result.update(
                    {
                        "ok": False,
                        "email": email,
                        "error": str(exc),
                        "credential_source": "recovery",
                        "credential_source_label": "邮箱验证码找回",
                    }
                )
                logging.getLogger("recovery").error(
                    f"批量找回失败 email={email}: {exc}"
                )
            error_text = str(result.get("error") or "")
            retry_kind = _recovery_retry_kind(error_text)
            if not result.get("ok") and retry_kind:
                retries = int(retry_counts.get(email) or 0)
                if options.get("delete_alias_on_failure"):
                    max_retries = 0
                else:
                    max_retries = 5 if retry_kind == "rate_limit" else 3
                if retries < max_retries:
                    retries += 1
                    retry_counts[email] = retries
                    base_delay = 60 if retry_kind == "rate_limit" else 15
                    cap = 600 if retry_kind == "rate_limit" else 180
                    delay = min(cap, base_delay * (2 ** (retries - 1)))
                    retry_label = "限流" if retry_kind == "rate_limit" else "网络/会话"
                    job.update(
                        retry_counts=retry_counts,
                        status="running",
                        message=(
                            f"{email} 触发{retry_label}错误，{delay} 秒后换代理重试"
                            f"（第 {retries}/{max_retries} 次）"
                        ),
                        next_attempt_at=time.time() + delay,
                    )
                    _save_recovery_batch(job)
                    _emit_status(
                        batch_id,
                        "phase",
                        {
                            "phase": (
                                "batch_rate_limit_wait"
                                if retry_kind == "rate_limit"
                                else "batch_network_retry_wait"
                            ),
                            "email": email,
                            "retry": retries,
                            "delay_seconds": delay,
                            "retry_kind": retry_kind,
                        },
                    )
                    logging.getLogger("recovery").warning(
                        f"批量找回{retry_label}错误，{delay} 秒后换代理重试 "
                        f"email={email}"
                    )
                    for _ in range(delay):
                        time.sleep(1)
                    continue
            result = _delete_alias_after_failed_recovery(
                item,
                options,
                result,
            )
            results.append(result)
            next_index += 1
            job.update(
                results=results,
                next_index=next_index,
                completed_count=len(results),
                success_count=sum(1 for row in results if row.get("ok")),
                failure_count=sum(1 for row in results if not row.get("ok")),
                alias_deleted_count=sum(
                    1 for row in results if row.get("alias_deleted")
                ),
                current_email="",
                next_attempt_at=None,
            )
            _save_recovery_batch(job)
            _emit_status(
                batch_id,
                "phase",
                {
                    "phase": "batch_item_done",
                    "email": email,
                    "ok": bool(result.get("ok")),
                    "index": next_index,
                    "total": len(items),
                },
            )
            cooldown = max(5, int(options.get("cool_down_seconds") or 10))
            if next_index < len(items):
                time.sleep(cooldown)

        failure_count = sum(1 for row in results if not row.get("ok"))
        success_count = sum(1 for row in results if row.get("ok"))
        status = "done" if failure_count == 0 else "partial" if success_count else "failed"
        job.update(
            status=status,
            message=(
                f"批量找回完成：成功 {success_count} / 失败 {failure_count}"
            ),
            finished_at=time.time(),
        )
        _save_recovery_batch(job)
        db.finish_run(
            batch_id,
            "done" if status == "done" else "failed",
            "" if status == "done" else job["message"],
        )
        payload = {
            "email": f"批量找回 {len(items)} 个邮箱",
            "credential_source": "recovery",
            "credential_source_label": "邮箱验证码找回",
            "partial": status != "done",
            "batch_total": len(items),
            "batch_success": success_count,
            "batch_failure": failure_count,
            "batch_results": results,
            "message": job["message"],
            "error": "",
        }
        _emit_status(
            batch_id,
            "done" if status != "failed" else "error",
            (
                payload
                if status != "failed"
                else {**payload, "message": job["message"]}
            ),
        )
    except Exception as exc:
        job.update(
            status="failed",
            message=f"批量找回异常: {exc}",
            finished_at=time.time(),
        )
        _save_recovery_batch(job)
        db.finish_run(batch_id, "failed", str(exc), category="unknown")
        _emit_status(batch_id, "error", {"message": str(exc)})
    finally:
        try:
            root_logger.removeHandler(handler)
            handler.close()
        except Exception:
            pass
        q = _run_queues.get(batch_id)
        if q is not None:
            q.put(None)
        _current_run.run_id = None
        with _lock:
            _recovery_batch_active.discard(batch_id)
            for item in items:
                email = str((item or {}).get("email") or "").strip().lower()
                if email and _recovery_active.get(email) == batch_id:
                    _recovery_active.pop(email, None)


def start_recovery_batch(
    items: list[dict],
    options: dict,
    *,
    batch_id: str = "",
) -> str:
    batch_id = (batch_id or uuid.uuid4().hex[:12]).strip()
    log_file = LOG_DIR / f"{batch_id}.log"
    emails = [
        str(item.get("email") or "").strip().lower()
        for item in items
        if str(item.get("email") or "").strip()
    ]
    with _lock:
        busy = next(
            (email for email in emails if _recovery_active.get(email)),
            "",
        )
        if busy:
            raise RuntimeError(f"邮箱已有找回任务在运行: {busy}")
        for email in emails:
            _recovery_active[email] = batch_id
    job = {
        "id": batch_id,
        "status": "running",
        "items": items,
        "options": options,
        "results": [],
        "next_index": 0,
        "completed_count": 0,
        "success_count": 0,
        "failure_count": 0,
        "log_path": str(log_file),
        "created_at": time.time(),
        "updated_at": time.time(),
    }
    try:
        _save_recovery_batch(job)
        db.create_run(batch_id, f"批量找回 {len(items)} 个邮箱", str(log_file))
        q: queue.Queue = queue.Queue()
        with _lock:
            _run_queues[batch_id] = q
            _recovery_batch_active.add(batch_id)
        thread = threading.Thread(
            target=_do_recovery_batch,
            args=(batch_id, log_file, job),
            daemon=True,
            name=f"recovery-batch-{batch_id}",
        )
        thread.start()
        return batch_id
    except Exception:
        with _lock:
            for email in emails:
                if _recovery_active.get(email) == batch_id:
                    _recovery_active.pop(email, None)
            _recovery_batch_active.discard(batch_id)
        raise


def get_recovery_batch(batch_id: str) -> Optional[dict]:
    return db.get_recovery_batch(batch_id)


def get_latest_recovery_batch() -> Optional[dict]:
    return db.get_latest_recovery_batch()


def resume_recovery_batches() -> list[str]:
    """Resume persisted running recovery queues after process restart."""
    started = []
    for job in db.list_resumable_recovery_batches():
        batch_id = str(job.get("id") or "").strip()
        if not batch_id:
            continue
        with _lock:
            if batch_id in _recovery_batch_active:
                continue
            _recovery_batch_active.add(batch_id)
            _run_queues[batch_id] = queue.Queue()
            for item in job.get("items") or []:
                email = str((item or {}).get("email") or "").strip().lower()
                if email:
                    _recovery_active[email] = batch_id
        log_file = Path(str(job.get("log_path") or LOG_DIR / f"{batch_id}.log"))
        thread = threading.Thread(
            target=_do_recovery_batch,
            args=(batch_id, log_file, job),
            daemon=True,
            name=f"recovery-batch-resume-{batch_id}",
        )
        thread.start()
        started.append(batch_id)
    return started


def get_run_queue(run_id: str) -> Optional[queue.Queue]:
    return _run_queues.get(run_id)


def remove_run_queue(run_id: str) -> None:
    with _lock:
        _run_queues.pop(run_id, None)
