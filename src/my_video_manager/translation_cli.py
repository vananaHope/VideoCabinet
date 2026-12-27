"""구독 CLI 어댑터. 도구 실행을 요청하지 않고 자막 데이터만 한국어로 번역한다."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import suppress
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from uuid import uuid4
from threading import Event
import time

from .translation import TranslatedLine, TranslationResponse, TranslationCancelled, TranslationError, usable_translations
from .translation_cli_diagnostic import CANDIDATE_LIMIT, capture_failure
from .translation_cli_failure import classify_cli_failure
from .subscription_cli import (ANTIGRAVITY_BLOCKED_ENV_NAMES, ANTIGRAVITY_BLOCKED_ENV_PREFIXES,  # noqa: F401
                               SHARED_BLOCKED_ENV_NAMES, SUBSCRIPTION_CLIS, ResolvedCli, cli_environment,
                               detect_login, resolve_cli)
from .translation_glossary import parse_glossary, prompt_glossary, GLOSSARY_LIMIT, GLOSSARY_TERM_LENGTH

# 선택 화면은 이 목록을 표시한다. CLI가 늘어도 Qt/웹 화면을 고칠 필요가 없다.
from .translation_models import TRANSLATION_CHOICES, has_effort_suffix

TRANSLATION_CLI_CHOICES = TRANSLATION_CHOICES
ANTIGRAVITY_SETTINGS = {
    "agentMode": "",
    "toolPermission": "strict",
    "allowNonWorkspaceAccess": False,
    "enableTerminalSandbox": True,
    "disableSlashCommands": True,
    "modelProvider": "",
    "useG1Credits": False,
    "permissions": {
        "allow": [],
        "ask": [],
        "deny": [
            "command(*)",
            "read_file(*)",
            "write_file(*)",
            "read_url(*)",
            "execute_url(*)",
            "mcp(*)",
        ],
    },
}


from .translation_kind import translation_task, TRANSLATION
from .translation_source import ONSCREEN, TRANSCRIPT

TRANSLATION_INSTRUCTIONS = TRANSLATION.instructions


def translation_prompt(lines, spoken_language, *, context=(), glossary=(), source=TRANSCRIPT):
    return translation_task(spoken_language, source=source).instructions + "\nSUBTITLE_DATA_JSON:\n" + json.dumps({
        **({"spoken_language": spoken_language} if source != ONSCREEN else {}), "target_language": "ko",
        "glossary": prompt_glossary(glossary),
        "context": [{"text": line.text,
                     **({"translation": line.translation} if line.translation is not None else {})}
                    for line in context],
        "targets": [{"id": line.id, "text": line.text,
                     **({'language': line.language} if hasattr(line, 'language') else {})} for line in lines],
    }, ensure_ascii=False)


def translation_schema(lines):
    return {"type": "object", "additionalProperties": False, "required": ["lines", "glossary"], "properties": {
        "glossary": {"type": "array", "maxItems": GLOSSARY_LIMIT, "items": {
            "type": "object", "additionalProperties": False, "required": ["source", "target"],
            "properties": {"source": {"type": "string", "maxLength": GLOSSARY_TERM_LENGTH},
                           "target": {"type": "string", "maxLength": GLOSSARY_TERM_LENGTH}}}},
        "lines": {"type": "array", "minItems": len(lines), "maxItems": len(lines), "items": {
            "type": "object", "additionalProperties": False, "required": ["id", "text"], "properties": {
                "id": {"type": "string", "enum": [line.id for line in lines]},
                "text": {"type": "string"},
            }}}}}


def parse_translation_response(output, lines, *, spoken_language=None, source=TRANSCRIPT):
    """쓸 수 있는 줄만 요청 순서로 돌려준다. 모자란 줄은 번역 실행기가 다시 요청한다."""
    try:
        data = json.loads(output)
        if (not isinstance(data, dict) or 'lines' not in data or set(data) - {'lines', 'glossary'}
                or not isinstance(data['lines'], list)):
            raise ValueError("lines 배열이 필요합니다.")
        result = tuple(TranslatedLine(**line) for line in data["lines"])
        usable = usable_translations(lines, result, spoken_language=spoken_language, source=source)
        return TranslationResponse(tuple(TranslatedLine(*item) for item in usable.items()),
                                   parse_glossary(data.get('glossary')))
    except (ValueError, TypeError, KeyError) as error:
        raise TranslationError("format", str(error)) from error


def _antigravity_results(output: str) -> list[dict]:
    results = []
    # splitlines()는 JSON 문자열 안의 U+0085/U+2028/U+2029까지 분리하므로 LF(\n) 기준으로만 나눈다.
    for raw_line in output.lstrip("\ufeff").split("\n"):
        line = raw_line.rstrip("\r")
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if (isinstance(payload, dict) and payload.get("event") == "result"
                and isinstance(payload.get("result"), dict)):
            results.append(payload["result"])
    return results


def cli_failure_detail(cli: str, output: str, error: str) -> str:
    """구조화된 오류 이벤트만 읽어, 인용된 자막 속 한도 문구와 실제 오류를 구분한다."""
    diagnostics = []
    if cli == "claude":
        try:
            payload = json.loads(output)
            if isinstance(payload, dict) and payload.get("is_error"):
                diagnostics.append(str(payload.get("result") or payload.get("errors") or payload))
        except ValueError:
            pass
    elif cli == "antigravity":
        # 비정상 종료에서도 마지막 result 이벤트의 오류·상태를 우선 사용하고, 비어 있을 때만 이전 result를 보조로 본다.
        for result in reversed(_antigravity_results(output)):
            if result.get("error"):
                diagnostics.append(str(result["error"]))
                break
            if result.get("status") and result.get("status") != "SUCCESS":
                diagnostics.append(str(result["status"]))
                break
    else:
        for line in output.splitlines():
            try:
                event = json.loads(line)
                if isinstance(event, dict) and event.get("type") in ("error", "turn.failed"):
                    diagnostics.append(str(event.get("message") or event.get("error") or event))
            except ValueError:
                pass
    # CLI 초기화/옵션 오류는 stderr에 나온다. stdout의 자막/도구 이벤트는 오류 판정에서 제외한다.
    return "\n".join(diagnostics + ([error.strip()] if error.strip() else [])) or "CLI 실행 실패"


def _failure_diagnostic(cli, model, code, stdout, stderr, prompt, classification_input, response):
    status = message = ""
    response_content = []
    if cli == "codex" and response.is_file():
        with response.open("rb") as stream:
            content = stream.read(CANDIDATE_LIMIT).decode("utf-8", errors="replace")
        try:
            response_content.append(json.loads(content))
        except (ValueError, RecursionError):
            response_content.append(content)
    records = (stdout,) if cli == "claude" else stdout.lstrip("\ufeff").split("\n")
    for raw in records:
        try:
            event = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        if cli == "antigravity" and event.get("event") == "result":
            result = event.get("result")
            if isinstance(result, dict):
                status, message = result.get("status"), result.get("error")
                response_content.extend(v for k, v in result.items() if k not in ("status", "error"))
        elif cli == "claude":
            status = event.get("subtype") or ("error" if event.get("is_error") else "")
            if event.get("is_error"):
                message = event.get("result") or event.get("errors")
                if isinstance(message, list):
                    message = "\n".join(item for item in message if isinstance(item, str))
            else:
                response_content.append(event.get("result"))
            response_content.extend(v for k, v in event.items() if k not in ("type", "subtype", "is_error", "result", "errors"))
        elif cli == "codex" and event.get("type") in ("error", "turn.failed", "turn.completed"):
            status = event["type"]
            message = event.get("message") or event.get("error")
            if isinstance(message, dict) and set(message) == {"message"}:
                message = message["message"]
        else:
            item = event.get("item")
            if cli == "codex" and isinstance(item, dict) and item.get("type") == item.get("message") == "error":
                # 이벤트 종류를 되풀이한 값만 뺀다. 같은 item의 text 등은 계속 되비침 검사에 쓴다.
                event = {**event, "item": {k: v for k, v in item.items() if k != "message"}}
            response_content.extend(v for k, v in event.items() if k not in ("event", "type"))
    return capture_failure(model, code, status, message, stderr, prompt, response_content=response_content,
                           classification_input=classification_input)


class SubscriptionCLITranslator:
    def __init__(self, data_directory: Path, *, resolve: Callable[[str], ResolvedCli] | None = None,
                 commands=None, timeout=180):
        self.directory = Path(data_directory).resolve() / "translation-temp"
        # 묶음마다 어느 실행 파일을 쓸지 묻는다. 앱은 SubscriptionClis.resolve를 연결하고, 없으면 PATH만 본다.
        self.resolve = resolve or (lambda cli: resolve_cli(cli, "system", lambda _: None))
        self._signed_in = None  # 로그인을 확인한 실행 파일. 번역에 실패하면 다시 확인한다.
        # command 주입은 가짜 프로세스로 어댑터 계약을 확인할 때도 쓴다.
        self.commands = commands
        self.timeout = timeout

    def translate(self, lines, spoken_language, *, cli="codex", cancellation=None, model="", effort="",
                  context=(), glossary=(), source=TRANSCRIPT):
        cancellation = cancellation if cancellation is not None else Event()
        if cancellation.is_set():
            raise TranslationCancelled
        if cli not in SUBSCRIPTION_CLIS:
            raise ValueError("지원하지 않는 번역 CLI입니다.")
        model = model if isinstance(model, str) else ""
        effort = effort if isinstance(effort, str) else ""
        command = self.commands.get(cli) if self.commands is not None else None
        managed = False
        if command is None:
            resolved = self.resolve(cli)
            if resolved.path is None:
                raise TranslationError("missing_cli", f"{SUBSCRIPTION_CLIS[cli].executable} 실행 파일을 찾을 수 없습니다.")
            command, managed = (str(resolved.path),), resolved.source == "managed"
            self._check_signed_in(resolved, cancellation)
        self.directory.mkdir(parents=True, exist_ok=True)
        directory = self.directory / f"{cli}-{uuid4().hex}"
        directory.mkdir()
        stdout, stderr, code = "", "", None
        prompt = detail = ""

        def diagnostic():
            try:
                return _failure_diagnostic(cli, model, code, stdout, stderr, prompt, detail, response)
            except Exception:
                # 공유 로그 생성을 실패해도 원래 결과와 대기열 판정은 보존한다.
                return None

        try:
            schema = translation_schema(lines)
            response = directory / "response.json"
            prompt = translation_prompt(lines, spoken_language, context=context, glossary=glossary, source=source)
            stdin_payload = prompt
            if cli == "codex":
                schema_path = directory / "schema.json"
                schema_path.write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
                arguments = [*command, "-a", "never", "exec", "--sandbox", "read-only",
                             "--ignore-user-config", "--ignore-rules", "--disable", "hooks",
                             "-c", "project_doc_max_bytes=0", "--ephemeral", "--skip-git-repo-check",
                             "--color", "never", "--json", "--output-schema", str(schema_path),
                             "--output-last-message", str(response), "-"]
            elif cli == "antigravity":
                schema_path = directory / "schema.json"
                schema_path.write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
                settings_path = directory / "settings.json"
                settings_path.write_text(json.dumps(ANTIGRAVITY_SETTINGS, ensure_ascii=False), encoding="utf-8")
                arguments = [*command, "--input-format", "stream-json", "--output-format", "stream-json",
                             "--sandbox", "--disable-slash-commands", "--settings", str(settings_path),
                             "--json-schema", str(schema_path)]
                stdin_payload = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
            else:
                # .cmd 런처는 따옴표 안의 줄바꿈도 명령 경계로 해석할 수 있다.
                instructions_path = directory / "system-prompt.txt"
                instructions_path.write_text(translation_task(spoken_language, source=source).instructions, encoding="utf-8")
                arguments = [*command, "-p", "--safe-mode", "--tools", "", "--strict-mcp-config",
                             "--permission-mode", "plan", "--permission-prompts", "none",
                             "--disable-slash-commands", "--no-session-persistence",
                             "--output-format", "json", "--json-schema", json.dumps(schema),
                             "--system-prompt-file", str(instructions_path)]
            if model:
                if cli == "codex":
                    arguments[-1:-1] = ["-m", model]
                else:
                    arguments.extend(["--model", model])
            if effort and not (cli == "antigravity" and has_effort_suffix(model)):
                if cli == "codex":
                    arguments[-1:-1] = ["-c", "model_reasoning_effort=" + effort]
                else:
                    arguments.extend(["--effort", effort])
            stdout, stderr, code = self._run(arguments, directory, stdin_payload, cancellation, cli=cli,
                                             managed=managed)
            output = stdout
            if code is None:
                raise TranslationError("timeout", "CLI 제한 시간 초과")
            if code:
                detail = cli_failure_detail(cli, output, stderr)
                raise TranslationError(classify_cli_failure(detail, cli=cli, model=model), detail)
            if cli == "codex":
                if not response.exists():
                    raise TranslationError("format", "codex의 최종 응답 파일이 없습니다.")
                output = response.read_text(encoding="utf-8")
            elif cli == "antigravity":
                results = _antigravity_results(output)
                if not results:
                    raise TranslationError("format", "antigravity 응답에 결과 이벤트가 없습니다.")
                envelope = results[-1]
                if envelope.get("error"):
                    detail = str(envelope["error"])
                    raise TranslationError(classify_cli_failure(detail, cli=cli, model=model), detail)
                status = envelope.get("status")
                if not status:
                    raise TranslationError("format", "antigravity 응답에 status가 없습니다.")
                if status != "SUCCESS":
                    detail = str(status)
                    raise TranslationError(classify_cli_failure(detail, cli=cli, model=model), detail)
                structured = envelope.get("structured_output")
                if not isinstance(structured, dict):
                    raise TranslationError("format", "antigravity 응답에 structured_output 객체가 없습니다.")
                output = json.dumps(structured, ensure_ascii=False)
            else:
                try:
                    envelope = json.loads(output)
                    if envelope.get("is_error"):
                        detail = str(envelope.get("result") or envelope.get("errors") or envelope)
                        raise TranslationError(classify_cli_failure(detail, cli=cli, model=model), detail)
                    output = json.dumps(envelope["structured_output"], ensure_ascii=False)
                except (ValueError, TypeError, KeyError, AttributeError) as error:
                    raise TranslationError("format", f"claude 응답 형식: {error}") from error
            result = parse_translation_response(output, lines, spoken_language=spoken_language, source=source)
            if len(result) < len(lines):
                result = replace(result, cli_diagnostic=diagnostic())
            return result
        except TranslationError as failure:
            self._signed_in = None
            failure.cli_diagnostic = diagnostic()
            raise
        finally:
            shutil.rmtree(directory)

    def _check_signed_in(self, resolved, cancellation):
        """로그인을 기다리며 멈추는 CLI는 부르기 전에 확인한다. 확인할 수 없으면 그대로 부른다."""
        if not SUBSCRIPTION_CLIS[resolved.cli].waits_for_login or self._signed_in == resolved.path:
            return
        state = detect_login(resolved)
        if cancellation.is_set():
            raise TranslationCancelled
        if state == "logged_out":
            raise TranslationError("authentication", f"{SUBSCRIPTION_CLIS[resolved.cli].executable}에 로그인돼 있지 않습니다.")
        self._signed_in = resolved.path

    def _run(self, arguments, directory, prompt, cancellation, *, cli="codex", managed=False):
        flags = 0
        if sys.platform == "win32":
            from .windows_job import WindowsJob
            flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS | 0x4
        environment = cli_environment(cli, managed=managed)
        try:
            process = subprocess.Popen(arguments, cwd=directory, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                       encoding="utf-8", errors="replace", env=environment, creationflags=flags,
                                       start_new_session=os.name == "posix")
        except FileNotFoundError as error:
            raise TranslationError("missing_cli", str(error)) from error
        with process, ThreadPoolExecutor(max_workers=1, thread_name_prefix="cli-io") as io:
            job = None
            try:
                if sys.platform == "win32":
                    job = WindowsJob()
                    job.attach_and_resume(process.pid)
                if cancellation.is_set():
                    raise TranslationCancelled
                # communicate에 짧은 시간 제한을 걸어 재호출하면 POSIX에서 아직 쓰지 못한
                # 입력이 남고, Windows에서는 입력 쓰기 자체가 막혀 취소를 확인할 수 없다.
                deadline = time.monotonic() + self.timeout
                response = io.submit(process.communicate, input=prompt)
                while True:
                    if cancellation.is_set():
                        raise TranslationCancelled
                    if response.done():
                        output, error = response.result()
                        return output, error, process.returncode
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    wait((response,), timeout=min(remaining, 0.1))
            finally:
                # 파이프를 물려받은 자식까지 먼저 닫아야 입출력 스레드가 끝난다.
                if job:
                    job.close()
                if process.returncode is None:
                    if os.name == "posix":
                        with suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
                    elif process.poll() is None:
                        process.kill()
            output, error = response.result()
            return output, error, None  # 시간 초과 전의 진단 출력도 보존한다.
