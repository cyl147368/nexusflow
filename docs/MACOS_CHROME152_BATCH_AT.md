# macOS Chrome 152 批量换 AT

这条流程分成两段：

1. 在真实 macOS Chrome 152 中完成账号登录并取得 `chatgpt.com` Session。
2. 把 Session 批量交给 NexusFlow，由纯 HTTP 协议并发换取并验证新 AT。

登录阶段不会给 Chrome 加 Playwright、CDP 或自动化参数。抓取阶段会重新打开
同一个隔离 Profile，但阻断所有网页请求，只读取本地 Cookie。

## 环境

- macOS
- Google Chrome 152，默认路径为
  `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome`
- Python 3.11+
- 当前 NexusFlow 仓库及其 `requirements.txt`

```bash
cd /path/to/NexusFlow
python3 -m pip install -r requirements.txt
```

## 逐个登录、累计输出

每次命令打开一个全新的临时 Chrome Profile：

```bash
python3 scripts/macos_chrome152_at.py \
  --email alice@icloud.com \
  --output ~/Desktop/mac_chrome152_at.txt
```

浏览器打开后正常完成登录和验证码。确认已经进入 ChatGPT 页面，再回到终端按
Enter。脚本会：

1. 只关闭它自己启动的 Chrome 进程组；
2. 离线读取该临时 Profile；
3. 通过 `GET /api/auth/session` 换取新 AT；
4. 通过 `GET /backend-api/accounts/check/...` 验证 AT；
5. 把结果追加到输出文件，同一邮箱自动覆盖旧行；
6. 删除临时 Profile 和其中保存的 Cookie。

输出格式：

```text
email----access_token----session_token
```

如果有 HTTP/SOCKS 代理：

```bash
python3 scripts/macos_chrome152_at.py \
  --email alice@icloud.com \
  --proxy 'socks5://user:pass@host:port' \
  --output ~/Desktop/mac_chrome152_at.txt
```

换另一个账号时重复执行，`--output` 指向同一个文件即可累计。不要把包含
AT/ST 的输出文件提交到 Git。

## 在 WebUI 批量刷新

在“注册结果”页面点击“批量 ST / Cookie 换 AT”，支持：

```text
email----session_token
email----session_token.0----session_token.1
email----Cookie: __Secure-next-auth.session-token=...
email----{"sessionToken":"...","cookies":[...]}
```

可选填写查询条件：

- 并发：1-8；
- 验证新 AT：默认开启；
- 写回已有账号：只更新 NexusFlow 数据库里已经存在的同邮箱记录。

结果中的成功行格式同样是：

```text
email----access_token----session_token
```

## 限制

- 只改 User-Agent 不算 macOS Chrome 152。登录阶段必须实际运行 Chrome 152。
- 新版 Chrome 会自动升级，脚本默认发现非 152 主版本时拒绝运行。
- 账号需要密码、一次性验证码、Passkey 或人工安全挑战时，仍由人在浏览器中完成。
- 这不是逆向前端接口或绕过验证码/限额的工具；接口变更时会明确失败。
