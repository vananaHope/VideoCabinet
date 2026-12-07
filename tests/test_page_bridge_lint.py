"""frontend/eslint.config.mjs의 local/page-bridge-channels 규칙: 페이지는 자기 채널과 shell 브리지만 쓴다."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
RULE = "local/page-bridge-channels"
HEADER = 'import { connectBridge } from "@/bridge"\n'

VIOLATIONS = {
    "변수에 받은 묶음": HEADER + "export async function f() { const b = await connectBridge(); return b.queue }\n",
    "then 콜백 매개변수": HEADER + "export function f() { return connectBridge().then(b => b.queue) }\n",
    "then 구조 분해": HEADER + "export function f() { return connectBridge().then(async ({ search, library }) => [search, library]) }\n",
    "await 구조 분해": HEADER + "export async function f() { const { settings } = await connectBridge(); return settings }\n",
    "await 멤버 접근": HEADER + "export async function f() { return (await connectBridge()).reel }\n",
    "import 별칭": 'import { connectBridge as cb } from "@/bridge"\n'
                 "export async function f() { const b = await cb(); return b.queue }\n",
    "namespace import": 'import * as bridge from "@/bridge"\n'
                        "export async function f() { return (await bridge.connectBridge()).library }\n",
    "dialogs 채널": HEADER + "export async function f() { const { dialogs } = await connectBridge(); return dialogs }\n",
    "나머지 채널": HEADER + "export async function f() { const { search, ...rest } = await connectBridge(); return [search, rest] }\n",
}
ALLOWED = {
    "자기 채널과 shell": HEADER + "export async function f() {\n"
                         "  const b = await connectBridge(); const { search: api, shell } = b\n"
                         "  await connectBridge().then(({ search }) => search)\n"
                         "  return [b.search, b.shell, api, shell, (await connectBridge()).shell]\n}\n",
    "무관한 객체의 queue 속성": HEADER + "const status = { queue: 'shell', library: 1 }\n"
                               "export function f(bridges: { queue: string }) { return [status.queue, bridges.queue] }\n",
    "같은 이름의 지역 함수": "function connectBridge() { return Promise.resolve({ queue: 1 }) }\n"
                         "export async function f() { return (await connectBridge()).queue }\n",
}


def lint(snippets):
    node = shutil.which("node")
    if node is None or not (FRONTEND / "node_modules" / "eslint").exists():
        pytest.skip("node와 frontend/node_modules가 필요하다(npm --prefix frontend ci).")
    cases = [{"file": "src/pages/SearchPage.tsx", "code": code} for code in snippets]
    result = subprocess.run([node, str(ROOT / "tests" / "eslint_snippets.mjs"), str(FRONTEND)],
                            input=json.dumps(cases), capture_output=True, text=True, encoding="utf-8", check=False)
    assert result.returncode == 0, result.stderr
    return [[message for message in messages if message["ruleId"] == RULE] for messages in json.loads(result.stdout)]


def test_other_channels_from_connect_bridge_are_rejected():
    for (name, _), messages in zip(VIOLATIONS.items(), lint(VIOLATIONS.values())):
        assert messages, f"{name}: 다른 채널 접근을 잡지 못했다"
        assert "shell" in messages[0]["message"]


def test_own_channel_shell_and_unrelated_objects_are_allowed():
    for (name, _), messages in zip(ALLOWED.items(), lint(ALLOWED.values())):
        assert messages == [], f"{name}: 오탐 {messages}"
