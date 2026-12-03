#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

ACCOUNTS="${1:-$HOME/Desktop/accounts.txt}"
if [[ ! -f "$ACCOUNTS" ]]; then
  ACCOUNTS="$(osascript -e 'POSIX path of (choose file with prompt "选择账号 TXT 文件")')"
fi

if ! python3 -c 'import playwright' >/dev/null 2>&1; then
  echo "缺少 Playwright。请先执行："
  echo "  cd \"$ROOT\""
  echo "  python3 -m pip install -r requirements.txt"
  read -r -p "按回车关闭..."
  exit 1
fi

OUTPUT="$HOME/Desktop/mac_chrome152_at.txt"
PLUS_OUTPUT="$HOME/Desktop/mac_chrome152_plus.txt"
RESULTS_OUTPUT="$HOME/Desktop/mac_chrome152_results.txt"
FAILED_OUTPUT="$HOME/Desktop/mac_chrome152_failed.txt"

python3 "$ROOT/scripts/macos_chrome152_at.py" \
  --accounts "$ACCOUNTS" \
  --output "$OUTPUT" \
  --plus-output "$PLUS_OUTPUT" \
  --results-output "$RESULTS_OUTPUT" \
  --failed-output "$FAILED_OUTPUT" \
  "${@:2}"

echo
echo "全部结果：$OUTPUT"
echo "Plus 列表：$PLUS_OUTPUT"
echo "检测明细：$RESULTS_OUTPUT"
echo "失败邮箱：$FAILED_OUTPUT"
open -R "$RESULTS_OUTPUT" 2>/dev/null || true
read -r -p "执行完毕，按回车关闭..."
