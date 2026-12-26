from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ssl
from threading import Event, Thread

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
import pytest

from my_video_manager.openai_compatible import UrllibTransport
from my_video_manager.translation import TranslationError


@pytest.fixture
def certificate(tmp_path):
    """localhost 이름만 있는 자체 서명 인증서와 개인 키. 저장소에 키를 두지 않으려고 실행할 때 만든다."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    signed = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
              .serial_number(x509.random_serial_number())
              .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
              .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
              .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
              .sign(key, hashes.SHA256()))
    path = tmp_path / "localhost.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption())
                     + signed.public_bytes(serialization.Encoding.PEM))
    return path


@pytest.fixture
def tls_server(certificate):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.server.requests.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.requests = []
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("trusted,host,succeeds", [
    (True, "localhost", True),
    (False, "localhost", False),
    (True, "127.0.0.1", False),  # 인증서에 없는 호스트 이름
])
def test_https_keeps_certificate_and_hostname_verification(
        tls_server, certificate, monkeypatch, trusted, host, succeeds):
    for name in ("https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    context = ssl.create_default_context(cafile=str(certificate) if trusted else None)
    monkeypatch.setattr(ssl, "_create_default_https_context", lambda: context)
    url = f"https://{host}:{tls_server.server_port}/v1/models"
    if succeeds:
        response = UrllibTransport().request("GET", url, headers={}, body=None, timeout=10, cancellation=Event())
        assert response.status == 200 and response.body == b"{}"
        assert tls_server.requests == ["/v1/models"]
    else:
        with pytest.raises(TranslationError) as raised:
            UrllibTransport().request("GET", url, headers={}, body=None, timeout=10, cancellation=Event())
        assert raised.value.kind == "connection"
        assert tls_server.requests == []
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
