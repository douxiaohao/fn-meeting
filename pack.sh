#!/usr/bin/env bash
# 干净目录打包，避免把 __pycache__、旧 fpk 等带进包里
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
APPNAME="fn-meeting"
STAGE="$(mktemp -d /tmp/${APPNAME}-pack.XXXXXX)"
trap 'rm -rf "$STAGE"' EXIT

FNPACK="${FNPACK:-fnpack}"
if ! command -v "$FNPACK" >/dev/null 2>&1; then
  echo "未找到 fnpack，请先从飞牛开发者站安装：https://static2.fnnas.com/fnpack/"
  exit 1
fi

echo "[pack] staging -> $STAGE"
rsync -a \
  "$ROOT/manifest" \
  "$ROOT/ICON.PNG" \
  "$ROOT/ICON_256.PNG" \
  "$ROOT/cmd" \
  "$ROOT/config" \
  "$ROOT/wizard" \
  "$ROOT/app" \
  "$STAGE/" \
  --exclude '__pycache__' --exclude '*.pyc'

chmod +x "$STAGE/cmd/"* "$STAGE/app/bin/server.py" "$STAGE/app/bin/ffmpeg" \
  "$STAGE/app/bin/tmeet" "$STAGE/app/bin/wb-cli/bin/codebuddy" 2>/dev/null || true

cd "$STAGE"
"$FNPACK" build

VER="$(grep '^version' "$ROOT/manifest" | awk -F= '{print $2}' | xargs)"
# 安装包统一输出到 dist/，避免历史版本堆在仓库根目录
DIST="$ROOT/dist"
mkdir -p "$DIST"
OUT="$DIST/${APPNAME}-${VER}.fpk"
mv -f "${APPNAME}.fpk" "$OUT"
ls -lh "$OUT"
echo "[pack] done: $OUT"
