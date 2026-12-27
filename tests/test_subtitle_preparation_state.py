from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from my_video_manager.subtitle_preparation_state import PreparationHistory


def test_unreadable_preparation_record_requires_a_manual_retry(tmp_path, deeply_nested_json):
    history = PreparationHistory(tmp_path)
    history.path.write_text(deeply_nested_json)
    assert history.read()['kind'] == 'storage'


@pytest.mark.parametrize('failure', ['denied', 'collision'])
def test_history_creation_is_attempted_once_and_preserves_existing_files(tmp_path, monkeypatch, failure):
    import my_video_manager.subtitle_preparation_state as state
    history = PreparationHistory(tmp_path)
    history.save('cancelled', 'previous')
    previous = history.path.read_bytes()
    candidate = tmp_path / '.subtitle-preparation-fixed.tmp'
    monkeypatch.setattr(state, 'uuid4', lambda: SimpleNamespace(hex='fixed'))
    if failure == 'collision':
        candidate.write_bytes(b'other writer')
    original_open = Path.open
    attempts = []
    def open_once(path, *args, **kwargs):
        if path == candidate:
            attempts.append(path)
            if failure == 'denied':
                raise PermissionError('denied')
        return original_open(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path, 'open', open_once)
        with pytest.raises(PermissionError if failure == 'denied' else FileExistsError):
            history.save('ready')
    assert len(attempts) == 1
    assert history.path.read_bytes() == previous
    if failure == 'collision':
        assert candidate.read_bytes() == b'other writer'
    else:
        assert not candidate.exists()


def test_history_replace_failure_preserves_previous_and_cleans_temp(tmp_path, monkeypatch):
    history = PreparationHistory(tmp_path)
    history.save('cancelled', 'previous')
    previous = history.read()
    def denied(*args):
        raise PermissionError('denied')
    monkeypatch.setattr(Path, 'replace', denied)
    with pytest.raises(PermissionError):
        history.save('ready')
    assert history.read() == previous
    assert list(tmp_path.iterdir()) == [history.path]


@pytest.mark.parametrize('code', [5, 32, 33])
def test_transient_windows_lock_reuses_the_completed_temporary_file(tmp_path, monkeypatch, code):
    history = PreparationHistory(tmp_path)
    history.save('cancelled', 'previous')
    replace = Path.replace
    attempts = []

    def busy_once(source, target):
        assert target == history.path and history.read()['kind'] == 'cancelled'
        attempts.append((source, source.read_bytes()))
        if len(attempts) == 1:
            error = PermissionError('in use')
            error.winerror = code
            raise error
        return replace(source, target)

    monkeypatch.setattr(Path, 'replace', busy_once)
    history.save('interrupted')
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert history.read()['kind'] == 'interrupted'
    assert list(tmp_path.iterdir()) == [history.path]


@pytest.mark.parametrize('code', [5, 112])
def test_persistent_replace_error_is_bounded_and_preserves_history(tmp_path, monkeypatch, code):
    history = PreparationHistory(tmp_path)
    history.save('cancelled', 'previous')
    attempts = []

    def busy(source, target):
        attempts.append(source)
        assert len(attempts) <= 6
        error = OSError('replace')
        error.winerror = code
        raise error

    monkeypatch.setattr(Path, 'replace', busy)
    with pytest.raises(OSError) as raised:
        history.save('interrupted')
    assert raised.value.winerror == code
    assert len(attempts) == (6 if code == 5 else 1)
    assert history.read()['kind'] == 'cancelled'
    assert list(tmp_path.iterdir()) == [history.path]


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows의 열린 파일 교체 제한')
def test_history_replace_recovers_when_windows_reader_closes(tmp_path, monkeypatch):
    history = PreparationHistory(tmp_path)
    history.save('cancelled')
    replace = Path.replace
    blocked = []

    def replace_then_release(source, target):
        try:
            return replace(source, target)
        except PermissionError as error:
            blocked.append(error.winerror)
            reader.close()
            raise

    with history.path.open('rb') as reader:
        monkeypatch.setattr(Path, 'replace', replace_then_release)
        history.save('interrupted')
    assert len(blocked) == 1
    assert history.read()['kind'] == 'interrupted'
