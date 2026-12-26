"""frontend/eslint.config.mjs의 local/page-bridge-channels 규칙: 페이지는 자기 채널과 shell 브리지만 쓴다."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.frontend_tools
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
    "Promise 변수 await": HEADER + "export async function f() { const p = connectBridge(); return (await p).queue }\n",
    "Promise 변수 then": HEADER + "export function f() { const p = connectBridge(); return p.then(b => b.queue) }\n",
    "함수 별칭": HEADER + "export async function f() { const get = connectBridge; return (await get()).queue }\n",
    "const 문자열 키": HEADER + "export async function f() { const key = 'queue'; const b = await connectBridge(); return b[key] }\n",
    "순환 대입 뒤 다른 채널": HEADER + "export async function f() { let b = await connectBridge(); const c = b; b = c; return c.queue }\n",
    "모르는 계산 키": HEADER + "export async function f(key: string) { const b = await connectBridge(); return b[key] }\n",
    "Promise 변수에 await 재대입": HEADER + "export async function f() { let b: any = connectBridge(); b = await b; return b.queue }\n",
    "분기 한쪽의 묶음": HEADER + "export async function f(c: boolean) { let b: any = {}; if (c) b = await connectBridge(); return b.queue }\n",
    "반복의 다음 바퀴": HEADER + "export async function f(xs: number[]) {\n"
                     "  let b: any = {}; for (const x of xs) { void x; void b.queue; b = await connectBridge() } return xs\n}\n",
    "try 도중의 묶음": HEADER + "export async function f(g: () => void) {\n"
                    "  let b: any = {}\n  try { b = await connectBridge(); g(); b = {} } catch { return b.queue }\n  return b\n}\n",
    "논리 대입": HEADER + "export async function f() { let b: any; b ??= await connectBridge(); return b.queue }\n",
    "안쪽 함수의 대입": HEADER + "export async function f() {\n"
                     "  let b: any = connectBridge(); const load = async () => { b = await b }; await load(); return b.queue\n}\n",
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
    "순환 대입": HEADER + "export async function f() { let b = await connectBridge(); const c = b; b = c; return [b.search, c.shell] }\n",
    "const 문자열 키(허용 채널)": HEADER + "export async function f() { const queue = 'shell'; const b = await connectBridge(); return b[queue] }\n",
    "Promise 변수의 자기 채널": HEADER + "export async function f() { const p = connectBridge(); return [(await p).search, await p.then(b => b.shell)] }\n",
    "묶음을 일반 객체로 덮음": HEADER + "export async function f() { let b: any = await connectBridge(); b = { queue: 1 }; return b.queue }\n",
    "두 분기 모두 덮음": HEADER + "export async function f(c: boolean) {\n"
                     "  let b: any = await connectBridge(); if (c) b = { queue: 1 }; else b = { queue: 2 }; return b.queue\n}\n",
    "catch 안에서 덮음": HEADER + "export async function f(g: () => void) {\n"
                      "  let b: any = await connectBridge()\n  try { g() } catch { b = { queue: 1 }; return b.queue }\n  return b.shell\n}\n",
    "try 앞에서 덮음": HEADER + "export async function f(g: () => void) {\n"
                    "  let b: any = await connectBridge(); b = { queue: 1 }\n  try { g() } catch { return b.queue }\n  return b\n}\n",
}


def run_eslint(snippets):
    node = shutil.which("node")
    if node is None or not (FRONTEND / "node_modules" / "eslint").exists():
        pytest.skip("node와 frontend/node_modules가 필요하다(npm --prefix frontend ci).")
    cases = [{"file": "src/pages/SearchPage.tsx", "code": code} for code in snippets]
    result = subprocess.run([node, str(ROOT / "tests" / "eslint_snippets.mjs"), str(FRONTEND)],
                            input=json.dumps(cases), capture_output=True, text=True, encoding="utf-8", check=False)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def rule_messages(results, expected):
    assert len(results) == expected, f"조각 {expected}개를 넣었는데 결과가 {len(results)}개다"
    fatal = [message for messages in results for message in messages if message["fatal"]]
    assert not fatal, f"조각에 구문 오류가 있어 규칙이 돌지 않았다: {fatal}"
    return [[message for message in messages if message["ruleId"] == RULE] for messages in results]


def lint(snippets):
    snippets = list(snippets)
    return rule_messages(run_eslint(snippets), len(snippets))


def test_other_channels_from_connect_bridge_are_rejected():
    for (name, _), messages in zip(VIOLATIONS.items(), lint(VIOLATIONS.values())):
        assert messages, f"{name}: 다른 채널 접근을 잡지 못했다"
        assert "shell" in messages[0]["message"]


def test_own_channel_shell_and_unrelated_objects_are_allowed():
    for (name, _), messages in zip(ALLOWED.items(), lint(ALLOWED.values())):
        assert messages == [], f"{name}: 오탐 {messages}"


def test_syntax_errors_and_missing_results_fail_the_check():
    with pytest.raises(AssertionError, match="구문 오류"):
        lint([HEADER + "export const broken = (\n"])
    with pytest.raises(AssertionError, match="결과가 0개"):
        rule_messages([], 1)
