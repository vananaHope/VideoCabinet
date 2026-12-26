from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import select
import socket
from threading import Event, Thread, Timer
import time
import traceback

import pytest

from my_video_manager.api_key_store import ApiKey, ApiKeyStoreError
from my_video_manager.app_version import current_version
from my_video_manager.openai_compatible import (ApiEndpoint, ConnectionCheck, OpenAICompatibleTranslator,
                                                UrllibTransport, parse_base_url)
from my_video_manager.subtitles import TranscriptLine
from my_video_manager.translation import TranslationCancelled, TranslationError
from my_video_manager.translation_cli import translation_prompt, translation_schema


# 일반 토큰 패턴(sk-, Bearer)에 걸리지 않는 키. 정확한 키 가림이 빠지면 드러난다.
KEY = "vc-test-key-never-in-output-1234"
LINES = (TranscriptLine("one", 0, 1, "Hello"), TranscriptLine("two", 1, 2, "World"))
NOW = datetime(2026, 10, 15, 2, tzinfo=timezone.utc)
ANSWER = json.dumps({"lines": [{"id": "two", "text": "세계"}, {"id": "one", "text": "안녕"}]})


def completion(content=ANSWER, finish="stop"):
    return 200, {}, {"choices": [{"finish_reason": finish, "message": {"role": "assistant", "content": content}}]}


def ipv6_loopback():
    try:
        with socket.socket(socket.AF_INET6) as probe:
            probe.bind(("::1", 0))
        return True
    except OSError:
        return False


class Server:
    """요청을 기록하고 준비한 응답을 차례로 돌려주는 실제 로컬 HTTP 서버."""

    def __init__(self, host="127.0.0.1"):
        self.requests, self.responses, self.default = [], [], completion()
        self.disconnected = Event()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def handle_one_request(self):
                try:
                    super().handle_one_request()
                except (ConnectionError, OSError):
                    self.close_connection = True

            def answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                owner.requests.append((self.command, self.path, dict(self.headers), self.rfile.read(length)))
                response = owner.responses.pop(0) if owner.responses else owner.default
                if callable(response):
                    response = response(owner.requests[-1])
                if response == "hang":
                    return owner.hang(self.connection)
                status, headers, body = response
                body = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                for name, value in {"Content-Type": "application/json", **headers}.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = answer

            def log_message(self, *args):
                pass

        server_class = type("Server", (ThreadingHTTPServer,), {
            "address_family": socket.AF_INET6 if ":" in host else socket.AF_INET, "daemon_threads": True})
        self.httpd = server_class((host, 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://{'[::1]' if ':' in host else host}:{self.port}"
        self.thread = Thread(target=self.httpd.serve_forever, args=(0.01,), daemon=True)
        self.thread.start()

    def hang(self, connection):
        """응답하지 않고 클라이언트가 연결을 끊는지 지켜본다(로컬 LLM의 생성 중단 신호)."""
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if select.select([connection], [], [], 0.02)[0]:
                try:
                    if connection.recv(1, socket.MSG_PEEK) == b"":
                        self.disconnected.set()
                        return
                except OSError:
                    self.disconnected.set()
                    return

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture(autouse=True)
def no_proxy_environment(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.fixture
def server():
    server = Server()
    yield server
    server.close()


@pytest.fixture
def second_server():
    server = Server()
    yield server
    server.close()


class Waits(Event):
    """백오프를 실제로 기다리지 않고 요청한 대기 시간만 기록한다."""

    def __init__(self, cancel_on_wait=False):
        super().__init__()
        self.waits, self.cancel_on_wait = [], cancel_on_wait

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.cancel_on_wait:
            self.set()
        return self.is_set()


def translator(server, key=ApiKey(KEY), *, local=False, **kwargs):
    # 원격 서버 동작도 같은 실제 로컬 서버로 확인한다. local만 엔드포인트 정책을 바꾼다.
    endpoint = parse_base_url(server.url) if local else ApiEndpoint(server.url + "/v1", False)
    return OpenAICompatibleTranslator(endpoint, lambda: key, clock=lambda: NOW, **kwargs)


def translate(translator, cancellation=None, model="test-model"):
    return translator.translate(LINES, "en", cli="api", cancellation=cancellation or Waits(), model=model)


def payload(request):
    return json.loads(request[3])


def assert_safe(error, caplog=None):
    assert error.__context__ is None
    text = str(error) + repr(error) + error.detail + "".join(traceback.format_exception(error))
    assert KEY not in text + (caplog.text if caplog else "")


@pytest.mark.parametrize("text,base_url,local", [
    ("https://api.openai.com", "https://api.openai.com/v1", False),
    ("  https://api.openai.com/v1/  ", "https://api.openai.com/v1", False),
    ("https://openrouter.ai/api", "https://openrouter.ai/api/v1", False),
    ("https://openrouter.ai/api/v1/", "https://openrouter.ai/api/v1", False),
    ("https://generativelanguage.googleapis.com/v1beta/openai/",
     "https://generativelanguage.googleapis.com/v1beta/openai", False),
    ("https://open.bigmodel.cn/api/paas/v4", "https://open.bigmodel.cn/api/paas/v4", False),
    ("HTTPS://API.Example.COM:8443//proxy//", "https://api.example.com:8443/proxy/v1", False),
    ("http://localhost:11434", "http://localhost:11434/v1", True),
    ("http://127.0.0.1:1234/v1", "http://127.0.0.1:1234/v1", True),
    ("http://[::1]:8080/", "http://[::1]:8080/v1", True),
    ("https://api.example.com:443/v1", "https://api.example.com/v1", False),
    ("http://localhost:80", "http://localhost/v1", True),
    ("https://localhost:8443", "https://localhost:8443/v1", True),
])
def test_base_url_is_normalized(text, base_url, local):
    assert parse_base_url(text) == ApiEndpoint(base_url, local)


@pytest.mark.parametrize("text", [
    "", "   ", "api.openai.com", "ftp://api.openai.com", "http://api.openai.com",
    "http://192.168.0.2:11434", "http://127.0.0.2:1234", "http://localhost.evil.example",
    "http://[::ffff:127.0.0.1]/", f"https://user:{KEY}@api.example.com", f"https://{KEY}@api.example.com",
    f"https://api.example.com/v1?key={KEY}", "https://api.example.com/?", "https://api.example.com/v1#frag",
    "https://api.example.com:99999", "https://api.example.com:0", "https://api.example.com:abc",
    "https:///v1", "https://exa mple.com", "https://例え.jp", "https://api.example.com\\@evil.example",
    "https://api.example.com/a\nb", "https://api.example.com/\x00", "https://api.example.com/../v1",
    "https://api.example.com/a%2Fb", "https://[::1%25eth0]/", "https://[::1", None,
])
def test_unsafe_base_url_is_rejected_without_echo(text):
    with pytest.raises(ValueError) as raised:
        parse_base_url(text)
    assert KEY not in str(raised.value) and "example" not in str(raised.value)


def test_translation_request_contract(server):
    result = translate(translator(server))
    assert [(line.id, line.text) for line in result] == [("one", "안녕"), ("two", "세계")]
    (method, path, headers, _), = server.requests
    assert (method, path) == ("POST", "/v1/chat/completions")
    assert headers["Authorization"] == "Bearer " + KEY
    assert headers["User-Agent"] == f"VideoCabinet/{current_version()}"
    body = payload(server.requests[0])
    assert body["model"] == "test-model" and body["stream"] is False
    assert body["response_format"] == {"type": "json_object"}
    (message,) = body["messages"]
    assert message["role"] == "user" and message["content"].startswith(translation_prompt(LINES, "en"))
    schema = message["content"].split("OUTPUT_JSON_SCHEMA:\n")[1]
    assert json.JSONDecoder().raw_decode(schema)[0] == translation_schema(LINES)
    assert "json" in message["content"] and "Example:" in message["content"]


def test_missing_lines_are_returned_for_the_queue_to_request_again(server):
    server.default = completion(json.dumps({"lines": [{"id": "two", "text": "세계"}]}))
    assert [line.id for line in translate(translator(server))] == ["two"]


def test_key_provider_is_called_before_each_request(server):
    keys = iter([ApiKey("first-key-1111"), ApiKey("second-key-2222")])
    adapter = OpenAICompatibleTranslator(ApiEndpoint(server.url + "/v1", False), lambda: next(keys))
    translate(adapter)
    translate(adapter)
    assert [request[2]["Authorization"] for request in server.requests] == [
        "Bearer first-key-1111", "Bearer second-key-2222"]


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1",
                                  pytest.param("::1", marks=pytest.mark.skipif(
                                      not ipv6_loopback(), reason="IPv6 loopback 없음"))])
def test_local_server_works_without_key_or_authorization_header(host):
    server = Server("::1" if host == "::1" else "127.0.0.1")
    try:
        url = server.url.replace("127.0.0.1", host)
        adapter = OpenAICompatibleTranslator(parse_base_url(url), lambda: None)
        assert len(translate(adapter)) == 2
        server.default = (200, {}, {"data": [{"id": "llama3"}]})
        assert adapter.check_connection() == ConnectionCheck("connected", ("llama3",))
        assert all("Authorization" not in request[2] for request in server.requests)
        assert len(server.requests) == 2
    finally:
        server.close()


def test_remote_server_without_key_fails_before_any_request(server):
    adapter = translator(server, key=None)
    with pytest.raises(TranslationError) as raised:
        translate(adapter)
    assert raised.value.kind == "api_key_missing"
    assert adapter.check_connection().status == "api_key_missing"
    assert server.requests == []


def test_key_storage_failure_and_empty_model_fail_before_any_request(server):
    def broken():
        raise ApiKeyStoreError("저장된 API 키를 읽지 못했습니다.")

    adapter = OpenAICompatibleTranslator(ApiEndpoint(server.url + "/v1", False), broken)
    with pytest.raises(TranslationError) as raised:
        translate(adapter)
    assert raised.value.kind == "api_key_storage"
    assert_safe(raised.value)
    with pytest.raises(TranslationError) as raised:
        translate(translator(server), model="  ")
    assert raised.value.kind == "configuration"
    assert server.requests == []


def test_proxy_environment_does_not_reroute_local_requests(server, second_server, monkeypatch):
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy"):
        monkeypatch.setenv(name, second_server.url)
    adapter = OpenAICompatibleTranslator(parse_base_url(server.url), lambda: ApiKey(KEY))
    translate(adapter)
    assert len(server.requests) == 1 and second_server.requests == []


@pytest.mark.parametrize("status", [301, 302, 307, 308])
@pytest.mark.parametrize("call", [translate, lambda adapter: adapter.list_models()])
def test_redirects_are_never_followed(server, second_server, status, call, caplog):
    server.default = (status, {"Location": second_server.url + "/v1/chat/completions"}, b"")
    with pytest.raises(TranslationError) as raised:
        call(translator(server))
    assert raised.value.kind == "request_rejected"
    assert f"HTTP {status}" in raised.value.detail and "리다이렉트" in raised.value.detail
    assert len(server.requests) == 1 and second_server.requests == []
    assert_safe(raised.value, caplog)


def test_unsupported_response_format_falls_back_once_and_is_remembered(server):
    fenced = "```json\n" + ANSWER + "\n```"
    server.responses = [(400, {}, {"error": {"message": "response_format is not supported"}}),
                        completion(fenced)]
    adapter = translator(server)
    assert len(translate(adapter)) == 2
    assert [("response_format" in payload(request)) for request in server.requests] == [True, False]
    translate(adapter)
    assert len(server.requests) == 3 and "response_format" not in payload(server.requests[2])
    translate(adapter, model="other-model")
    assert payload(server.requests[3])["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize("status,kind", [(400, "request_rejected"), (401, "api_key_rejected")])
def test_failed_fallback_is_not_remembered(server, status, kind):
    server.responses = [(400, {}, b"bad request"), (status, {}, b"still bad")]
    adapter = translator(server)
    with pytest.raises(TranslationError) as raised:
        translate(adapter)
    assert raised.value.kind == kind and len(server.requests) == 2
    translate(adapter)
    assert "response_format" in payload(server.requests[2])


@pytest.mark.parametrize("body", [
    [{"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.",
                "status": "INVALID_ARGUMENT", "details": [{"reason": "API_KEY_INVALID"}]}}],
    {"error": {"code": 400, "message": "Invalid request", "details": [{"reason": "API_KEY_INVALID"}]}},
    {"error": "Incorrect API key provided"},
])
def test_invalid_key_400_is_rejected_key_without_fallback(server, body):
    server.default = (400, {}, body)
    with pytest.raises(TranslationError) as raised:
        translate(translator(server))
    assert raised.value.kind == "api_key_rejected" and len(server.requests) == 1


@pytest.mark.parametrize("content", [
    "```json\n" + ANSWER + "\n```",
    "```\n" + ANSWER + "```",
    "Here is the translation:\n```json\n" + ANSWER + "\n```\nDone.",
    "<think>Plan: ```json\n{\"draft\": 1}\n```</think>\n```json\n" + ANSWER + "\n```",
    "<think>reasoning</think>\n" + ANSWER,
    "  " + ANSWER + "  ",
])
def test_fenced_or_prefixed_json_is_parsed(server, content):
    server.default = completion(content)
    assert len(translate(translator(server))) == 2


@pytest.mark.parametrize("header,expected", [
    ("7", 7), ("0", 0), ("3600", 60), ("9" * 100, 60),
    (format_datetime(NOW + timedelta(seconds=30), usegmt=True), 30),
    (format_datetime(NOW - timedelta(hours=1), usegmt=True), 0),
    (format_datetime(NOW + timedelta(days=1), usegmt=True), 60),
    ("soon", 2), ("-5", 2), ("1.5", 2),
])
def test_retry_after_is_respected_and_clamped(server, header, expected):
    server.responses = [(429, {"Retry-After": header}, {"error": {"message": "slow down"}})]
    waits = Waits()
    assert len(translate(translator(server), waits)) == 2
    assert waits.waits == [expected] and len(server.requests) == 2


def test_backoff_retries_transient_failures_three_times(server):
    server.responses = [(500, {}, b"oops"), (502, {}, b""), (504, {}, b"")]
    waits = Waits()
    assert len(translate(translator(server), waits)) == 2
    assert waits.waits == [2, 4, 8] and len(server.requests) == 4


@pytest.mark.parametrize("status,kind", [(429, "usage_limit"), (503, "server")])
def test_retries_stop_after_three(server, status, kind):
    server.default = (status, {}, {"error": {"message": "busy"}})
    waits = Waits()
    with pytest.raises(TranslationError) as raised:
        translate(translator(server), waits)
    assert raised.value.kind == kind
    assert waits.waits == [2, 4, 8] and len(server.requests) == 4


def test_fallback_and_retries_share_one_budget(server):
    server.responses = [(400, {}, b"no json mode")]
    server.default = (503, {}, b"")
    waits = Waits()
    with pytest.raises(TranslationError) as raised:
        translate(translator(server), waits)
    assert raised.value.kind == "server"
    assert len(server.requests) == 5 and waits.waits == [2, 4, 8]


def test_cancel_during_backoff_stops_immediately(server):
    server.default = (503, {}, b"")
    waits = Waits(cancel_on_wait=True)
    with pytest.raises(TranslationCancelled):
        translate(translator(server), waits)
    assert len(server.requests) == 1


def test_cancel_during_response_returns_fast_and_disconnects(server):
    server.default = "hang"
    cancellation = Event()
    Timer(0.2, cancellation.set).start()
    started = time.monotonic()
    with pytest.raises(TranslationCancelled) as raised:
        translate(translator(server), cancellation)
    assert time.monotonic() - started < 1
    assert raised.value.__context__ is None
    assert server.disconnected.wait(2)


def test_response_timeout_disconnects(server):
    server.default = "hang"
    started = time.monotonic()
    with pytest.raises(TranslationError) as raised:
        translate(translator(server, timeout=0.3))
    assert raised.value.kind == "response_timeout" and time.monotonic() - started < 1.5
    assert server.disconnected.wait(2)


def test_unreachable_server_is_connection_error(caplog):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    adapter = OpenAICompatibleTranslator(ApiEndpoint(f"http://127.0.0.1:{port}/v1", False), lambda: ApiKey(KEY))
    with pytest.raises(TranslationError) as raised:
        translate(adapter)
    assert raised.value.kind == "connection"
    assert_safe(raised.value, caplog)


@pytest.mark.parametrize("status,kind,requests", [
    (401, "api_key_rejected", 1), (403, "api_key_rejected", 1), (404, "not_found", 1),
    (408, "response_timeout", 1), (400, "request_rejected", 2), (422, "request_rejected", 1),
    (418, "request_rejected", 1), (501, "server", 1), (505, "server", 1),
])
def test_status_kinds(server, status, kind, requests, caplog):
    server.default = (status, {}, {"error": {"message": f"failure echoing {KEY}"}})
    with pytest.raises(TranslationError) as raised:
        translate(translator(server))
    assert raised.value.kind == kind and len(server.requests) == requests
    assert f"HTTP {status}" in raised.value.detail and "failure echoing [가림]" in raised.value.detail
    assert str(raised.value) == str(TranslationError(kind, ""))
    assert_safe(raised.value, caplog)


@pytest.mark.parametrize("body", [
    f"<html><body>Unauthorized: {KEY}</body></html>".encode(),
    f"plain text {KEY} {'x' * 400}".encode(),
    json.dumps({"error": {"message": f"Incorrect API key provided: {KEY}"}}).encode(),
    json.dumps({"error": {"code": 401, "details": {"key": KEY}}}).encode(),
    json.dumps([{"error": {"code": 401, "message": KEY}}]).encode(),
    json.dumps({"error": {"message": json.dumps({"key": KEY})}}).encode(),
])
def test_echoed_key_is_redacted_everywhere(server, body, caplog):
    server.default = (401, {"Content-Type": "text/html"}, body)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(TranslationError) as raised:
            translate(translator(server))
    assert_safe(raised.value, caplog)
    assert len(raised.value.detail) < 220


def test_error_inside_200_is_classified_by_its_code(server):
    server.responses = [(200, {}, {"error": {"code": 429, "message": "Rate limit"}})]
    waits = Waits()
    assert len(translate(translator(server), waits)) == 2
    assert waits.waits == [2]
    for code, kind in ((402, "request_rejected"), (401, "api_key_rejected"), ("weird", "request_rejected")):
        server.responses = [(200, {}, {"error": {"code": code, "message": f"echo {KEY}"}})]
        with pytest.raises(TranslationError) as raised:
            translate(translator(server))
        assert raised.value.kind == kind
        assert_safe(raised.value)


@pytest.mark.parametrize("response,cut", [
    (completion('{"lines": [{"id": "one", "te', "length"), True),
    (completion(f"Sorry, I cannot. {KEY}"), False),
    (completion(json.dumps({"lines": "nope"})), False),
    ((200, {}, {"choices": []}), False),
    ((200, {}, {"choices": [{"message": {"content": None}}]}), False),
    ((200, {}, f"not json {KEY}".encode()), False),
    ((200, {}, b"[" * 100_000), False),
    (completion("[" * 100_000), False),
])
def test_unusable_answer_is_format_error_without_content(server, response, cut):
    server.default = response
    with pytest.raises(TranslationError) as raised:
        translate(translator(server))
    assert raised.value.kind == "format"
    assert ("잘렸" in raised.value.detail) == cut
    assert "Sorry" not in raised.value.detail and "lines" not in raised.value.detail
    assert_safe(raised.value)


def test_list_models(server):
    server.default = (200, {}, {"object": "list", "data": [{"id": "b"}, {"id": "a"}, {"id": "b"}]})
    adapter = translator(server)
    assert adapter.list_models() == ("b", "a")
    assert server.requests[-1][:2] == ("GET", "/v1/models")
    assert server.requests[-1][2]["Authorization"] == "Bearer " + KEY
    assert adapter.check_connection() == ConnectionCheck("connected", ("b", "a"))
    server.default = (200, {}, {"object": "list", "data": None})
    assert adapter.list_models() == ()


@pytest.mark.parametrize("status", [404, 405, 501])
def test_server_without_model_list(server, status):
    server.default = (status, {}, b"")
    adapter = translator(server)
    assert adapter.list_models() is None
    assert adapter.check_connection() == ConnectionCheck("models_unsupported")


@pytest.mark.parametrize("body", [{"object": "list"}, {"data": "x"}, {"data": [{"name": "x"}]},
                                  {"data": [{"id": ""}]}, [1, 2], b"<html>"])
def test_malformed_model_list(server, body):
    server.default = (200, {}, body)
    adapter = translator(server)
    with pytest.raises(TranslationError) as raised:
        adapter.list_models()
    assert raised.value.kind == "format"
    assert adapter.check_connection().status == "format"


def test_model_check_reports_errors_without_retry(server):
    server.default = (503, {}, {"error": {"message": f"down {KEY}"}})
    check = translator(server).check_connection(cancellation=Waits())
    assert check.status == "server" and "HTTP 503" in check.detail and KEY not in check.detail
    assert len(server.requests) == 1
    server.default = (401, {}, {"error": {"message": "bad key"}})
    assert translator(server).check_connection().status == "api_key_rejected"


def test_cancelled_check_still_raises(server):
    cancellation = Event()
    cancellation.set()
    with pytest.raises(TranslationCancelled):
        translator(server).check_connection(cancellation=cancellation)
    assert server.requests == []


def test_oversized_body_is_format_error(server):
    server.default = (200, {}, b" " * (4 * 1024 * 1024 + 1))
    with pytest.raises(TranslationError) as raised:
        UrllibTransport().request("GET", server.url + "/v1/models", headers={}, body=None,
                                  timeout=5, cancellation=Event())
    assert raised.value.kind == "format"
