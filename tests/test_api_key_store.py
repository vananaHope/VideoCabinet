import logging
import sys
import traceback

import pytest

from my_video_manager import api_key_store
from my_video_manager.api_key_store import ApiKey, ApiKeyStore, ApiKeyStoreError, WindowsDPAPI


KEY = "sk-test-api-key-never-in-output-1234"


class ReversibleProtector:
    """Windows 밖에서 쓰는 가역 가짜 DPAPI. 암호문에 평문이 그대로 남지 않게 바이트를 뒤섞는다."""

    def protect(self, data):
        return b"fake:" + bytes(byte ^ 0x5A for byte in reversed(data))

    def unprotect(self, data):
        if not data.startswith(b"fake:"):
            raise ValueError(KEY)
        return bytes(byte ^ 0x5A for byte in reversed(data[5:]))


class FailingProtector:
    def protect(self, data):
        raise OSError(KEY)

    def unprotect(self, data):
        raise OSError(KEY)


def assert_safe(error, caplog=None):
    assert isinstance(error, ApiKeyStoreError)
    assert error.__context__ is None and error.__cause__ is None
    text = str(error) + repr(error) + "".join(traceback.format_exception(error))
    assert KEY not in text + (caplog.text if caplog else "")


def roundtrip(tmp_path, protector):
    store = ApiKeyStore(tmp_path, protector=protector)
    assert store.read() is None and store.masked() is None
    store.save(" \r\n" + KEY + "\t\n")
    assert store.path == tmp_path / "secrets" / "api-key.dpapi"
    assert ApiKeyStore(tmp_path, protector=protector).read().reveal() == KEY
    assert store.masked() == "****1234"
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == [store.path]
    encrypted = store.path.read_bytes()
    assert KEY.encode() not in encrypted and KEY.encode("utf-16-le") not in encrypted
    store.save(ApiKey("replacement-key-9876"))
    assert ApiKeyStore(tmp_path, protector=protector).read().reveal() == "replacement-key-9876"
    store.delete()
    store.delete()
    assert store.read() is None and not store.path.exists()


def test_roundtrip_replace_delete_with_injected_protector(tmp_path):
    roundtrip(tmp_path, ReversibleProtector())


@pytest.mark.skipif(sys.platform != "win32", reason="실제 Windows 사용자 DPAPI")
def test_roundtrip_with_real_dpapi(tmp_path):
    roundtrip(tmp_path, None)
    store = ApiKeyStore(tmp_path)
    store.save(KEY)
    assert WindowsDPAPI().unprotect(store.path.read_bytes()).decode() == KEY
    store.path.write_bytes(b"damaged ciphertext")
    with pytest.raises(ApiKeyStoreError) as raised:
        store.read()
    assert_safe(raised.value)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows 밖의 동작")
def test_without_windows_only_encryption_fails(tmp_path):
    store = ApiKeyStore(tmp_path)
    assert store.read() is None and store.masked() is None
    store.delete()
    with pytest.raises(ApiKeyStoreError) as raised:
        store.save(KEY)
    assert_safe(raised.value)
    assert not (tmp_path / "secrets").exists() or not any((tmp_path / "secrets").iterdir())
    store.path.parent.mkdir(exist_ok=True)
    store.path.write_bytes(b"ciphertext")
    with pytest.raises(ApiKeyStoreError):
        store.read()


def test_failures_keep_previous_key_and_never_leak(tmp_path, caplog):
    store = ApiKeyStore(tmp_path, protector=FailingProtector())
    store.path.parent.mkdir()
    store.path.write_bytes(b"previous-encrypted-value")
    for operation in (lambda: store.save(KEY), store.read, store.masked):
        with pytest.raises(ApiKeyStoreError) as raised:
            operation()
        assert_safe(raised.value, caplog)
    assert store.path.read_bytes() == b"previous-encrypted-value"
    assert list(store.path.parent.iterdir()) == [store.path]


def test_corrupt_file_is_an_error_not_a_missing_key(tmp_path):
    store = ApiKeyStore(tmp_path, protector=ReversibleProtector())
    store.save(KEY)
    store.path.write_bytes(b"damaged ciphertext")
    with pytest.raises(ApiKeyStoreError) as raised:
        store.read()
    assert_safe(raised.value)


def test_failed_replace_keeps_previous_key_and_leaves_no_temporary_file(tmp_path, monkeypatch):
    store = ApiKeyStore(tmp_path, protector=ReversibleProtector())
    store.save("previous-key-0000")

    def fail(*args):
        raise OSError(KEY)

    monkeypatch.setattr(api_key_store.os, "replace", fail)
    with pytest.raises(ApiKeyStoreError) as raised:
        store.save(KEY)
    assert_safe(raised.value)
    assert store.read().reveal() == "previous-key-0000"
    assert list(store.path.parent.iterdir()) == [store.path]


def test_failed_delete_does_not_leak(tmp_path, monkeypatch):
    store = ApiKeyStore(tmp_path, protector=ReversibleProtector())
    store.save(KEY)

    def fail(*args, **kwargs):
        raise PermissionError(KEY)

    monkeypatch.setattr(type(store.path), "unlink", fail)
    with pytest.raises(ApiKeyStoreError) as raised:
        store.delete()
    assert_safe(raised.value)


@pytest.mark.parametrize("value", ["", " \r\n", "key\r\nAuthorization: injected", None, 123,
                                   "키값-12345678", "a\x00b", "a\x7fb", "inside space"])
def test_invalid_key_is_rejected_without_echo(tmp_path, value):
    store = ApiKeyStore(tmp_path, protector=ReversibleProtector())
    store.save(KEY)
    for operation in (lambda: ApiKey(value), lambda: store.save(value)):
        with pytest.raises(ApiKeyStoreError) as raised:
            operation()
        assert raised.value.__context__ is None
        if isinstance(value, str) and value.strip():
            assert value.strip() not in str(raised.value) + repr(raised.value)
    assert store.read().reveal() == KEY


@pytest.mark.parametrize("value,expected", [("x", "****"), ("abcd", "****"), ("abcdefgh", "****"),
                                            ("abcdefghi", "****fghi")])
def test_mask_never_displays_short_key(value, expected):
    assert ApiKey(value).masked() == expected


def test_key_value_is_redacted_in_text_and_logs(tmp_path, caplog):
    key = ApiKey(KEY)
    store = ApiKeyStore(tmp_path, protector=ReversibleProtector())
    with caplog.at_level(logging.INFO):
        logging.getLogger(__name__).info("%s %r %r", key, key, store)
    assert KEY not in caplog.text + str(key) + repr(key) + f"{key}"
    assert key.reveal() == KEY
