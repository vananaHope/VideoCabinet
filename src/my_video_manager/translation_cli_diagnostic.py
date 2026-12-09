"""구독 CLI 공유 로그. 자유 출력에서는 진단 표기와 설정한 모델만 복사한다."""
import ast
from dataclasses import asdict, dataclass
import json
from itertools import islice
import logging
import os
import re
import unicodedata

from .app_logging import SanitizedJsonMessage
from .translation_cli_failure import (
    ACCOUNT_AVAILABILITY, LIMIT_MESSAGES, LIMIT_NAMES, MODEL_REJECTIONS, SIGNED_OUT, classify_cli_failure,
)

_HIDDEN = '[가림]'
_TEXT_LIMIT = 1024
_STDERR_LINES = 8
_INPUT_LIMIT = 4096
CANDIDATE_LIMIT = 16384
_SECRET_NAME = re.compile(r'key|token|secret|password|credential|cookie|auth|pat$', re.I)
_KEY = re.compile(r'(?<![\w-])(?:sk-|hf_|gh[pousr]_|github_pat_|glpat-|xox[baprs]-|ya29\.|AIza|eyJ|1//)[\w.-]+', re.I)
# 인증 값과 로컬 경로를 먼저 제거한다. 경로의 끝을 찾으려고 슬래시 구간을 반복 탐색하지 않는다.
_CREDENTIAL = re.compile(
    r"""(?<![\w-])["']?(?:[\w.-]{0,96}[_-])?(?:api[_-]?key|key|pat|access_token|token|password|secret|authorization|"""
    r"""credential[s]?|cookie|session[_-]?(?:id|key)|refresh)["']?(?:\s*[:=]\s*|\s+(?:is\s+)?)"""
    r"""(?:"[^"\r\n]*(?:"|$)|'[^'\r\n]*(?:'|$)|(?:(?:basic|bearer|token)\s+)?[^\s,;]+)|"""
    r"""\bbearer\s+(?!token\b)[^\s,;"'<>}]+""", re.I)
_PATH = re.compile(r"""(?:\b[A-Z]:(?=\S)|\\\\|/(?:home|Users)/|~[\\/])[^\r\n"'<>]*""", re.I)
_AFTER_PATH = re.compile(
    r'(?:(?:[.:,]\s+|\s+\()HTTP(?:/\d(?:\.\d)?)?\s+[45]\d\d|:\s+(?:not found|quota exceeded))'
    r'(?=$|[\s):;]|[.,](?:\s|$))', re.I)
_VERIFICATION = re.compile(
    r"""\b(?:(?:verification|security|one[-_ ]time|authentication|mfa|2fa)[-_ ]+code|otp)\b"""
    r"""["']?\s*[:=]?\s*["']?\d+(?:[^\S\r\n]+\d+|-\d+)*["']?""", re.I)
# 공백으로 나눈 낱말을 통과시키면 번역문도 재조립된다. 아래 표현 사이의 미확인 본문은 한 구간으로 가린다.
_CLUES = (
    r"you've hit your (?:usage )?limit|upgrade to pro|input token count exceeds(?: the available context)?",
    r"your ai credits balance is too low(?: to continue)?|ai credits are not available for your account until the quota resets",
    r"model is not available because|(?:the model is |model )?temporarily not available for your account",
    r"(?:is )?" + ACCOUNT_AVAILABILITY,
    r"is not available(?: right now)?|please try again later|not retryable",
    r"no capacity available for(?= models/)|no capacity available for model|the model is overloaded|temporarily overloaded",
    r"failed to construct executor|plan model not specified|you must specify a valid model",
    r"select a different model|model unsupported|unsupported model|unavailable model|is not supported",
    r"(?:is )?not recognized as a known model(?: or custom model in settings)?|is not a valid model|invalid model selection",
    r"--model|--effort|conflicts with|has no [\"']?(?:low|medium|high|xhigh|max|redacted)[\"']? effort",
    r"individual quota reached|model quota (?:exceeded|exhausted)",
    r"503 Service Unavailable|models(?=/)",
    r"task-quota exceeded|disk-usage limit reached|too many requests|(?:구독 )?사용량 한도(?:에 도달했습니다|를 초과했습니다)?",
    r"out of (?:extra )?usage|usage_limit_reached|your workspace is out of credits",
    r"session: [1-9][0-9]?-hour limit reached",
    r"invalid bearer token|invalid (?:api[ _.-]?key|token)(?: provided)?|please run /login",
    r"authentication (?:required|failed)|please sign in|login required",
    r"retry in [0-9]{1,3} minutes?(?: \(gRPC [0-9]{1,2}(?:/[0-9]{1,2}){0,3}\))?",
    r"AGY_ERROR|Google error|backend error|server error|request failed|invalid input|still waiting|backend busy",
    r"RESOURCE_EXHAUSTED|UNAVAILABLE|PERMISSION_DENIED|UNAUTHENTICATED|INVALID_ARGUMENT|QUOTA_EXCEEDED|NOT_FOUND",
    r"RATE_LIMIT_EXCEEDED|rate_limit_error|authentication_error|UNKNOWN|SUCCESS|grpc|turn\.failed|turn\.completed",
    r'(?:http(?:/\d(?:\.\d)?)?|(?:status|error)(?: code)?)[\s:="\']*[45][0-9]{2}|(?:code )?[45][0-9]{2}',
    r"model_not_found|(?:unknown|invalid|unsupported|unavailable)[ _](?:model|(?:reasoning[ _.-])?effort)|(?:reasoning[ _.-])?effort|model",
    r"the model schema is not recognized|not available|(?:not a|specify a) valid model", MODEL_REJECTIONS,
    r"(?:do not|don't|never|no) retry|temporar(?:y|ily)|try again|later|retry|resets?|credits?",
    r"ai credits? balance is too low|out of (?:ai )?(?:quota|credits)|resource[_ -]exhausted|exhausted (?:your |the )?quota",
    r"model quota|no capacity available", LIMIT_MESSAGES, LIMIT_NAMES, r"quota",
    r"exceeded (?:your |the )?(?:current )?quota|exceeded|exhausted",
    SIGNED_OUT, r"log in|sign in|login|authenticate|first|required|authentication|unauthorized",
    r"invalid (?:api[ _.\-]?key|token)|api[ _.\-]?key|token|로그인(?:이 필요합니다)?|사용량|구독|한도",
    r"CANCELED|(?:unsupported|invalid|unknown)-\[가림\]|error|failed reading",
)
_PUBLIC = re.compile(r"(?<![\w-])(?a:" + '|'.join(_CLUES) + r")(?![\w-])", re.I)
_URL = re.compile(r"""https?://[^\s<>"')]+""", re.I)
_FIELDS = {'code', 'error_code', 'code_kind', 'retryable', 'status', 'short_error', 'message', 'error', 'type'}
_ENVELOPE_STATUS = {'SUCCESS', 'ERROR', 'CANCELED', 'error', 'turn.failed', 'turn.completed'}
_REASONS = {'RATE_LIMIT_EXCEEDED', 'MODEL_CAPACITY_EXHAUSTED', 'API_KEY_INVALID', 'SERVICE_DISABLED',
            'RESOURCE_EXHAUSTED', 'QUOTA_EXCEEDED'}
_SENSITIVE_CONTEXT = re.compile(
    r"""(?:\b[A-Z]:[\\/]|\\\\|/(?:home|Users)/|~[\\/]|\b(?:key|token|secret|password|auth\w*|cookie|"""
    r"""credential\w*|bearer|verification|refresh|pat)\b|[_-](?:key|token|secret|pat)\b)""", re.I)


def _candidate_chunks(line):
    """긴 자유 문구를 낱말 사이에서 나눈다. 인증값·경로가 경계를 넘을 수 있으면 나머지를 버린다."""
    start = 0
    while len(line) - start > CANDIDATE_LIMIT:
        stop = start + CANDIDATE_LIMIT
        cut = line.rfind(' ', start, stop)
        if cut < start:
            # 공백 없는 장문(경로·키 포함)의 조각을 독립 상태 코드로 읽지 않는다.
            yield _HIDDEN
            end = line.find(' ', stop)
            if end == -1:
                return
            start = end
            continue
        boundary = cut + 1
        # 다음 창에 걸친 한도·인증 문구를 낱말 중간에서 끊지 않는다.
        for clue in _PUBLIC.finditer(line, max(start, cut - 256), min(len(line), cut + 256)):
            if start < clue.start() < boundary < clue.end():
                boundary = clue.start()
                break
        chunk = line[start:boundary]
        yield chunk
        if _SENSITIVE_CONTEXT.search(chunk):
            yield _HIDDEN
            return
        start = boundary
    yield line[start:]


def _verdicts(detail, model):
    return dict(antigravity=classify_cli_failure(detail, cli='antigravity', model=model),
                shared=classify_cli_failure(detail))


@dataclass(frozen=True)
class CliFailureDiagnostic:
    model: str = ''
    exit_code: int | None = None
    status: str = ''
    error: str = ''
    stderr: tuple[str, ...] = ()
    classification_input: str = ''
    input_classifications: dict | None = None

    def log(self, cli, classification, fallback):
        record = dict(cli=cli[:32], **asdict(self), classification=classification[:32], fallback=fallback)
        logging.getLogger(__name__).info(SanitizedJsonMessage('subscription_cli_failure ' + json.dumps(record, ensure_ascii=True)))


def _normal(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


def _mask_path(match):
    path = match[0]
    # 성분 안의 괄호·마침표·쉼표는 이름의 일부다. 마지막 성분 뒤의 진단만 돌려준다.
    last_slash = max(path.rfind('/'), path.rfind('\\'))
    for suffix in _AFTER_PATH.finditer(path):
        if suffix.end() > last_slash:
            return _HIDDEN + path[suffix.start():]
    return _HIDDEN


class _Redactor:
    def __init__(self, prompt, response_content, model):
        self.model = ''
        if isinstance(model, str) and len(model) <= 128 and re.fullmatch(r'[\w][\w.:-]*(?:/[\w][\w.-]*)?', model, re.ASCII):
            filename = model.lower().rsplit('/', 1)[-1]
            if (not _PATH.search(model) and not filename.endswith(('.json', '.pem', '.key', '.env'))
                    and filename not in ('credentials', 'id_rsa', 'id_ed25519')):
                self.model = model
        private = set()
        pending = [response_content]
        instructions, _, data = prompt.partition('\nSUBTITLE_DATA_JSON:\n')
        pending.append(instructions)
        if data:
            pending.append(json.loads(data))
        # 긴 정상 묶음도 검사한다. 비공개 원문을 다 대조할 수 없으면 자유 문구는 가린다.
        remaining = 16 * CANDIDATE_LIMIT
        self.complete = True
        while pending and remaining > 0:
            value = pending.pop()
            remaining -= 1
            if isinstance(value, str):
                if len(value) > remaining:
                    self.complete = False
                    break
                remaining -= len(value)
                private.update(_normal(line) for line in [value, *value.splitlines()] if line.strip())
            elif isinstance(value, (list, tuple, dict)) and len(value) > remaining:
                self.complete = False
                break
            elif isinstance(value, dict):
                pending.extend(v for k, v in value.items() if k not in ('type', 'event', 'id', 'language',
                                                                        'target_language', 'spoken_language'))
            elif isinstance(value, (list, tuple)):
                pending.extend(value)
        self.complete = self.complete and not pending
        self.private = private
        phrases = sorted((s for s in private if len(s) > 2 or not s.isascii()), key=lambda s: (-len(s), s))
        alternatives = []
        for phrase in phrases:
            pattern = r'\s+'.join(map(re.escape, phrase.split()))
            if phrase.isascii() and phrase.isalnum():
                pattern = r'(?<![a-z0-9_])' + pattern + r'(?![a-z0-9_])'
            alternatives.append(pattern)
        self.echo = None
        if self.complete and alternatives:
            self.echo = re.compile('|'.join(alternatives), re.I)
        self.secrets = set()
        self.settings = []
        for name, setting in os.environ.items():
            if not 3 <= len(setting) <= CANDIDATE_LIMIT or setting.casefold() in ('true', 'false', 'yes', 'no', 'off', 'on'):
                continue
            if _SECRET_NAME.search(name):
                self.secrets.add(setting)
            elif len(setting) >= 8 and setting != self.model:
                self.settings.append(re.compile(r'(?<![\w-])' + re.escape(setting) + r'(?![\w-])'))
        if self.model and (_normal(self.model) in private or _KEY.search(self.model)
                           or any(v in self.model for v in self.secrets)
                           or any(pattern.search(self.model) for pattern in self.settings)):
            self.model = ''
        clues = _PUBLIC.pattern
        if self.model:
            # 모델 값은 진단 속에서도 앱이 넘긴 값과 일치할 때만 남긴다.
            clues = r"(?<![\w-])(?:models/)?" + re.escape(self.model) + r"(?![\w-])|" + clues
        self.clues = re.compile(clues, _PUBLIC.flags)

    def text(self, value):
        if not isinstance(value, str) or not value:
            return ''
        if not self.complete or 'SUBTITLE_DATA_JSON' in value:
            return _HIDDEN
        if self.echo:
            candidate = unicodedata.normalize('NFKC', value).replace(r'\"', '"').replace(r"\'", "'")
            label = re.match(r'(?:error|invalid input):\s*', candidate, re.I)
            body_start = label.end() if label else 0

            def mask_echo(match):
                # 단독 한도 진단 또는 오류의 한도 머리말만 보존한다. 인용된 자막은 판정에 관계없이 가린다.
                if match.start() != body_start or not _PUBLIC.fullmatch(match[0]):
                    return _HIDDEN
                tail = candidate[match.end():]
                if (tail.strip() in ('', '.', '!') or tail.startswith(':')) and 'usage_limit' in _verdicts(match[0], self.model).values():
                    return match[0]
                return _HIDDEN

            masked, count = self.echo.subn(mask_echo, candidate)
            if count:
                value = masked
        if len(value) > CANDIDATE_LIMIT:
            return ''.join(self._project(chunk) for chunk in _candidate_chunks(value))
        return self._project(value)

    def _project(self, value):
        for secret in self.secrets:
            if secret not in value:
                continue
            if len(secret) >= 8 or secret == value:
                value = value.replace(secret, _HIDDEN)
            elif re.fullmatch(r'(?:error|message|status)\s*:\s*' + re.escape(secret), value, re.I):
                value = value.replace(secret, _HIDDEN)
        for setting in self.settings:
            if setting.search(value):
                # 설정값과 철자가 겹치는 공개 문구(예: not available)는 원문 판정을 보존한다.
                masked = setting.sub(_HIDDEN, value)
                if _verdicts(masked, self.model) == _verdicts(value, self.model):
                    value = masked
        # 주소의 호스트·사용자 정보·경로에도 콘텐츠가 올 수 있다. 공개 도움말 주소만 복원한다.
        def url(match):
            address = re.split(r'[?#]', match[0], maxsplit=1)[0]
            authority = address.removeprefix('https://')
            host_path = authority.rsplit('@', 1)[-1]
            if host_path in ('openai.com/pricing', 'openai.com/help'):
                return 'https://' + ('[가림]@' if '@' in authority else '') + host_path
            return _HIDDEN

        value = _URL.sub(url, value)
        # 'input token count' 같은 진단 용어에서 token을 값 이름으로 해석하지 않는다.
        def credential(match):
            if match[0].lower() == 'token count':
                return match[0]
            if re.search(r'\binvalid (?:api[ _-]?)?$', value[max(0, match.start()-13):match.start()], re.I):
                # 진단 이름만 남기고 할당된 값은 항상 제거한다.
                label = re.match(r'(?:api[_-]?)?key|token', match[0], re.I)
                if label:
                    tail = match[0][label.end():].lstrip()
                    following = _PUBLIC.match(value, match.end() - len(tail))
                    if tail.lower() in ('.', '·', ';', ',', 'provided') or (following and ' ' in following[0]):
                        return match[0]
                    return label[0] + ' ' + _HIDDEN
            return _HIDDEN

        value = _VERIFICATION.sub(_HIDDEN, value)
        value = _CREDENTIAL.sub(credential, value)
        value = _KEY.sub(_HIDDEN, _PATH.sub(_mask_path, value))
        if not self.model:
            value = re.sub(r'(?<![\w-])(unsupported|invalid|unknown)-[\w-]+', r'\1-[가림]', value, flags=re.I)
        value = re.sub(r'''\bhas no (["']?)(?!low\b|medium\b|high\b|xhigh\b|max\b)[a-z0-9_-]+\1 effort\b''',
                       'has no redacted effort', value, flags=re.I)
        # 위에서 승인한 주소 이외의 자유 텍스트는 절대 출력하지 않는다.
        pieces = []
        end = 0
        for match in self.clues.finditer(value):
            pieces.extend((self.gap(value[end:match.start()]), match[0]))
            end = match.end()
        pieces.append(self.gap(value[end:]))
        public = ''.join(pieces)
        for secret in sorted(self.secrets, key=len, reverse=True):
            if len(secret) >= 8 or secret not in public:
                continue
            masked = public
            if secret.isdecimal():
                # 시간 수 자체가 비밀이면 분류기가 읽는 한도 문구만 남긴다.
                masked = re.sub(r'(?<!\d)' + re.escape(secret) + r'[ -]hour limit\b', 'usage limit', masked, flags=re.I)
            masked = masked.replace(secret, _HIDDEN)
            if _verdicts(masked, self.model) == _verdicts(public, self.model):
                public = masked
        return public

    @staticmethod
    def gap(text):
        if not text:
            return ''
        if re.fullmatch(r'[\s:;.,!·()]*', text):
            return text
        # 주소/연결어를 포함한 검증된 구문만 통과한다.
        if re.fullmatch(r'[:\s]*(?:\[가림\] )?(?:see )?\(?https://(?:\[가림\]@)?openai\.com/(?:help|pricing)\)?[. ]*', text):
            return text
        punctuation = ' \t:;.,!·()'
        left = text[:len(text) - len(text.lstrip(punctuation))]
        right = text[len(text.rstrip(punctuation)):]
        return left + _HIDDEN + right

    def structured(self, value, depth=0):
        if isinstance(value, dict) and depth < 8:
            fields = {}
            for key, item in value.items():
                if key in _FIELDS:
                    if key in ('code', 'error_code') and type(item) is int and 0 <= item <= 599:
                        fields[key] = item
                    elif key == 'retryable' and type(item) is bool:
                        fields[key] = item
                    else:
                        fields[key] = self.structured(item, depth + 1)
            if isinstance(value.get('details'), list):
                reasons = [{'reason': item['reason']} for item in value['details'][:32]
                           if isinstance(item, dict) and isinstance(item.get('reason'), str)
                           and item['reason'] in _REASONS
                           and _normal(item['reason']) not in self.private
                           and not any(secret in item['reason'] for secret in self.secrets)
                           and not any(setting.search(item['reason']) for setting in self.settings)
                           and not _KEY.search(item['reason'])]
                if reasons:
                    fields['details'] = reasons
            return fields
        if isinstance(value, str):
            return self.line(value, depth + 1) if depth < 8 else _HIDDEN
        return _HIDDEN

    def line(self, line, depth=0):
        if 'SUBTITLE_DATA_JSON' in line:
            return _HIDDEN
        start = line.find('{')
        if start < 0:
            return self.text(line)
        prefix, body = line[:start], line[start:]
        try:
            try:
                parsed, end = json.JSONDecoder().raw_decode(body)
                python_repr = False
            except ValueError:
                # 공급자가 낸 JSON과 분류기가 만든 Python dict 표기를 모두 읽는다.
                if len(body) > 1024 * 1024:
                    return self.text(prefix) + _HIDDEN
                parsed = ast.literal_eval(body)
                end = len(body)
                python_repr = True
        except (SyntaxError, ValueError, TypeError, RecursionError):
            return self.text(prefix) + _HIDDEN
        fields = self.structured(parsed, depth)
        if not fields:
            return self.text(prefix) + _HIDDEN
        encoded = repr(fields) if python_repr else json.dumps(fields, ensure_ascii=False)
        if not python_repr:
            compact = json.dumps(fields, ensure_ascii=False, separators=(',', ':'))
            if body[:end] == compact:
                encoded = compact
        tail = body[end:]
        return self.text(prefix) + encoded + (self.line(tail, depth + 1) if tail and depth < 8 else '')


def _bounded_line(line):
    if len(line) <= _TEXT_LIMIT:
        return line
    start = line.find('{')
    if start < 0 or start > _TEXT_LIMIT - 2:
        return line[:_TEXT_LIMIT]
    try:
        fields = json.loads(line[start:])
    except (ValueError, RecursionError):
        return line[:_TEXT_LIMIT]
    # 구조별 예산을 나눠 준다. 배열은 완전한 사유 단위로 줄인다.
    def fit(value, budget, key=''):
        if isinstance(value, str):
            if key in ('error', 'message', 'short_error'):
                return value[:max(0, budget - 2)]
            return value
        if isinstance(value, list):
            result = []
            for item in value:
                size = len(json.dumps(item, ensure_ascii=False)) + 2
                if size > budget - 2:
                    break
                result.append(item)
                budget -= size
            return result
        if isinstance(value, dict):
            result = {}
            keys = sorted(value, key=lambda k: k not in ('code', 'status', 'type', 'error_code'))
            for i, k in enumerate(keys):
                available = budget - len(k) - 8
                if available < 2:
                    break
                child = fit(value[k], available // (len(keys) - i), k)
                size = len(json.dumps({k: child}, ensure_ascii=False))
                if size <= budget:
                    result[k] = child
                    budget -= size
            return result
        return value

    return line[:start] + json.dumps(fit(fields, _TEXT_LIMIT - start - 2), ensure_ascii=False)


def capture_failure(model, code=None, status='', error='', stderr='', prompt='', *, response_content=(),
                    classification_input=''):
    redact = _Redactor(prompt, response_content, model)
    lines = islice((line for line in stderr.splitlines() if line.strip()), _STDERR_LINES)
    diagnostics = tuple(_bounded_line(redact.line(line)) for line in lines)
    reference = _verdicts(classification_input, model) if classification_input else None
    sample = '\n'.join(redact.line(line) for line in classification_input.splitlines())
    bounded = sample[:_INPUT_LIMIT]
    if len(sample) > _INPUT_LIMIT:
        for offset in range(0, len(sample), _INPUT_LIMIT // 2):
            chunk = sample[offset:offset + _INPUT_LIMIT]
            if _verdicts(chunk, redact.model) == reference:
                bounded = chunk
                break
    message = (json.dumps(redact.structured(error), ensure_ascii=False) if isinstance(error, dict)
               else redact.line(error) if isinstance(error, str) else '')
    return CliFailureDiagnostic(
        model=redact.model if redact.model or not model else _HIDDEN, exit_code=code,
        status=(redact._project(status) if status in _ENVELOPE_STATUS else redact.line(status)[:64])
        if isinstance(status, str) else '',
        error=_bounded_line(message), stderr=diagnostics,
        classification_input=bounded, input_classifications=reference,
    )
