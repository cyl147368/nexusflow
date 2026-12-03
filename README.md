# NexusFlow

NexusFlow 是一体化邮箱与自动注册编排项目。主项目基于
[gpt-auto-register](https://github.com/Regert888/gpt-auto-register)，
集成 [iCloud Prime](https://github.com/forever94yu/icloud-prime) 的
iCloud Hide My Email 创建/删除能力，并内置邮件中转服务。

核心流程：

```text
创建 iCloud 隐藏邮箱
  -> 邮件中转服务登记邮箱并返回 relay_url
  -> 自动写入主项目邮箱池
  -> 启动主项目自动注册
  -> 原有 OTP、代理池、SMS、2FA、凭证保存与导出流程
```

## 架构

| 服务 | 作用 | 网络 |
|---|---|---|
| `nexusflow` | 主 WebUI、邮箱池、注册引擎、统一编排 | 对外 `8770` |
| `icloud-prime` | iCloud 账号、隐藏邮箱创建/删除、iCloud 收件读取 | 仅 Docker 内网 |
| `mail-hub` | 邮箱登记、统一 `relay_url`、iCloud 代理取件、SMTP catch-all | 对外 `8090` / `2525` |
| `payment-detector` | 只读主数据库的 MoMo/UPI 支付资格检测 | 仅 Docker 内网 |

所有持久数据都放在 Docker named volumes 中。`.env` 内有自动生成的
WebUI Basic Auth 密码、邮件服务 Token 和 iCloud Token，权限为 `600`，
不会提交到 Git。

## 一键部署

服务器要求：Linux、Docker Compose v2、可访问 Docker Hub 与 GitHub。

```bash
git clone https://github.com/cyl147368/nexusflow.git
cd nexusflow
chmod +x scripts/deploy.sh
./scripts/deploy.sh
```

脚本会：

1. 安装 Docker（尚未安装时）。
2. 创建 `.env` 并生成随机密钥。
3. 构建三个服务并后台启动。
4. 输出 WebUI 地址和登录凭据。

默认地址：

```text
主界面:  http://<服务器IP>:8770/
Mail Hub: http://<服务器IP>:8090
SMTP:     <服务器IP>:2525
```

如服务器已有端口冲突，在 `.env` 中修改：

```dotenv
NEXUSFLOW_PORT=8770
MAILHUB_PORT=8090
MAILHUB_SMTP_PUBLIC_PORT=2525
MAILHUB_PUBLIC_URL=http://你的服务器IP:8090
```

修改后执行：

```bash
docker compose up -d
```

## 首次配置

打开主界面后进入「概览 / 一体化启动」。

### 1. 邮件服务器

内网地址固定为 `http://mail-hub:8090`，管理员 Token 已由 Compose
环境变量自动注入并显示为 `***`。点击“测试”确认服务正常。

“实际收件箱”支持两种模式：

- `iCloud 主收件箱`：在 iCloud 账号区域填写 iCloud 接收邮箱、App 专用密码和 Cookie。
- `外部 IMAP`：填写 IMAP 主机、端口、实际收件邮箱、IMAP 授权码和文件夹。

QQ、Gmail 等邮箱必须使用服务商生成的 IMAP 授权码，不能使用网页登录密码。
外部 IMAP 模式要求 Apple 隐藏邮箱已经设置为转发到这个实际收件箱。

如果要把自有域名邮件直接投递到 Mail Hub，需要把域名的 MX 指向服务器，
并在服务器防火墙上允许 `25/tcp`；默认 Compose 使用宿主机 `2525`
避免占用系统已有邮件服务。可把端口映射改为 `25:2525`。

### 2. iCloud 隐藏邮箱

iCloud 服务内网地址为 `http://icloud-prime:8081`，API Token 同样自动注入。

有两种添加账号方式：

- 粘贴 iCloud Cookie：推荐，可立即创建隐藏邮箱。
- 填写 Apple ID、密码和 App 专用密码：首次登录可能需要 2FA 验证码。

App 专用密码用于读取 iCloud 收件箱。Cookie 用于管理 Hide My Email
别名。两者可以同时配置。

保存账号后页面会显示 `account_id`。后续一键流程会自动使用该账号。

### 3. 主项目注册参数

配置代理、OTP 超时、需要保存的 Token，以及是否注册后绑定 TOTP 2FA。
然后点击“一键启动完整流程”。

注册默认会设置密码，一体化流程的默认统一密码为 `qweasd123456`（OpenAI 当前最低要求 12 位）。
若 OpenAI 拒绝 `POST /api/accounts/user/register`，当前轮会明确失败并自动换号，
不会继续创建一个密码字段为空的新账号。需要显式使用 passwordless 注册时，
可在对应页面关闭“注册设置密码”，或在环境变量中设置：

```dotenv
REGISTER_SET_PASSWORD=0
```

注册执行采用“协议优先、浏览器只补关键步骤”的混合模式：

```text
curl_cffi 纯协议
  -> Cloudflare 403 / Sentinel 失败 / 409 invalid_state
  -> Camoufox（优先）或 CloakBrowser / Playwright Chromium
  -> 完成人机挑战、提交邮箱、必要时提交 OTP
  -> 导回 Cookie、oai-did、UA 与落地状态
  -> 继续用协议完成建号、Session 和 Codex OAuth Token
```

可在「单次注册」「自动跑号」「一体化启动」页面关闭该功能，也可用环境变量控制：

```dotenv
BROWSER_FALLBACK_ENABLED=1
BROWSER_FALLBACK_DRIVER=auto      # auto: Playwright -> Camoufox -> Cloak
BROWSER_FALLBACK_MAX_ATTEMPTS=2
BROWSER_FALLBACK_TIMEOUT=75
BROWSER_FALLBACK_HEADLESS=0       # 容器内通过 Xvfb 以虚拟有头模式运行
```

浏览器回退会先把带认证的 HTTP/SOCKS5 上游代理转换成仅监听
`127.0.0.1` 的无认证代理桥。Camoufox、Playwright 和后续协议请求沿用同一个
上游出口，避免“浏览器能过、协议却换 IP”的问题。

浏览器回退有独立并发锁，默认同一时间只运行一个浏览器实例，避免批量注册时把服务器内存打满。
Docker 启动脚本会自动启动 Xvfb，因此服务器上可以运行虚拟有头浏览器。

主项目原有的「邮箱列表」「注册结果」「运行记录」「代理池」
「接码配置」「自动导出」页面全部保留。

代理池保存在服务器 SQLite 中，所有浏览器和电脑共享同一份数据。
旧浏览器本地保存的代理会在首次打开页面时自动迁移到数据库。

一体化任务会按阶段持久化到 SQLite。服务或容器重启后，系统会从最后
完成的阶段继续；已经创建的隐藏邮箱、取件链接和注册任务会优先复用，
不会从第一步重新执行。

「配置 / 系统更新」页面会读取 GitHub `origin/main`，显示待更新文件，
并可一键拉取代码、重建镜像和重启项目容器。

### 4. MoMo / UPI 资格检测

进入「数据 / 支付资格」可以直接读取主项目 `registered` 表中的账号。

检测服务会：

1. 验证账号 AT 与 Cookie。
2. 按 MoMo（Vietnam）或 UPI（India）创建 Checkout。
3. 调用 Stripe init 读取支付方式与金额。
4. 在 payment method 创建、Confirm、Approve 之前停止。
5. 将结果写入独立 `payment-results` 数据卷，不修改主数据库。

MoMo 和 UPI 分别需要越南、印度地区出口代理。服务器上已保留完整 Python
支付核心、Node.js Sentinel 与 Playwright Chromium；Windows WPF 部分未集成。

「注册结果」页还内置定时 Plus 状态检测，默认每 3 小时执行一次：

- 默认只检测「一体化流程」中带 Access Token 的账号。
- 并发 3，每批 25 个账号，批次间随机等待，避免瞬时请求峰值。
- 默认使用服务器直连做 Plus 只读检测，不消耗注册代理流量；可在面板切换回代理池。
- 代理由独立设置控制，代理失败会冷却 15 分钟；直连检测不会标记代理失败。
- 只调用账号状态和 Plus 优惠券只读接口，不领券、不创建 Checkout、不提交支付。
- 定时配置、上次结果和下次运行时间保存在 SQLite，容器重启后继续执行。

同一页面还支持批量检查 ChatGPT Team 一个月免费试用资格：

- 按勾选账号或跨页扫描所有尚未检测 Team 的账号。
- 使用账号 Access Token 和服务器直连查询，不消耗注册代理。
- 读取账号列表中的 personal 账户及 `team-1-month-free` 只读优惠状态。
- 结果保存在 SQLite，可筛选“可领Team”，不会自动领券或创建 Team 空间。

## 本地开发

### 机场代理入口（可选）

服务器有 Clash/Mihomo 订阅时，可把订阅地址写入服务器 `.env`：

```dotenv
AIRPORT_SUBSCRIPTION_URL=https://provider.example/api/v1/client/subscribe?token=...
```

一键部署会启动内部 `mihomo` 服务，并提供 `17890`（自动）、`17891`
（美国）、`17892`（日本）、`17893`（新加坡）、`17894`（台湾）五个
HTTP/SOCKS5 混合入口。
香港节点被显式排除。它们只存在于 Docker 内部网络，不会向公网暴露。

### 主 WebUI

```bash
python -m pip install -r requirements.txt
python start_webui.py
```

前端构建：

```bash
cd webui/frontend
npm ci
npm run build
```

### Mail Hub

```bash
cd services/mail-hub
python -m pip install -r requirements.txt
MAILHUB_ADMIN_TOKEN=dev-token \
MAILHUB_DB=./mailhub.db \
MAILHUB_SMTP_PORT=0 \
uvicorn service:app --host 127.0.0.1 --port 8090
```

### iCloud Prime

iCloud Prime 是独立 Go 服务，源码位于 `services/icloud-prime`，构建和 API
说明见其目录内 README 与 API.md。

### macOS Chrome 152 batch login and export

Double-click `scripts/run-macos-chrome152-plus.command`, or run:

```bash
python3 scripts/macos_chrome152_at.py \
  --accounts ~/Desktop/accounts.txt \
  --output ~/Desktop/mac_chrome152_at.txt \
  --plus-output ~/Desktop/mac_chrome152_plus.txt
```

The input uses the WebUI `email----password----2FA----relay_url` export.
The script handles password, TOTP and email OTP automatically, writes each
successful `email----AT----ST` row immediately, runs the read-only Plus check,
and resumes completed accounts.
See `docs/MACOS_CHROME152_BATCH_AT.md`.

## 验证

```bash
python -m unittest discover -s tests -v

cd services/mail-hub
python -m unittest -v test_service.py

cd ../../webui/frontend
npm run build
```

## 安全说明

- 不要提交 `.env`、`webui.db`、`mailhub.db`、iCloud Cookie、App 专用密码、
  注册凭证或中转 Token。
- 生产入口启用了 HTTP Basic Auth；iCloud 与 Mail Hub 管理接口使用独立
  Bearer Token。
- Mail Hub 的 `relay_url` 本身包含随机 Token，应视为敏感链接。
- 建议在正式域名上增加 HTTPS 反向代理。当前部署可直接通过服务器 IP
  访问，不会修改服务器上已有的 Nginx 站点。
- 仓库包含 AGPL-3.0 主项目代码与 MIT 许可的 iCloud Prime 代码，详见
  [LICENSE](LICENSE)、[NOTICE](NOTICE) 和
  `services/icloud-prime/LICENSE`。
