"""데이터 폴더 소유권: 실행 중인 앱은 두 번째 실행에 응답해 창을 올리고, 종료 중인 앱은 잠금을 놓을 때까지 기다리게 한다."""
import time

import pytest
from PySide6.QtCore import QEvent, QLockFile
from PySide6.QtNetwork import QLocalServer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from my_video_manager.single_instance import SingleInstance, instance_name
from relaunch import finish_relaunch, relaunch, start_relaunch


@pytest.fixture
def owner(tmp_path, qapp):
    instance = SingleInstance(tmp_path)
    assert instance.start()
    instance.activations = []
    instance.activated.connect(lambda: instance.activations.append(True))
    yield instance
    instance.close()
    instance.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_second_launch_raises_running_app_and_exits(owner, tmp_path):
    result = relaunch(tmp_path)
    assert (result['outcome'], result['listening']) == ('activated', False)
    assert owner.activations == [True]


def test_connected_but_unresponsive_owner_is_not_activation(owner, tmp_path):
    process = start_relaunch(tmp_path, handoff_wait=0.5)
    # 서버는 연결을 받지만 이벤트를 처리하지 않아 응답하지 못한다.
    process.wait(timeout=10)
    result = finish_relaunch(process)
    assert result['outcome'] == 'failed'
    assert str(owner.lock_path) in result['error']


def test_second_launch_waits_for_closing_owner_then_becomes_owner(owner, tmp_path):
    owner.stop_answering()
    process = start_relaunch(tmp_path)
    QTest.qWait(1000)
    # 종료 정리가 끝나지 않은 동안에는 조용히 끝나지도, 오류로 끝나지도 않는다.
    assert process.poll() is None
    owner.close()
    result = finish_relaunch(process)
    assert (result['outcome'], result['listening'], result['error']) == ('owner', True, '')
    assert result['waited'] >= 0.9
    assert owner.activations == []


def test_connection_pending_when_owner_starts_closing_is_not_activation(owner, tmp_path):
    process = start_relaunch(tmp_path)
    # 이벤트를 처리하지 않아 소유자는 받아 둔 연결에 아직 응답하지 못했다. 그대로 종료 절차에 들어간다.
    time.sleep(1)
    assert process.poll() is None
    owner.stop_answering()
    time.sleep(0.5)
    assert process.poll() is None
    owner.close()
    result = finish_relaunch(process)
    assert (result['outcome'], result['listening']) == ('owner', True)
    assert owner.activations == []


def test_owner_that_never_releases_ends_with_guidance(owner, tmp_path):
    owner.stop_answering()
    result = relaunch(tmp_path, handoff_wait=0.5)
    assert result['outcome'] == 'failed'
    assert '같은 데이터 폴더의 앱에 연결할 수 없습니다' in result['error']
    assert str(owner.lock_path) in result['error']
    assert 0.4 <= result['waited'] < 20


def test_older_version_owner_without_reply_still_counts_as_activation(tmp_path, qapp):
    # 응답 규약이 없던 버전: 잠금을 쥔 채 연결을 받자마자 끊고 창을 올린다.
    lock = QLockFile(str(tmp_path / 'instance.lock'))
    lock.setStaleLockTime(0)
    assert lock.tryLock(0)
    server = QLocalServer()
    accepted = []

    def accept():
        while server.hasPendingConnections():
            socket = server.nextPendingConnection()
            socket.close()
            socket.deleteLater()
            accepted.append(True)

    server.newConnection.connect(accept)
    assert server.listen(instance_name(tmp_path))
    try:
        result = relaunch(tmp_path)
        assert (result['outcome'], result['listening']) == ('activated', False)
        assert accepted
    finally:
        server.close()
        lock.unlock()
