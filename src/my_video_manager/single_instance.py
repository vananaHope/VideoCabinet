"""데이터 폴더별 소유권 잠금과 기존 창 활성화용 로컬 IPC 어댑터.

잠금을 가진 프로세스(소유자)만 그 데이터 폴더를 쓴다. 두 번째 실행은 소유자에게 연결해 응답을 받으면
기존 창을 앞으로 올린 것으로 보고 끝난다. 소유자가 종료 절차에 들어가면 응답을 멈추고, 두 번째 실행은
소유자가 종료 정리(작업자 대기·DB 닫기)를 마치고 잠금을 놓을 때까지 기다렸다가 새 소유자로 시작한다.
"""

import hashlib
import os
from pathlib import Path
import time

from PySide6.QtCore import QCoreApplication, QObject, QLockFile, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from .app_version import DISPLAY_NAME

# 소유자가 두 번째 실행에 보내는 응답. 이 응답을 받아야 기존 창이 활성화된 것으로 본다.
ACTIVE_REPLY = b"active"
# 종료 중인 소유자가 잠금을 놓을 때까지 두 번째 실행이 기다리는 한도.
HANDOFF_WAIT_SECONDS = 30.0
_CONNECT_MS = 3000
_POLL_MS = 50
# 소유자에게 물은 결과.
_ACTIVE, _DROPPED, _ABSENT = "active", "dropped", "absent"


def instance_name(data_directory):
    canonical = os.path.normcase(str(Path(data_directory).resolve()))
    return "my-video-manager-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class SingleInstance(QObject):
    activated = Signal()

    def __init__(self, data_directory, parent=None):
        super().__init__(parent)
        directory = Path(data_directory).resolve()
        directory.mkdir(parents=True, exist_ok=True)
        self.name = instance_name(directory)
        self.lock_path = directory / "instance.lock"
        self.lock = QLockFile(str(self.lock_path))
        self.lock.setStaleLockTime(0)  # 살아 있는 장시간 실행 프로세스를 오래됐다고 제거하지 않는다.
        self.server = QLocalServer(self)
        self._paused = False
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self.activate)

    def start(self):
        """이 프로세스가 소유자가 되면 True, 실행 중인 앱의 창을 올렸으면 False.

        소유자가 종료 중이면 잠금을 놓을 때까지 HANDOFF_WAIT_SECONDS 안에서 기다린다.
        """
        deadline = time.monotonic() + HANDOFF_WAIT_SECONDS
        dropped = 0
        while True:
            if self.lock.tryLock(0):
                self._listen()
                return True
            answer = self._ask_owner(deadline)
            if answer == _ACTIVE:
                return False
            # 응답 규약이 없던 이전 버전 앱은 연결을 받자마자 끊으면서 창을 올린다. 종료에 들어간 앱은
            # 받아 두었던 연결을 한 번 끊은 뒤로는 연결을 받지 않으므로, 연달아 두 번 받아 준 쪽만 이전 버전이다.
            dropped = dropped + 1 if answer == _DROPPED else 0
            if dropped == 2:
                return False
            if time.monotonic() >= deadline:
                # 응답을 기다리던 사이 종료 정리가 끝났을 수도 있다.
                if self.lock.tryLock(0):
                    self._listen()
                    return True
                raise RuntimeError("같은 데이터 폴더의 앱에 연결할 수 없습니다. 잠시 뒤 다시 실행하세요.\n"
                                   f"계속 실패하면 작업 관리자에서 {DISPLAY_NAME} 프로세스가 모두 종료됐는지 확인한 뒤, "
                                   f"아래 잠금 파일만 삭제하고 다시 실행하세요.\n잠금 파일: {self.lock_path}")
            # 소유자가 응답하지 않는다: 종료 정리 중이거나 막 시작하는 중이다. 잠금이 풀리기를 잠깐 기다린 뒤 다시 묻는다.
            if self.lock.tryLock(_POLL_MS):
                self._listen()
                return True

    def _listen(self):
        # 잠금을 가진 프로세스만 이전 비정상 종료의 소켓을 지울 수 있다.
        QLocalServer.removeServer(self.name)
        if not self.server.listen(self.name):
            self.lock.unlock()
            raise RuntimeError(f"단일 인스턴스 서버를 열 수 없습니다: {self.server.errorString()}")
        app = QCoreApplication.instance()
        if app is not None:
            # 종료 절차에 들어간 앱은 창을 올릴 수 없다. 창(MainWindow)보다 먼저 연결하므로 aboutToQuit에서
            # 작업자 대기보다 먼저 불려, 종료 정리 동안의 두 번째 실행이 응답을 받지 못하고 잠금을 기다린다.
            app.aboutToQuit.connect(self.stop_answering)

    def _ask_owner(self, deadline):
        socket = QLocalSocket()
        try:
            socket.connectToServer(self.name)
            if not socket.waitForConnected(_CONNECT_MS):
                return _ABSENT
            reply = b""
            while True:
                reply += socket.readAll().data()
                if reply.startswith(ACTIVE_REPLY):
                    return _ACTIVE
                if socket.state() != QLocalSocket.LocalSocketState.ConnectedState:
                    return _DROPPED
                if time.monotonic() >= deadline:
                    return _ABSENT
                socket.waitForReadyRead(_POLL_MS)
        finally:
            socket.abort()

    def pause_answering(self):
        """종료 결정 전까지 연결을 서버 대기열에 둔다. 끊으면 구버전의 활성화 응답으로 오인할 수 있다."""
        self._paused = True

    def resume_answering(self):
        self._paused = False
        self.activate()

    def activate(self):
        while not self._paused and self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            # 응답을 읽은 쪽이 연결을 끊는다. 이쪽에서 먼저 끊으면 아직 읽지 않은 응답이 버려질 수 있다.
            socket.disconnected.connect(socket.deleteLater)
            socket.write(ACTIVE_REPLY)
            socket.flush()
            self.activated.emit()

    def stop_answering(self):
        """두 번째 실행에 더는 응답하지 않는다. 잠금은 close()까지 쥐고 있어 두 번째 실행은 그때까지 기다린다."""
        self.server.close()

    def close(self):
        self.server.close()
        self.lock.unlock()
