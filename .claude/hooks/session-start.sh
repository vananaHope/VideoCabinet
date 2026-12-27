#!/bin/bash
# Claude Code 클라우드(Linux) 세션에서 pytest와 frontend 검사를 바로 돌릴 수 있게 준비한다.
set -euo pipefail

if [ "${CLAUDE_CODE_REMOTE:-}" != "true" ]; then
  exit 0
fi

cd "$CLAUDE_PROJECT_DIR"

# offscreen의 QtWebEngine 라이브러리와 실제 앱을 시작할 때 확인하는 ffmpeg·ffprobe.
APP_PACKAGES="libegl1 libgl1 libxkbcommon0 libfontconfig1 libdbus-1-3 libnss3 ffmpeg"
if ! dpkg -s $APP_PACKAGES >/dev/null 2>&1; then
  apt-get install -y -q --no-install-recommends $APP_PACKAGES >/dev/null 2>&1 \
    || { apt-get update -q >/dev/null && apt-get install -y -q --no-install-recommends $APP_PACKAGES >/dev/null; }
fi

# 생성 타입의 유니코드 표가 저장소 기준(.python-version의 3.10.11)과 같도록 우선 3.10.11을 쓰고,
# 클라우드 컨테이너에 해당 패치가 없으면 3.10으로, 3.10도 없으면 내려받아 폴백한다.
PINNED_PYTHON="$(tr -d '[:space:]' < .python-version)"
if [ ! -x .venv/bin/python ] || ! .venv/bin/python -c 'import sys; sys.exit(sys.version_info[:2] != (3, 10))'; then
  rm -rf .venv
  uv venv -q --no-python-downloads .venv -p "$PINNED_PYTHON" 2>/dev/null \
    || uv venv -q --no-python-downloads .venv -p 3.10 2>/dev/null \
    || uv venv -q .venv -p 3.10
fi
uv sync -q --frozen --no-python-downloads --python .venv/bin/python --extra dev

# 웹 셸 파일(src/my_video_manager/web)을 만들어 둔다.
(cd frontend && npm ci --no-audit --no-fund --loglevel=error && npm run build >/dev/null)

echo "export VIRTUAL_ENV=\"$CLAUDE_PROJECT_DIR/.venv\"" >> "$CLAUDE_ENV_FILE"
echo "export PATH=\"$CLAUDE_PROJECT_DIR/.venv/bin:\$PATH\"" >> "$CLAUDE_ENV_FILE"
