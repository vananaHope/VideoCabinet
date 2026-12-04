"""구독 CLI 어댑터. 도구 실행을 요청하지 않고 자막 데이터만 한국어로 번역한다."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from uuid import uuid4
from threading import Event
import time

from .translation import TranslatedLine, TranslationResponse, TranslationCancelled, TranslationError, validate_translation
from .translation_glossary import parse_glossary, prompt_glossary, GLOSSARY_LIMIT, GLOSSARY_TERM_LENGTH

# 선택 화면은 이 목록을 표시한다. CLI가 늘어도 Qt/웹 화면을 고칠 필요가 없다.
from .translation_models import CLI_PROVIDERS, TRANSLATION_CHOICES

TRANSLATION_CLI_CHOICES = TRANSLATION_CHOICES
CLI_EXECUTABLES = {
    "codex": "codex",
    "claude": "claude",
    "antigravity": "agy",
}
ANTIGRAVITY_SETTINGS = {
    "agentMode": "",
    "toolPermission": "strict",
    "allowNonWorkspaceAccess": False,
    "enableTerminalSandbox": True,
    "disableSlashCommands": True,
    "modelProvider": "",
    "permissions": {
        "allow": [],
        "ask": [],
        "deny": [
            "command(*)",
            "read_file(*)",
            "write_file(*)",
            "read_url(*)",
            "execute_url(*)",
            "download_url(*)",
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
    try:
        data = json.loads(output)
        if (not isinstance(data, dict) or 'lines' not in data or set(data) - {'lines', 'glossary'}
                or not isinstance(data['lines'], list)):
            raise ValueError("lines 배열이 필요합니다.")
        result = tuple(TranslatedLine(**line) for line in data["lines"])
        return TranslationResponse(validate_translation(lines, result, spoken_language=spoken_language, source=source), parse_glossary(data.get('glossary')))
    except (ValueError, TypeError, KeyError) as error:
        raise TranslationError("format", str(error)) from error


def classify_cli_failure(output: str) -> str:
    """실패 진단만 전달한다. 성공한 번역 텍스트는 한도 판정에 넣지 않는다."""
    lowered = output.lower()
    if re.search(r"(?:model|reasoning.effort|effort).{0,100}(?:not found|not available|not supported|unsupported|invalid|does not exist|not have access|not recognized|conflicts? with)|"
                 r"(?:unknown|invalid|unsupported|unavailable).{0,40}(?:model|effort)|"
                 r"has no [\"']?[a-z0-9_-]+[\"']? effort|model_not_found", lowered):
        return "configuration"
    subscription_limit = r"(?:usage|session|weekly|daily|monthly(?: spend)?|\d+[ -]hour|opus|sonnet|workspace credit)"
    if re.search(r"usage[_ -]limit|rate[_ -]limit|quota[_ -](?:exceeded|exhausted)|resource[_ -]exhausted|"
                 rf"(?:hit|reached|exceeded) (?:your |the )?{subscription_limit} limit\b|"
                 rf"\b{subscription_limit} limit (?:reached|exceeded)\b|"
                 # Claude의 알려진 짧은 계정 안내만 유지하고 일반적인 'the limit'는 받지 않는다.
                 r"\byou've hit your limit(?:[.!·\r\n]|$)|"
                 r"\bout of (?:extra )?usage\b|\bout of (?:ai )?(?:quota|credits)\b|"
                 r"exceeded (?:your |the )?(?:current )?quota\b|\bmodel quota\b.{0,20}\b(?:exceeded|exhausted)\b|"
                 r"\byour workspace is out of credits\b|too many requests|"
                 r"\b(?:http(?:/\d(?:\.\d)?)?|status(?: code)?|error(?: code)?)[\s:\"'=]*429\b|"
                 r"사용량.{0,12}한도|구독.{0,12}한도", lowered):
        return "usage_limit"
    if re.search(r"not (?:logged|signed) in|(?:login|log in|sign in|authenticate).{0,20}(?:required|first)|"
                 r"authentication|unauthenticated|unauthorized|invalid.{0,10}(?:api.?key|token)|\b401\b|로그인", lowered):
        return "authentication"
    return "other"


def _antigravity_results(output: str) -> list[dict]:
    def extract(payload):
        if not isinstance(payload, dict):
            return None
        if "event" in payload:
            if payload.get("event") == "result" and isinstance(payload.get("result"), dict):
                return payload["result"]
            return None
        if any(key in payload for key in ("status", "error", "structured_output")):
            return payload
        return None

    results = []
    for line in output.splitlines():
        try:
            item = extract(json.loads(line))
        except ValueError:
            continue
        if item is not None:
            results.append(item)
    if not results:
        try:
            item = extract(json.loads(output))
        except ValueError:
            item = None
        if item is not None:
            results.append(item)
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
        for result in _antigravity_results(output):
            if result.get("error") or (result.get("status") and result.get("status") != "SUCCESS"):
                diagnostics.append(str(result.get("error") or result.get("status") or result))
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


class SubscriptionCLITranslator:
    def __init__(self, data_directory: Path, *, commands=None, timeout=180):
        self.directory = Path(data_directory).resolve() / "translation-temp"
        # command 주입은 가짜 프로세스로 어댑터 계약을 확인할 때도 쓴다.
        self.commands = commands
        self.timeout = timeout

    def translate(self, lines, spoken_language, *, cli="codex", cancellation=None, model="", effort="",
                  context=(), glossary=(), source=TRANSCRIPT):
        cancellation = cancellation if cancellation is not None else Event()
        if cancellation.is_set():
            raise TranslationCancelled
        if cli not in CLI_PROVIDERS:
            raise ValueError("지원하지 않는 번역 CLI입니다.")
        command = self.commands.get(cli) if self.commands is not None else None
        if command is None:
            executable_name = CLI_EXECUTABLES[cli]
            executable = shutil.which(executable_name)
            if not executable:
                raise TranslationError("missing_cli", f"{executable_name} 실행 파일을 PATH에서 찾을 수 없습니다.")
            command = (executable,)
        self.directory.mkdir(parents=True, exist_ok=True)
        directory = self.directory / f"{cli}-{uuid4().hex}"
        directory.mkdir()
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
            if effort:
                if cli == "codex":
                    arguments[-1:-1] = ["-c", "model_reasoning_effort=" + effort]
                else:
                    arguments.extend(["--effort", effort])
            output, error, code = self._run(arguments, directory, stdin_payload, cancellation)
            if code:
                detail = cli_failure_detail(cli, output, error)
                raise TranslationError(classify_cli_failure(detail), detail)
            if cli == "codex":
                if not response.exists():
                    raise TranslationError("format", "codex의 최종 응답 파일이 없습니다.")
                output = response.read_text(encoding="utf-8")
            elif cli == "antigravity":
                results = _antigravity_results(output)
                if not results:
                    raise TranslationError("format", "antigravity 응답에 결과 이벤트가 없습니다.")
                envelope = results[-1]
                if envelope.get("error") or envelope.get("status") != "SUCCESS":
                    detail = str(envelope.get("error") or envelope.get("status") or envelope)
                    raise TranslationError(classify_cli_failure(detail), detail)
                structured = envelope.get("structured_output")
                if not isinstance(structured, dict):
                    raise TranslationError("format", "antigravity 응답에 structured_output 객체가 없습니다.")
                output = json.dumps(structured, ensure_ascii=False)
            else:
                try:
                    envelope = json.loads(output)
                    if envelope.get("is_error"):
                        detail = str(envelope.get("result") or envelope.get("errors") or envelope)
                        raise TranslationError(classify_cli_failure(detail), detail)
                    output = json.dumps(envelope["structured_output"], ensure_ascii=False)
                except (ValueError, TypeError, KeyError, AttributeError) as error:
                    raise TranslationError("format", f"claude 응답 형식: {error}") from error
            return parse_translation_response(output, lines, spoken_language=spoken_language, source=source)
        finally:
            shutil.rmtree(directory)

    def _run(self, arguments, directory, prompt, cancellation):
        job, process = None, None
        try:
            flags = 0
            if sys.platform == "win32":
                from .windows_job import WindowsJob
                job = WindowsJob()
                flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS | 0x4
            environment = {**os.environ, "PYTHONIOENCODING": "utf-8"}
            # 별도 API 과금 대신 설치된 CLI의 구독 로그인을 사용한다.
            for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
                environment.pop(name, None)
            try:
                process = subprocess.Popen(arguments, cwd=directory, stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                           encoding="utf-8", errors="replace", env=environment, creationflags=flags)
            except FileNotFoundError as error:
                raise TranslationError("missing_cli", str(error)) from error
            if job:
                job.attach_and_resume(process.pid)
            deadline = time.monotonic() + self.timeout
            first = True
            while True:
                if cancellation.is_set():
                    raise TranslationCancelled
                if time.monotonic() >= deadline:
                    raise TranslationError("timeout", "CLI 제한 시간 초과")
                try:
                    output, error = process.communicate(input=prompt if first else None, timeout=0.1)
                    if cancellation.is_set():
                        raise TranslationCancelled
                    return output, error, process.returncode
                except subprocess.TimeoutExpired:
                    first = False
        finally:
            if job:
                job.close()
            if process:
                if process.poll() is None:
                    process.kill()
                process.communicate()
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream:
                        stream.close()
