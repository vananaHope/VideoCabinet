"""설정/DB와 분리한 Windows 사용자 단위 API 키 저장소."""

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import sys
from typing import Protocol
from uuid import uuid4

from .managed_paths import require_plain_directories


CRYPTPROTECT_UI_FORBIDDEN = 0x1


class ApiKeyStoreError(RuntimeError):
    """키나 OS의 원래 진단을 담지 않는 저장소 오류."""


class ApiKey:
    """평문은 전송 직전 reveal()로만 꺼낸다. 일반 표시에는 노출하지 않는다."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        value = value.strip() if isinstance(value, str) else ""
        if not value or any(not 33 <= ord(c) <= 126 for c in value):
            raise ApiKeyStoreError("API 키는 공백 없는 출력 가능한 ASCII 문자(33~126)여야 합니다.")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def masked(self) -> str:
        return "****" + (self._value[-4:] if len(self._value) > 8 else "")

    def __repr__(self):
        return "ApiKey(<redacted>)"

    __str__ = __repr__


class KeyProtector(Protocol):
    def protect(self, data: bytes) -> bytes: ...

    def unprotect(self, data: bytes) -> bytes: ...


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


class WindowsDPAPI:
    """현재 Windows 사용자 범위 DPAPI. 다른 사용자·다른 PC에서는 풀 수 없다."""

    def __init__(self):
        if sys.platform != "win32":
            raise ApiKeyStoreError("API 키 저장소는 Windows 사용자 암호화가 필요합니다.")
        self._crypt = ctypes.WinDLL("crypt32", use_last_error=True)
        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        blob = ctypes.POINTER(_Blob)
        self._crypt.CryptProtectData.argtypes = [blob, wintypes.LPCWSTR, blob, ctypes.c_void_p,
                                                ctypes.c_void_p, wintypes.DWORD, blob]
        self._crypt.CryptUnprotectData.argtypes = [blob, ctypes.c_void_p, blob, ctypes.c_void_p,
                                                  ctypes.c_void_p, wintypes.DWORD, blob]
        self._crypt.CryptProtectData.restype = self._crypt.CryptUnprotectData.restype = wintypes.BOOL
        self._kernel.LocalFree.argtypes = [ctypes.c_void_p]
        self._kernel.LocalFree.restype = ctypes.c_void_p

    def _convert(self, data: bytes, *, protect: bool) -> bytes:
        buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        source, target = _Blob(len(data), buffer), _Blob()
        function = self._crypt.CryptProtectData if protect else self._crypt.CryptUnprotectData
        try:
            if not function(ctypes.byref(source), None, None, None, None, CRYPTPROTECT_UI_FORBIDDEN,
                            ctypes.byref(target)):
                raise ApiKeyStoreError("Windows 사용자 키 암호화 작업에 실패했습니다.")
            return ctypes.string_at(target.pbData, target.cbData)
        finally:
            ctypes.memset(buffer, 0, len(data))
            if target.pbData:
                ctypes.memset(target.pbData, 0, target.cbData)
                self._kernel.LocalFree(target.pbData)

    def protect(self, data: bytes) -> bytes:
        return self._convert(data, protect=True)

    def unprotect(self, data: bytes) -> bytes:
        return self._convert(data, protect=False)


class ApiKeyStore:
    """데이터 폴더 하나에 API 키 하나. 파일에는 암호문만 쓰고 평문으로 폴백하지 않는다.

    키를 저장한 서버(origin)를 같은 암호문에 넣는다. 주소가 바뀌면 키가 없는 것으로 읽어 다른 서버로 보내지 않는다.
    Windows 밖에서도 파일 없는 조회와 삭제는 된다.
    """

    def __init__(self, data_directory: Path, *, protector: KeyProtector | None = None):
        self.path = Path(data_directory) / "secrets" / "api-key.dpapi"
        self._protector = protector

    def _dpapi(self) -> KeyProtector:
        if self._protector is None:
            self._protector = WindowsDPAPI()
        return self._protector

    def save(self, key: ApiKey | str, origin: str) -> None:
        key = key if isinstance(key, ApiKey) else ApiKey(key)
        temporary = None
        failed = False
        try:
            require_plain_directories(self.path.parent)
            encrypted = self._dpapi().protect(f"{origin}\n{key.reveal()}".encode("ascii"))
            self.path.parent.mkdir(parents=True, exist_ok=True)
            candidate = self.path.with_name(f".api-key-{uuid4().hex}.tmp")
            with candidate.open("xb") as stream:
                temporary = candidate
                stream.write(encrypted)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        except Exception:
            failed = True
            try:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            except OSError:
                pass
        # except 밖에서 올려 원래 진단이 예외 연결에도 남지 않게 한다.
        if failed:
            raise ApiKeyStoreError("API 키를 암호화해 저장하지 못했습니다.")

    def saved(self) -> tuple[str, ApiKey] | None:
        """저장한 키와 그 키의 서버(origin). 보낼 키는 서버를 견주는 read()로 읽는다."""
        value = None
        try:
            require_plain_directories(self.path.parent)
            encrypted = self.path.read_bytes()
            origin, value = self._dpapi().unprotect(encrypted).decode("ascii").split("\n")
        except FileNotFoundError:
            return None
        except Exception:
            pass
        if value is None:
            raise ApiKeyStoreError("저장된 API 키를 읽지 못했습니다. 키를 다시 등록하세요.")
        return origin, ApiKey(value)

    def read(self, origin: str) -> ApiKey | None:
        saved = self.saved()
        return saved[1] if saved is not None and saved[0] == origin else None

    def delete(self) -> None:
        failed = False
        try:
            require_plain_directories(self.path.parent)
            self.path.unlink(missing_ok=True)
        except OSError:
            failed = True
        if failed:
            raise ApiKeyStoreError("저장된 API 키를 지우지 못했습니다.")

    def masked(self, origin: str) -> str | None:
        key = self.read(origin)
        return key.masked() if key is not None else None
