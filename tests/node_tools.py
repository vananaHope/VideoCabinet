"""frontend/node_modules의 도구를 Node로 돌리는 테스트(`frontend_tools` 표시)의 준비 확인."""
import os
from pathlib import Path
import shutil

import pytest

FRONTEND = Path(__file__).resolve().parents[1] / 'frontend'


def require_node_tools():
    if shutil.which('node') and (FRONTEND / 'node_modules').is_dir():
        return
    # CI 조각에는 node_modules가 없다. 표시를 빠뜨린 테스트가 조용히 건너뛰어지지 않게 실패로 알린다.
    if os.environ.get('CI'):
        pytest.fail('node_modules가 필요한 테스트에 pytest.mark.frontend_tools 표시가 없거나 npm ci를 하지 않았습니다.')
    pytest.skip('Node와 frontend/node_modules가 필요합니다(npm --prefix frontend ci).')
