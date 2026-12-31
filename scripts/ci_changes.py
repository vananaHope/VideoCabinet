from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
import os
import subprocess
import sys

_FRONTEND_TRIGGER_FILES = frozenset({
    '.github/workflows/frontend.yml',
    '.github/workflows/windows-tests.yml',
    'scripts/ci_changes.py',
})

GitRunner = Callable[[Sequence[str]], subprocess.CompletedProcess]


@dataclass(frozen=True)
class ChangeFlags:
    tests: bool
    frontend: bool


@dataclass(frozen=True)
class GateVerdict:
    ok: bool
    reasons: tuple[str, ...] = ()


def _normalize_path(path: str) -> str:
    normalized = path.replace('\\', '/')
    while normalized.startswith('./'):
        normalized = normalized[2:]
    return normalized


def _is_tests_ignored(path: str) -> bool:
    if path.startswith('docs/'):
        return True
    if path.endswith('.md'):
        return True
    if '/' not in path and path.startswith('LICENSE'):
        return True
    if path.startswith('.github/ISSUE_TEMPLATE/'):
        return True
    return False


def _is_frontend_path(path: str) -> bool:
    return path.startswith('frontend/') or path in _FRONTEND_TRIGGER_FILES


def classify_paths(paths: Iterable[str]) -> ChangeFlags:
    tests = False
    frontend = False
    for raw in paths:
        path = _normalize_path(raw)
        if not path:
            continue
        if not _is_tests_ignored(path):
            tests = True
        if _is_frontend_path(path):
            frontend = True
        if tests and frontend:
            break
    return ChangeFlags(tests=tests, frontend=frontend)


def _run_git(args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ['git', *args],
        check=False,
        capture_output=True,
    )


def _decode_stdout(stdout: bytes | str | None) -> str:
    if stdout is None:
        return ''
    if isinstance(stdout, bytes):
        return stdout.decode('utf-8', errors='surrogateescape')
    return stdout


def _decode_stderr(stderr: bytes | str | None) -> str:
    if stderr is None:
        return ''
    if isinstance(stderr, bytes):
        return stderr.decode('utf-8', errors='replace').strip()
    return stderr.strip()


_WORKFLOWS_MARKER = '/.github/workflows/'
_SELF_WORKFLOW_FILE = 'windows-tests.yml'


def _is_reusable_caller(workflow_ref: str) -> bool:
    if _WORKFLOWS_MARKER not in workflow_ref:
        return False
    _, rest = workflow_ref.split(_WORKFLOWS_MARKER, 1)
    workflow_file, sep, ref = rest.partition('@')
    if not sep or not workflow_file or not ref:
        return False
    return workflow_file != _SELF_WORKFLOW_FILE


FULL_RUN = ChangeFlags(tests=True, frontend=True)
CALLER_HANDLES_FRONTEND = ChangeFlags(tests=True, frontend=False)


def detect_changes(
    event_name: str,
    *,
    base_sha: str = '',
    head_sha: str = '',
    workflow_ref: str = '',
    git_runner: GitRunner = _run_git,
) -> ChangeFlags:
    if event_name == 'workflow_call' or _is_reusable_caller(workflow_ref):
        return CALLER_HANDLES_FRONTEND
    if event_name == 'workflow_dispatch':
        return FULL_RUN
    if event_name != 'pull_request':
        print(
            f'ci_changes: 알 수 없는 이벤트({event_name!r}) — fail-closed로 전체 검사 실행',
            file=sys.stderr,
        )
        return FULL_RUN

    try:
        try:
            rev = git_runner(['rev-parse', '--verify', '--quiet', 'HEAD^2'])
            has_second_parent = rev.returncode == 0
        except subprocess.CalledProcessError:
            has_second_parent = False

        if has_second_parent:
            diff_args = ['diff', '--name-only', '--no-renames', '-z', 'HEAD^1', 'HEAD', '--']
        else:
            if not base_sha or not head_sha:
                raise ValueError('HEAD^2가 없고 BASE_SHA/HEAD_SHA도 비어 있습니다')
            if base_sha.startswith('-') or head_sha.startswith('-'):
                raise ValueError(f'잘못된 커밋 참조: base={base_sha!r}, head={head_sha!r}')
            diff_args = ['diff', '--name-only', '--no-renames', '-z', f'{base_sha}...{head_sha}', '--']

        diff = git_runner(diff_args)
        if diff.returncode != 0:
            err_msg = _decode_stderr(diff.stderr)
            raise ValueError(f'git diff 실패(exit={diff.returncode}): {err_msg}')

        raw_output = _decode_stdout(diff.stdout)
        changed_paths = [entry for entry in raw_output.split('\x00') if entry]
        return classify_paths(changed_paths)
    except (subprocess.CalledProcessError, OSError, ValueError) as exc:
        print(
            f'ci_changes: 변경 경로 판별 실패({exc}) — fail-closed로 전체 검사 실행',
            file=sys.stderr,
        )
        return FULL_RUN


def evaluate_gate(
    *,
    changes_result: str,
    tests_required: bool,
    frontend_required: bool,
    web_result: str,
    pytest_result: str,
    frontend_result: str,
) -> GateVerdict:
    reasons: list[str] = []

    if changes_result != 'success':
        reasons.append(f'changes={changes_result or "<empty>"} (expected success)')

    checks = (
        ('web', web_result, tests_required),
        ('pytest', pytest_result, tests_required),
        ('frontend', frontend_result, frontend_required),
    )
    for name, result, required in checks:
        if result in ('failure', 'cancelled'):
            reasons.append(f'{name}={result}')
        elif required:
            if result != 'success':
                reasons.append(f'{name}={result or "<empty>"} (required: expected success)')
        else:
            if result not in ('skipped', 'success'):
                reasons.append(f'{name}={result or "<empty>"} (expected skipped or success)')

    return GateVerdict(ok=not reasons, reasons=tuple(reasons))


def _parse_bool_flag(name: str, raw: str) -> tuple[bool | None, str | None]:
    if raw == 'true':
        return True, None
    if raw == 'false':
        return False, None
    return None, f'{name}={raw or "<empty>"} (expected true or false)'


def _cmd_detect(args: argparse.Namespace) -> int:
    flags = detect_changes(
        args.event_name,
        base_sha=args.base_sha,
        head_sha=args.head_sha,
        workflow_ref=args.workflow_ref,
    )
    print(f"tests={'true' if flags.tests else 'false'}")
    print(f"frontend={'true' if flags.frontend else 'false'}")
    return 0


def _cmd_gate(args: argparse.Namespace) -> int:
    changes_result = args.changes_result
    tests_parsed, tests_err = _parse_bool_flag('TESTS_REQUIRED', args.tests_required)
    frontend_parsed, frontend_err = _parse_bool_flag('FRONTEND_REQUIRED', args.frontend_required)

    extra_reasons: list[str] = []
    if changes_result == 'success':
        if tests_err:
            extra_reasons.append(tests_err)
        if frontend_err:
            extra_reasons.append(frontend_err)

    verdict = evaluate_gate(
        changes_result=changes_result,
        tests_required=bool(tests_parsed),
        frontend_required=bool(frontend_parsed),
        web_result=args.web_result,
        pytest_result=args.pytest_result,
        frontend_result=args.frontend_result,
    )
    all_reasons = (*extra_reasons, *verdict.reasons)

    if not all_reasons:
        print(
            'PR checks 통과: '
            f'changes={changes_result}, tests={args.tests_required}, frontend={args.frontend_required}, '
            f'web={args.web_result}, pytest={args.pytest_result}, frontend_job={args.frontend_result}'
        )
        return 0

    print('PR checks 실패: ' + '; '.join(all_reasons), file=sys.stderr)
    return 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='CI 변경 범위 판별 및 PR checks 집계 게이트')
    subparsers = parser.add_subparsers(dest='command', required=True)

    detect_parser = subparsers.add_parser('detect', help='변경 경로를 판별해 GITHUB_OUTPUT 형식으로 출력')
    detect_parser.add_argument('--event-name', default=os.environ.get('EVENT_NAME', ''))
    detect_parser.add_argument('--workflow-ref', default=os.environ.get('WORKFLOW_REF', ''))
    detect_parser.add_argument('--base-sha', default=os.environ.get('BASE_SHA', ''))
    detect_parser.add_argument('--head-sha', default=os.environ.get('HEAD_SHA', ''))
    detect_parser.set_defaults(func=_cmd_detect)

    gate_parser = subparsers.add_parser('gate', help='작업 결과를 집계해 PR checks 통과 여부 판정')
    gate_parser.add_argument('--changes-result', default=os.environ.get('CHANGES_RESULT', ''))
    gate_parser.add_argument('--tests-required', default=os.environ.get('TESTS_REQUIRED', ''))
    gate_parser.add_argument('--frontend-required', default=os.environ.get('FRONTEND_REQUIRED', ''))
    gate_parser.add_argument('--web-result', default=os.environ.get('WEB_RESULT', ''))
    gate_parser.add_argument('--pytest-result', default=os.environ.get('PYTEST_RESULT', ''))
    gate_parser.add_argument('--frontend-result', default=os.environ.get('FRONTEND_RESULT', ''))
    gate_parser.set_defaults(func=_cmd_gate)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    raise SystemExit(main())
