"""업데이트 확인을 앱 수명에 연결한다. 확인과 결과 저장은 코어가, 작업자와 중복 방지·새 버전 알림의 선택은 여기서 맡는다."""
import logging
import threading

from PySide6.QtCore import QObject, Qt, QTimer, Signal

from .update_check import CheckCancellation
from .update_install_controls import UpdateInstall

log = logging.getLogger(__name__)
NOTICE_CHANGED = '업데이트 안내가 바뀌었습니다. 다시 확인해 주세요.'
# 종료가 취소한 확인 작업자를 기다리는 상한. 소켓 응답을 기다리는 중이면 취소를 바로 알아채지 못한다.
SHUTDOWN_WAIT_SECONDS = 1.0


class _Signals(QObject):
    finished = Signal(str)


class UpdateControls(QObject):
    """시작 확인과 "지금 확인"을 작업자 하나로 직렬화한다.

    check_for_update는 최악 약 2분 걸리는 동기 호출이라 데몬 스레드에서 돌리고 결과는 queued signal로 받는다.
    완전 종료와 백업 복원 재시작은 진행 중인 확인을 취소한다(shutdown). 취소한 확인은 요청을 더 보내지 않고
    결과를 저장하지 않아 이전 기록이 남으며, 화면에도 알리지 않는다. 취소가 돌아온 뒤에는 작업자가 DB를
    건드리지 않으므로 종료는 작업자를 SHUTDOWN_WAIT_SECONDS까지만 기다리고(wait_for_check) DB를 닫는다.
    응답 없는 소켓에 묶인 작업자는 데몬 스레드라 프로세스와 함께 끝난다.

    새 버전 알림의 선택(업데이트·나중에·건너뛰기)도 받는다. "나중에"는 이번 실행에서 그 확인 결과만 숨기므로
    다음 확인(지금 확인·다음 시작)에서 같은 버전이 나오면 다시 알린다.
    "업데이트"는 update_requested로 내려받기·설치(UpdateInstall)를 시작하고, 진행하는 동안 같은 알림을 숨긴다.
    """
    changed = Signal()
    # "업데이트"를 고른 확인 결과. 설치 흐름(UpdateInstall.start)이 연결되어 내려받기를 시작한다.
    update_requested = Signal(object)

    def __init__(self, window, *, startup_delay_ms=5000, check=None, install=None):
        super().__init__(window)
        self.core = window.core
        self.checking = False
        self.error = ''
        self._worker = None
        self.closed = False
        self._check = check or self.core.check_for_update
        # 종료가 진행 중인 확인에 보내는 취소 신호. 종료 뒤에는 새 확인을 시작하지 않으므로 앱 수명에 하나면 된다.
        self._cancellation = CheckCancellation()
        # "나중에"로 숨긴 확인 결과의 시각. 새 확인 결과는 시각이 달라 다시 알린다.
        self._postponed = None
        # install: UpdateInstall의 시험용 어댑터(http, prepare, quit_app).
        self.install = UpdateInstall(window, **(install or {}))
        self.install.changed.connect(self.changed)
        self.update_requested.connect(self.install.start)
        # 작업자가 늦게 끝나도 지워진 객체로 보내지 않게 신호는 부모 없는 객체가 따로 쥔다.
        self._signals = _Signals()
        self._signals.finished.connect(self._finished, Qt.ConnectionType.QueuedConnection)
        self._startup = QTimer(self)
        self._startup.setSingleShot(True)
        self.startup_delay_ms = startup_delay_ms
        self._startup.setInterval(startup_delay_ms)
        self._startup.timeout.connect(self.check_on_startup)

    def schedule_startup(self):
        """시작 검사(#131)를 띄운 뒤 부른다. 첫 화면과 시작 검사가 자리 잡을 때까지 조금 미룬다."""
        if not self.closed:
            self._startup.start()

    def check_on_startup(self):
        if self.closed:
            return
        try:
            due = self.core.should_check_for_update()
        except Exception as error:
            log.warning("업데이트 확인 시기를 읽지 못했습니다: %s", error)
            return
        if due:
            self.start()

    def start(self):
        """확인을 시작했으면 True. 이미 확인 중이면 그 결과를 기다린다."""
        if self.checking or self.closed:
            return False
        signals, check, cancellation = self._signals, self._check, self._cancellation

        def run():
            error = ''
            try:
                check(cancellation=cancellation)
            except Exception as exc:
                if cancellation.is_set():
                    return
                # 확인 실패는 결과로 저장된다. 여기로 오는 것은 설정 DB 쓰기 같은 저장 실패다.
                log.warning("업데이트 확인 결과를 저장하지 못했습니다: %s", exc)
                error = f'업데이트 확인 결과를 저장하지 못했습니다: {exc}'
            if cancellation.is_set():
                # 종료가 취소했다. 늦게 끝난 확인은 지워지는 중일 수 있는 Qt 객체에 알리지 않는다.
                return
            try:
                signals.finished.emit(error)
            except RuntimeError:
                pass  # 종료 중 Qt 객체가 먼저 지워졌다.

        self._worker = threading.Thread(target=run, name='update-check', daemon=True)
        self._worker.start()
        self.checking = True
        self.error = ''
        self.changed.emit()
        return True

    def _finished(self, error):
        if self.closed:
            return
        self.checking = False
        self.error = error
        self.changed.emit()

    def notice(self):
        """셸에 알릴 확인 결과. 알릴 것이 없거나 이번 실행에서 숨겼으면 None."""
        result = self.core.update_to_announce()
        return None if result is None or self.hidden(result) else result

    def hidden(self, result):
        """이번 실행에서 "나중에"로 숨겼거나, 업데이트를 진행·결과 안내하는 동안이라 띄우지 않는 확인 결과인가."""
        return result.checked_at == self._postponed or self.install.hides(result.latest_version)

    def choose(self, name, version):
        """알림·설정에서 고른 선택. 화면이 보던 버전이 지금 알릴 버전과 다르면 바꾸지 않고 거절한다."""
        if name == 'unskip':
            if version != self.core.skipped_update_version():
                raise ValueError(NOTICE_CHANGED)
            self.core.clear_skipped_update_version()
        elif name in ('update', 'later', 'skip'):
            result = self.core.update_to_announce()
            if result is None or result.latest_version != version:
                raise ValueError(NOTICE_CHANGED)
            if name == 'update':
                self.request_update(result)
            elif name == 'later':
                self._postponed = result.checked_at
            else:
                self.core.skip_update_version(version)
        else:
            raise ValueError('알 수 없는 업데이트 선택입니다.')
        self.changed.emit()

    def request_update(self, result):
        """"업데이트" 선택. 이미 내려받거나 설치를 넘기는 중이면 받지 않고 그 이유를 화면에 알린다."""
        if refusal := self.install.refusal(result.latest_version):
            raise ValueError(refusal)
        self.update_requested.emit(result)

    def shutdown(self):
        self.closed = True
        self._startup.stop()
        # 진행 중인 확인을 취소한다. 저장이 이미 시작됐으면 그 저장이 끝난 뒤 돌아온다.
        self._cancellation.cancel()
        # 받는 중이면 취소만 알리고 기다리지 않는다. 남은 파일은 다음 시작 때 지운다.
        self.install.shutdown()

    def wait_for_check(self):
        """종료가 DB를 닫기 전에 부른다. 확인을 취소하고 작업자를 SHUTDOWN_WAIT_SECONDS까지만 기다린다.

        취소가 돌아온 뒤에는 작업자가 DB를 건드리지 않으므로, 작업자가 아직 살아 있어도 DB를 닫아도 된다.
        """
        self.closed = True
        self._cancellation.cancel()
        if self._worker is not None:
            self._worker.join(SHUTDOWN_WAIT_SECONDS)
