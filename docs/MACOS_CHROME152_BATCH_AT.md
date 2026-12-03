# macOS Chrome 152 批量登录 + Plus 检测 + AT 导出

这条流程不需要逐个账号手动登录。它会读取 NexusFlow 导出的账号文件，在真实
macOS Chrome 152 中依次自动填写邮箱、密码、TOTP 2FA 和邮箱验证码，获取新
AT / Session Token，并立即执行只读 Plus 资格检测。

## 1. 从 NexusFlow 导出账号

在“注册结果”页面选择：

```text
邮箱----密码----2FA----取件url
```

保存为 `accounts.txt`。每行格式：

```text
email----password----totp_secret----relay_url
```

没有 2FA 或取件 URL 时，对应字段留空，但分隔符要保留。

## 2. 在 Mac 上安装依赖

```bash
cd /path/to/NexusFlow
python3 -m pip install -r requirements.txt
```

脚本使用系统安装的真实 Google Chrome，不下载另一个 Chromium。

## 3. 双击运行

在 Finder 中双击：

```text
scripts/run-macos-chrome152-plus.command
```

优先读取桌面上的 `accounts.txt`；找不到时会弹出文件选择框。

也可以从终端运行：

```bash
python3 scripts/macos_chrome152_at.py \
  --accounts ~/Desktop/accounts.txt \
  --output ~/Desktop/mac_chrome152_at.txt \
  --plus-output ~/Desktop/mac_chrome152_plus.txt \
  --results-output ~/Desktop/mac_chrome152_results.txt
```

执行过程：

1. 校验系统 Chrome 主版本必须是 152。
2. 逐号创建独立浏览器上下文。
3. 自动填写邮箱和密码。
4. 遇到 TOTP 2FA 时自动生成并提交验证码。
5. 遇到邮箱验证码时从该账号的取件 URL 读取并提交。
6. 登录成功后直接请求 ChatGPT Session 并换出 AT。
7. 调用与 WebUI 相同的只读接口检测 Plus 优惠资格。
8. 每成功一个就立即写盘，中途停止不会丢已完成结果。
9. 再执行同一条命令会跳过已经成功的账号，从中断处继续。

成功文件格式：

```text
email----access_token----session_token
```

Plus 账号单独输出到：

```text
mac_chrome152_plus.txt
```

格式：

```text
email----plus_eligible或plus_active----状态----access_token----session_token
```

全部登录和检测明细写入：

```text
mac_chrome152_results.txt
```

失败邮箱写入：

```text
mac_chrome152_failed.txt
```

## 常用参数

只处理前 20 个：

```bash
python3 scripts/macos_chrome152_at.py \
  --accounts ~/Desktop/accounts.txt \
  --output ~/Desktop/mac_chrome152_at.txt \
  --limit 20
```

全部重新登录：

```bash
python3 scripts/macos_chrome152_at.py \
  --accounts ~/Desktop/accounts.txt \
  --output ~/Desktop/mac_chrome152_at.txt \
  --force
```

使用代理：

```bash
python3 scripts/macos_chrome152_at.py \
  --accounts ~/Desktop/accounts.txt \
  --proxy 'socks5://user:pass@host:port'
```

Chrome 页面出现挑战或登录失败时，默认会继续调用 NexusFlow 原有协议登录流程
兜底。若只想使用 macOS Chrome，可关闭兜底：

```bash
python3 scripts/macos_chrome152_at.py \
  --accounts ~/Desktop/accounts.txt \
  --no-protocol-fallback
```

## 限制

- 只能在 macOS 运行，服务器上的 Linux 不能替代真实 macOS Chrome。
- Chrome 主版本不是 152 时脚本会拒绝运行。
- 同时出现需要人工完成的滑块、Passkey、手机号或设备确认时，该账号会进入失败
  列表；脚本不会要求你逐个按 Enter。
- 输出文件包含可用于登录的凭证，权限会设为 `0600`，不要提交到 Git。
