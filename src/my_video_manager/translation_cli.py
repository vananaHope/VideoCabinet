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
from .translation_models import CLI_PROVIDERS, TRANSLATION_CHOICES, has_effort_suffix

TRANSLATION_CLI_CHOICES = TRANSLATION_CHOICES
CLI_EXECUTABLES = {
    "codex": "codex",
    "claude": "claude",
    "antigravity": "agy",
}
SHARED_BLOCKED_ENV_NAMES = frozenset((
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
))
ANTIGRAVITY_BLOCKED_ENV_NAMES = frozenset((
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "AGY_ADC_AUTH",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_QUOTA_PROJECT",
    "GOOGLE_GEMINI_BASE_URL",
    "CLOUD_CODE_URL",
    "JETSKI_SERVICE_ENDPOINT_URL",
    "JETSKI_OAUTH_TOKEN",
))
ANTIGRAVITY_BLOCKED_ENV_PREFIXES = ("AGY_LLM_GATEWAY_",)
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
    try:
        data = json.loads(output)
        if (not isinstance(data, dict) or 'lines' not in data or set(data) - {'lines', 'glossary'}
                or not isinstance(data['lines'], list)):
            raise ValueError("lines 배열이 필요합니다.")
        result = tuple(TranslatedLine(**line) for line in data["lines"])
        return TranslationResponse(validate_translation(lines, result, spoken_language=spoken_language, source=source), parse_glossary(data.get('glossary')))
    except (ValueError, TypeError, KeyError) as error:
        raise TranslationError("format", str(error)) from error


# agy 진단의 gRPC 상태 이름. 대문자 그대로일 때만 상태로 읽는다.
_ANTIGRAVITY_STATUS_NAMES = {
    "UNAVAILABLE": 503, "RESOURCE_EXHAUSTED": 429, "QUOTA_EXCEEDED": 429, "INVALID_ARGUMENT": 400,
    "NOT_FOUND": 404, "PERMISSION_DENIED": 403, "UNAUTHENTICATED": 401,
}
_ANTIGRAVITY_STATUS_LINE = (
    # UNAVAILABLE (code 503): … / RESOURCE_EXHAUSTED (429): …
    re.compile(r"[A-Z][A-Z_]{2,}\s*\(\s*(?:code\s*)?(\d{3})\s*\)"),
    # UNAVAILABLE: … (code 503) — agy의 둘째 오류 형식
    re.compile(r"[A-Z][A-Z_]{2,}:.*\(\s*code\s*(\d{3})\s*\)\W*$"),
    # HTTP 503 … / HTTP/1.1 429: …
    re.compile(r"(?i:http)(?:/\d(?:\.\d)?)?[\s:=]+(\d{3})\b"),
    # 503 Service Unavailable …
    re.compile(r"(\d{3}) [A-Z][a-z]"),
)
# 거부어는 낱말일 때만 읽는다. 하이픈으로 이어진 모델 이름 속 조각(invalid-model, unsupported-preview)은 거부어가 아니다.
_ANTIGRAVITY_REJECTION = re.compile(
    r"(?:model|reasoning.effort|effort).{0,100}(?<![\w-])(?:not found|not supported|unsupported|invalid|does not exist|"
    r"not have access|not recognized|conflicts? with|not specified)(?![\w-])|"
    r"(?<![\w-])(?:unknown|invalid|unsupported)[ _](?:model|effort)\b|\bnot a valid model\b|\bspecify a valid model\b|"
    r"has no [\"']?[a-z0-9_-]+[\"']? effort|model_not_found")
_ANTIGRAVITY_ACCOUNT_REJECTION = re.compile(
    r"(?:model|effort).{0,100}\bnot available (?:for|to|on|in) (?:your|this) "
    r"(?:account|plan|tier|subscription|project|organization)\b")
_ANTIGRAVITY_NOT_TEMPORARY = re.compile(r"\b(?:do not|don't|never) retry\b|\bnot retryable\b|\bno retry\b")
_ANTIGRAVITY_TEMPORARY = re.compile(r"temporar|try again|\blater\b|\bretry\b|\breset|\bquota|\bcredits?\b")
# 계정의 AI 크레딧 잔액 부족을 명시하는 문구는 상태 코드(503·403 등)보다 먼저 한도다.
_ANTIGRAVITY_CREDITS = re.compile(r"\bai credits? balance is too low\b|\bout of ai credits\b")
_ANTIGRAVITY_USAGE = re.compile(
    r"resource[_ -]exhausted|your ai credits balance is too low|"
    r"exhausted (?:your |the )?quota\b|\bindividual quota reached\b|"
    r"\bout of (?:ai )?(?:quota|credits)\b|\bmodel quota\b.{0,20}\b(?:exceeded|exhausted)\b")


def _mask_model(output: str, model: str) -> str:
    """앱이 넘긴 모델 문자열과 정확히 같은 토큰만 판정용 사본에서 가린다(원문·상태어는 그대로)."""
    if not isinstance(model, str) or not model.strip():
        return output
    # 뒤에 붙은 문장부호(. : , 등)는 이름의 일부가 아니다. 문장부호 뒤에 글자가 이어질 때만 같은 토큰으로 본다.
    return re.sub(rf"(?<![\w.:-]){re.escape(model)}(?![\w-]|[.:/][\w-])", "<model>", output, flags=re.IGNORECASE)


def _antigravity_diagnosis(text: str) -> str:
    """사람이 읽는 진단만 남긴다. stderr의 `AGY_ERROR: {...}` 줄은 JSON으로 읽어 메시지만 쓰고,
    `retryable` 같은 필드 이름·값은 일시성 근거로 쓰지 않는다(상태는 `_antigravity_status`가 따로 읽는다)."""
    lines = []
    for line in text.split("\n"):
        match = re.match(r"\s*agy_error:\s*(\{.*\})\s*$", line, flags=re.IGNORECASE)
        if not match:
            lines.append(line)
            continue
        try:
            payload = json.loads(match[1])
        except ValueError:
            continue
        if isinstance(payload, dict):
            lines.append(str(payload.get("short_error") or payload.get("message") or ""))
    return "\n".join(lines)


def _antigravity_status(text: str) -> int | None:
    """구조화 필드 → 줄 머리 상태 표기 → 상태 필드·줄 머리의 gRPC 이름 순으로 HTTP 상태를 찾는다.
    문장 중간이나 리소스 경로 속 숫자(models/custom-code:429)는 상태로 읽지 않는다."""
    if match := re.search(r"[\"']code[\"']\s*:\s*(\d{3})\b", text):
        return int(match[1])
    lines = [re.sub(r"^(?:error|agy_error):\s*", "", line.strip(), flags=re.IGNORECASE) for line in text.split("\n")]
    for line in lines:
        for pattern in _ANTIGRAVITY_STATUS_LINE:
            if match := pattern.match(line):
                return int(match[1])
    if (match := re.search(r"[\"']status[\"']\s*:\s*[\"']([A-Z_]+)[\"']", text)) and match[1] in _ANTIGRAVITY_STATUS_NAMES:
        return _ANTIGRAVITY_STATUS_NAMES[match[1]]
    for line in lines:
        if (match := re.match(r"([A-Z][A-Z_]{2,})\b", line)) and match[1] in _ANTIGRAVITY_STATUS_NAMES:
            return _ANTIGRAVITY_STATUS_NAMES[match[1]]
    return None


def _antigravity_failure(text: str) -> str | None:
    """판정 순서: 무조건부 모델·강도 거부 → AI 크레딧 잔액 부족 → 상태 429·503
    → (상태가 없을 때) 한도·용량 문구. 나머지는 공용 규칙."""
    lowered = _antigravity_diagnosis(text).lower()
    temporary = _ANTIGRAVITY_TEMPORARY.search(_ANTIGRAVITY_NOT_TEMPORARY.sub(" ", lowered))
    if _ANTIGRAVITY_REJECTION.search(lowered) or (_ANTIGRAVITY_ACCOUNT_REJECTION.search(lowered) and not temporary):
        return "configuration"
    if _ANTIGRAVITY_CREDITS.search(lowered):
        return "usage_limit"
    status = _antigravity_status(text)
    if status == 429:
        return "usage_limit"
    if status == 503:
        return "other"
    if status is None and _ANTIGRAVITY_USAGE.search(lowered):
        return "usage_limit"
    if status is None and re.search(r"\bno capacity available\b", lowered):
        return "other"
    return None


def classify_cli_failure(output: str, *, cli: str | None = None, model: str = "") -> str:
    """실패 진단만 전달한다. 성공한 번역 텍스트는 한도 판정에 넣지 않는다.
    `model`은 antigravity에서만 판정용 사본의 모델 이름을 가리는 데 쓴다."""
    lowered = output.lower()
    if cli == "antigravity":
        masked = _mask_model(output, model)
        if kind := _antigravity_failure(masked):
            return kind
        lowered = masked.lower()
    if re.search(r"(?:model|reasoning.effort|effort).{0,100}(?:not found|not available|not supported|unsupported|invalid|does not exist|not have access)|"
                 r"(?:unknown|invalid|unsupported|unavailable).{0,40}(?:model|effort)|model_not_found", lowered):
        return "configuration"
    subscription_limit = r"(?:usage|session|weekly|daily|monthly(?: spend)?|\d+[ -]hour|opus|sonnet|workspace credit)"
    if re.search(r"usage[_ -]limit|rate[_ -]limit|quota[_ -](?:exceeded|exhausted)|"
                 rf"(?:hit|reached|exceeded) (?:your |the )?{subscription_limit} limit\b|"
                 rf"\b{subscription_limit} limit (?:reached|exceeded)\b|"
                 # Claude의 알려진 짧은 계정 안내만 유지하고 일반적인 'the limit'는 받지 않는다.
                 r"\byou've hit your limit(?:[.!·\r\n]|$)|"
                 r"\bout of (?:extra )?usage\b|exceeded (?:your |the )?(?:current )?quota\b|"
                 r"\byour workspace is out of credits\b|too many requests|"
                 r"\b(?:http(?:/\d(?:\.\d)?)?|status(?: code)?|error(?: code)?)[\s:\"'=]*429\b|"
                 r"사용량.{0,12}한도|구독.{0,12}한도", lowered):
        return "usage_limit"
    if cli == "antigravity" and re.search(r"\bunauthenticated\b", lowered):
        return "authentication"
    if re.search(r"not (?:logged|signed) in|(?:login|log in|sign in|authenticate).{0,20}(?:required|first)|"
                 r"authentication|unauthorized|invalid.{0,10}(?:api.?key|token)|\b401\b|로그인", lowered):
        return "authentication"
    return "other"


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
        model = model if isinstance(model, str) else ""
        effort = effort if isinstance(effort, str) else ""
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
            if effort and not (cli == "antigravity" and has_effort_suffix(model)):
                if cli == "codex":
                    arguments[-1:-1] = ["-c", "model_reasoning_effort=" + effort]
                else:
                    arguments.extend(["--effort", effort])
            output, error, code = self._run(arguments, directory, stdin_payload, cancellation, cli=cli)
            if code:
                detail = cli_failure_detail(cli, output, error)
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
            return parse_translation_response(output, lines, spoken_language=spoken_language, source=source)
        finally:
            shutil.rmtree(directory)

    def _run(self, arguments, directory, prompt, cancellation, *, cli="codex"):
        job, process = None, None
        try:
            flags = 0
            if sys.platform == "win32":
                from .windows_job import WindowsJob
                job = WindowsJob()
                flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS | 0x4
            environment = {**os.environ, "PYTHONIOENCODING": "utf-8"}
            # 공급자별로 의도치 않은 API 키·ADC·게이트웨이 환경변수만 제거한다.
            blocked_names = (SHARED_BLOCKED_ENV_NAMES | ANTIGRAVITY_BLOCKED_ENV_NAMES
                             if cli == "antigravity" else SHARED_BLOCKED_ENV_NAMES)
            blocked_prefixes = ANTIGRAVITY_BLOCKED_ENV_PREFIXES if cli == "antigravity" else ()
            for name in list(environment):
                upper = name.upper()
                if upper in blocked_names or (blocked_prefixes and upper.startswith(blocked_prefixes)):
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
