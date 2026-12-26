"""OpenAI 호환 Chat Completions API 번역 어댑터. 표준 라이브러리만 쓰고 설정·UI와는 연결하지 않는다."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import http.client
import ipaddress
import json
import re
import socket
from threading import Event, Thread
import time
from typing import Callable, Mapping, Protocol
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import (HTTPHandler, HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request,
                            build_opener)

from .api_key_store import ApiKey, ApiKeyStoreError
from .app_logging import safe_detail
from .app_version import current_version
from .translation import TranslationCancelled, TranslationError, TranslationResponse
from .translation_cli import parse_translation_response, translation_prompt, translation_schema
from .translation_source import TRANSCRIPT


LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
CONNECT_TIMEOUT = 10
MODELS_TIMEOUT = 30
BODY_LIMIT = 4 * 1024 * 1024
MAX_RETRIES = 3
MAX_RETRY_DELAY = 60
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
STATUS_KINDS = {401: "api_key_rejected", 403: "api_key_rejected", 404: "not_found",
                408: "response_timeout", 429: "usage_limit"}
STATUS_CLASS_KINDS = {3: "request_rejected", 4: "request_rejected", 5: "server"}
# 전송 실패는 (kind, detail)로만 스레드 밖에 전한다.
_UNREACHABLE = ("connection", "서버에 연결하지 못했습니다.")
_TIMED_OUT = ("response_timeout", "서버 응답 시간이 초과되었습니다.")
_TOO_LARGE = ("format", "응답이 4 MiB를 넘었습니다.")
_SEGMENT = re.compile(r"[A-Za-z0-9._~-]+")
_VERSION_SEGMENT = re.compile(r"v\d+[a-z0-9]*")
# Gemini는 잘못된 키에 401이 아니라 400을 준다.
_INVALID_KEY = re.compile(r"api[ _]key[ _](?:not[ _]valid|invalid)|(?:invalid|incorrect)[ _]api[ _]key", re.IGNORECASE)


@dataclass(frozen=True)
class ApiEndpoint:
    base_url: str  # 끝 슬래시 없는 정규화된 주소
    local: bool  # 이 PC의 loopback 서버. 평문 HTTP와 키 없는 요청을 허용한다.

    @property
    def origin(self) -> str:
        """API 키를 나눠 쓰는 단위인 서버(scheme·host·port)."""
        parts = urlsplit(self.base_url)
        return f"{parts.scheme}://{parts.netloc}"


def parse_base_url(text: str) -> ApiEndpoint:
    """해석한 부분으로 주소를 다시 만든다. 오류 문구에는 입력을 넣지 않는다(키가 섞였을 수 있다)."""
    text = text.strip() if isinstance(text, str) else ""
    parts = None
    if text.isascii() and not any(c.isspace() or not c.isprintable() or c in "\\%?#@" for c in text):
        try:
            parts = urlsplit(text)
            parts.port  # 숫자가 아니거나 범위 밖인 포트는 ValueError
        except ValueError:
            parts = None
    host = (parts.hostname or "") if parts else ""
    if ":" in host:
        try:
            host = "[" + ipaddress.IPv6Address(host).compressed + "]"
        except ValueError:
            host = ""
    segments = [segment for segment in parts.path.split("/") if segment] if parts else []
    if (not re.fullmatch(r"[a-z0-9.-]+|\[[0-9a-f:.]+\]", host) or parts.port == 0
            or any(not _SEGMENT.fullmatch(segment) or segment in (".", "..") for segment in segments)):
        raise ValueError("Base URL 형식이 올바르지 않습니다. 공백, 사용자 정보, 쿼리, 조각(#), %는 넣을 수 없습니다.")
    local = host.strip("[]") in LOOPBACK_HOSTS
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        raise ValueError("Base URL은 https://여야 합니다. http://는 localhost, 127.0.0.1, [::1]에만 쓸 수 있습니다.")
    if not any(_VERSION_SEGMENT.fullmatch(segment) for segment in segments):
        segments.append("v1")
    default_port = {"http": 80, "https": 443}[parts.scheme]
    netloc = host + (f":{parts.port}" if parts.port not in (None, default_port) else "")
    return ApiEndpoint(f"{parts.scheme}://{netloc}/" + "/".join(segments), local)


def _error(kind: str, detail: str, *, status: int | None = None, message: str = "",
           key: ApiKey | None = None) -> TranslationError:
    """모든 어댑터 오류를 여기서 만든다. 서버 문구는 키·인증 값을 가리고 줄인 뒤에만 담는다."""
    if key is not None:
        for form in {key.reveal(), json.dumps(key.reveal())[1:-1]}:
            message = message.replace(form, "[가림]")
    message = " ".join(safe_detail(message).split())
    if len(message) > 160:
        message = message[:159] + "…"
    if status is not None:
        detail += f" (HTTP {status}" + (f": {message}" if message else "") + ")"
    return TranslationError(kind, detail)


@dataclass(frozen=True)
class HTTPResponse:
    status: int
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)  # 소문자 이름
    body: bytes = field(default=b"", repr=False)


class HTTPTransport(Protocol):
    def request(self, method: str, url: str, *, headers: Mapping[str, str], body: bytes | None,
                timeout: float, cancellation: Event) -> HTTPResponse: ...


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _shutdown(sock):
    try:
        # TLS 소켓도 OS 수준에서 끊는다. 다른 스레드의 recv가 바로 깨어난다.
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass


class UrllibTransport:
    """리다이렉트를 따라가지 않고 TLS 검증은 urllib 기본값을 쓴다. loopback은 프록시를 거치지 않는다.

    요청은 데몬 스레드에서 돌고, 취소·제한 시간이면 연결된 소켓을 끊어 로컬 서버의 생성도 멈춘다.
    """

    def request(self, method, url, *, headers, body, timeout, cancellation):
        sockets, result, done, stopped = [], [], Event(), Event()

        def track(connection):
            connection.sock.settimeout(timeout)
            sockets.append(connection.sock)
            if stopped.is_set():
                _shutdown(connection.sock)

        class Connection(http.client.HTTPConnection):
            def connect(self):
                super().connect()
                track(self)

        class TLSConnection(http.client.HTTPSConnection):
            def connect(self):
                super().connect()
                track(self)

        class Plain(HTTPHandler):
            def http_open(self, req):
                return self.do_open(Connection, req)

        class TLS(HTTPSHandler):
            def https_open(self, req):
                return self.do_open(TLSConnection, req, context=self._context)

        def run():
            proxies = [ProxyHandler({})] if urlsplit(url).hostname in LOOPBACK_HOSTS else []
            try:
                opener = build_opener(*proxies, _NoRedirect(), Plain(), TLS())
                try:
                    response = opener.open(Request(url, data=body, headers=dict(headers), method=method),
                                           timeout=min(timeout, CONNECT_TIMEOUT))
                except HTTPError as error:
                    response = error
                with response:
                    data = response.read(BODY_LIMIT + 1)
                    result.append(HTTPResponse(response.status, {k.lower(): v for k, v in response.headers.items()},
                                               data) if len(data) <= BODY_LIMIT else _TOO_LARGE)
            except Exception as error:
                # 원래 예외·traceback·키는 스레드 밖으로 내보내지 않는다.
                timed_out = isinstance(getattr(error, "reason", error), TimeoutError)
                result.append(_TIMED_OUT if sockets and timed_out else _UNREACHABLE)
            finally:
                done.set()

        deadline = time.monotonic() + timeout
        Thread(target=run, name="openai-compatible-http", daemon=True).start()
        try:
            while not done.wait(0.05):
                if cancellation.is_set():
                    raise TranslationCancelled
                if time.monotonic() >= deadline:
                    result.append(_TIMED_OUT if sockets else _UNREACHABLE)
                    break
        finally:
            stopped.set()
            for sock in tuple(sockets):
                _shutdown(sock)
        if cancellation.is_set():
            raise TranslationCancelled
        if isinstance(result[0], tuple):
            raise _error(*result[0])
        return result[0]


def _json(body):
    try:
        return json.loads(body)
    except (ValueError, TypeError, RecursionError):
        return None


def _failure(response, data):
    """200 안의 error 객체(OpenRouter)도 실패다."""
    error = data[0] if isinstance(data, list) and len(data) == 1 else data
    error = error.get("error", error) if isinstance(error, dict) else error
    if 200 <= response.status < 300:
        if not (isinstance(data, dict) and isinstance(data.get("error"), dict) and "choices" not in data):
            return None
        code = error.get("code")
        status = code if type(code) is int and 400 <= code <= 599 else None
    else:
        status = response.status
    if isinstance(error, dict):
        message = error.get("message") or json.dumps(error, ensure_ascii=False)
    else:
        message = error if isinstance(error, str) else response.body.decode("utf-8", errors="replace")
    return status, str(message)


def _kind(status, body):
    if status is None:
        return "request_rejected"
    if status == 400 and _INVALID_KEY.search(body.decode("utf-8", errors="replace")):
        return "api_key_rejected"
    return STATUS_KINDS.get(status) or STATUS_CLASS_KINDS.get(status // 100, "request_rejected")


def _status_error(kind, status, message, key, response):
    detail = ("리다이렉트는 따라가지 않습니다. Base URL을 확인하세요." if 300 <= response.status < 400
              else "서버가 요청을 처리하지 못했습니다.")
    return _error(kind, detail, status=status or response.status, message=message, key=key)


def _retry_delay(headers, attempt, now):
    value = headers.get("retry-after", "").strip()
    seconds = None
    if re.fullmatch(r"\d+", value):
        seconds = int(value)
    else:
        try:
            seconds = (parsedate_to_datetime(value) - now).total_seconds()
        except (TypeError, ValueError, IndexError, OverflowError):
            pass
    return 2.0 ** (attempt + 1) if seconds is None else min(max(seconds, 0), MAX_RETRY_DELAY)


def _unfence(content):
    content = re.sub(r"(?s)^\s*<think>.*?</think>", "", content).strip()
    if content.startswith("{"):
        return content
    fenced = re.search(r"(?si)```(?:json)?[ \t]*\r?\n(.*?)```", content)
    return fenced[1] if fenced else content


@dataclass(frozen=True)
class ConnectionCheck:
    status: str  # connected, models_unsupported 또는 TranslationError kind
    models: tuple[str, ...] = ()
    detail: str = ""


class OpenAICompatibleTranslator:
    """키 공급자는 요청 직전마다 부르므로 키 저장·교체·삭제가 다음 요청부터 적용된다.

    pace는 재시도와 폴백을 포함한 번역 요청마다 키를 읽기 전에 불러 요청 간격을 둔다.
    parameters는 번역 요청 본문에 더할 값(temperature 등)이다.
    """

    def __init__(self, endpoint: ApiEndpoint, key_provider: Callable[[], ApiKey | None], *,
                 transport: HTTPTransport | None = None, timeout: float = 180, clock=None,
                 pace: Callable[[Event], None] = lambda cancellation: None,
                 parameters: Mapping[str, object] | None = None):
        self.endpoint, self._key_provider = endpoint, key_provider
        self._transport = transport if transport is not None else UrllibTransport()
        self._timeout, self._pace, self._parameters = timeout, pace, dict(parameters or {})
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._user_agent = f"VideoCabinet/{current_version()}"
        self._prompt_only_models: set[str] = set()

    def _send(self, method, path, payload, cancellation, timeout):
        if cancellation.is_set():
            raise TranslationCancelled
        key, failed = None, False
        try:
            key = self._key_provider()
        except ApiKeyStoreError:
            failed = True
        if failed:
            raise _error("api_key_storage", "저장된 API 키를 읽지 못했습니다.")
        if key is None and not self.endpoint.local:
            raise _error("api_key_missing", "원격 서버에는 API 키가 필요합니다.")
        headers = {"User-Agent": self._user_agent, "Accept": "application/json"}
        if key is not None:
            headers["Authorization"] = "Bearer " + key.reveal()
        if payload is not None:
            headers["Content-Type"] = "application/json"
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        response = self._transport.request(method, self.endpoint.base_url + path, headers=headers,
                                           body=body, timeout=timeout, cancellation=cancellation)
        return response, key

    def translate(self, lines, spoken_language, *, cli="", cancellation=None, model="", effort="",
                  context=(), glossary=(), source=TRANSCRIPT) -> TranslationResponse:
        # 추론 강도 이름은 서버마다 달라 보내지 않는다.
        cancellation = cancellation if cancellation is not None else Event()
        if not isinstance(model, str) or not model.strip():
            raise _error("configuration", "모델 이름이 비어 있습니다.")
        prompt = (translation_prompt(lines, spoken_language, context=context, glossary=glossary, source=source)
                  + "\nOUTPUT_JSON_SCHEMA:\n" + json.dumps(translation_schema(lines), ensure_ascii=False)
                  + '\nReturn a json object only. Example: {"lines": [{"id": "target id", "text": "번역"}], '
                    '"glossary": []}.')
        payload = {"model": model, "messages": [{"role": "user", "content": prompt}], "stream": False,
                   **self._parameters}
        json_mode, retries = model not in self._prompt_only_models, 0
        while True:
            self._pace(cancellation)
            response, key = self._send("POST", "/chat/completions",
                                       {**payload, "response_format": {"type": "json_object"}} if json_mode
                                       else payload, cancellation, self._timeout)
            data = _json(response.body)
            failure = _failure(response, data)
            if failure is None:
                if not json_mode:
                    self._prompt_only_models.add(model)
                break
            status, message = failure
            kind = _kind(status, response.body)
            if json_mode and status == 400 and kind == "request_rejected":
                json_mode = False
                continue
            if status in RETRYABLE_STATUSES and retries < MAX_RETRIES:
                delay = _retry_delay(response.headers, retries, self._clock())
                retries += 1
                if cancellation.wait(delay):
                    raise TranslationCancelled
                continue
            raise _status_error(kind, status, message, key, response)
        choice = content = None
        try:
            choice = data["choices"][0]
            content = choice["message"]["content"]
        except (TypeError, KeyError, IndexError):
            pass
        result = None
        if isinstance(content, str):
            try:
                result = parse_translation_response(_unfence(content), lines,
                                                    spoken_language=spoken_language, source=source)
            except (TranslationError, RecursionError):
                pass
        if result is None:
            cut = isinstance(choice, dict) and choice.get("finish_reason") == "length"
            raise _error("format", "응답이 길이 제한으로 잘렸습니다." if cut else "응답이 번역 JSON 형식이 아닙니다.")
        return result

    def list_models(self, *, cancellation: Event | None = None) -> tuple[str, ...] | None:
        """모델 ID 목록. 목록 API가 없는 서버는 None이다(모델 ID를 직접 입력한다). 재시도하지 않는다."""
        response, key = self._send("GET", "/models", None, cancellation if cancellation is not None else Event(),
                                   min(self._timeout, MODELS_TIMEOUT))
        if response.status in (404, 405, 501):
            return None
        data = _json(response.body)
        failure = _failure(response, data)
        if failure is not None:
            raise _status_error(_kind(failure[0], response.body), *failure, key, response)
        rows = data.get("data", ...) if isinstance(data, dict) else ...
        if rows is None:  # 모델을 하나도 받지 않은 Ollama
            return ()
        if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
                                             or not row["id"] for row in rows):
            raise _error("format", "모델 목록 형식이 올바르지 않습니다.")
        return tuple(dict.fromkeys(row["id"] for row in rows))

    def check_connection(self, *, cancellation: Event | None = None) -> ConnectionCheck:
        """모델 목록으로 연결을 확인한다. TranslationError는 상태로 돌려주고 취소만 올린다.

        OpenRouter처럼 키를 확인하지 않고 목록을 주는 서버가 있어 connected가 키가 맞다는 증거는 아니다.
        models_unsupported(404 등)는 Base URL이 틀렸을 때도 나온다.
        """
        try:
            models = self.list_models(cancellation=cancellation)
        except TranslationError as error:
            return ConnectionCheck(error.kind, detail=error.detail)
        return ConnectionCheck("models_unsupported") if models is None else ConnectionCheck("connected", models)
