"""Claude(.claude/skills)와 Codex(.agents/skills)가 같은 스킬을 읽도록 두 사본은 바이트까지 같아야 한다."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLAUDE = ROOT / ".claude" / "skills"
AGENTS = ROOT / ".agents" / "skills"


def files(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_skill_copies_are_identical():
    claude, agents = files(CLAUDE), files(AGENTS)
    assert claude, f"{CLAUDE}에 스킬이 없다."
    only_claude = sorted(set(claude) - set(agents))
    only_agents = sorted(set(agents) - set(claude))
    different = sorted(name for name in set(claude) & set(agents) if claude[name] != agents[name])
    assert not (only_claude or only_agents or different), (
        f".claude/skills에만 있음: {only_claude}, .agents/skills에만 있음: {only_agents}, 내용이 다름: {different}. "
        "고친 쪽 사본을 다른 쪽에 그대로 복사해 두 폴더를 맞춘다(예: Copy-Item -Recurse -Force .claude/skills/* .agents/skills/). "
        "한쪽에서 지운 파일은 다른 쪽에서도 지운다.")
