"""실창 검증 도구의 경로 검사는 X11 없이도 확인한다."""
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def driver(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    import drive_app
    monkeypatch.setattr(drive_app, 'RUNS', tmp_path / 'runs')
    return drive_app


@pytest.mark.parametrize('name', ['', '.', '..', '../other', 'a/b', 'a/../b', 'a\\b'])
def test_run_requires_one_directory_name(driver, name):
    with pytest.raises(SystemExit):
        driver.Run(name)


def test_run_rejects_an_absolute_path_before_reading_its_state(driver, tmp_path):
    (tmp_path / 'state.json').write_text('not JSON')
    with pytest.raises(SystemExit):
        driver.Run(str(tmp_path))


def test_start_rechecks_the_output_directory_before_cleaning(driver, tmp_path, monkeypatch):
    run = driver.Run('한글-2')
    outside = tmp_path / 'other'
    outside.mkdir()
    driver.RUNS.mkdir()
    try:
        run.out.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip('디렉터리 심볼릭 링크 권한 필요')
    monkeypatch.setattr(driver, 'missing_packages', lambda: [])
    monkeypatch.setattr(driver, 'WEB', tmp_path)
    monkeypatch.setattr(driver.shutil, 'rmtree', lambda *a, **kw: pytest.fail('삭제 시도'))
    with pytest.raises(SystemExit):
        driver.start(run, None)


def test_stop_rejects_an_unrelated_temporary_folder(driver, tmp_path, monkeypatch):
    monkeypatch.setattr(driver.tempfile, 'gettempdir', lambda: str(tmp_path))
    run = driver.Run('main')
    unrelated = tmp_path / 'mvm-drive-unrelated'
    unrelated.mkdir()
    (unrelated / '.drive-app').write_text(str(driver.RUNS / 'another'), encoding='utf-8')
    run.state = dict(temp=str(unrelated), pids={})
    with pytest.raises(SystemExit):
        run.close()
    assert unrelated.exists()


def test_stop_removes_only_its_own_temporary_data(driver, tmp_path, monkeypatch):
    monkeypatch.setattr(driver.tempfile, 'gettempdir', lambda: str(tmp_path))
    run = driver.Run('main')
    run.out.mkdir(parents=True)
    temp = tmp_path / 'mvm-drive-local'
    temp.mkdir()
    (temp / '.drive-app').write_text(str(run.out), encoding='utf-8')
    run.state = dict(temp=str(temp), pids={})
    run.save()
    driver.Run('main').close()
    assert not temp.exists() and not run.file.exists() and run.out.is_dir()


def test_launch_waits_for_live_child_marker_without_contacting_an_unverified_process(driver, monkeypatch):
    run = driver.Run('starting')
    run.state = dict(pids={'app': 1234}, data='data', display=':0', temp='temp', port=9999, scale=1)
    process = SimpleNamespace(poll=lambda: None)
    monkeypatch.setattr(run, 'spawn', lambda *args, **kwargs: process)
    monkeypatch.setattr(run, 'owned', lambda pid: False)
    monkeypatch.setattr(driver.urllib.request, 'build_opener', lambda *args: pytest.fail('소유권 확인 전 연결'))

    def wait(probe, label, seconds):
        assert probe() is None
        process.poll = lambda: 1
        with pytest.raises(SystemExit):
            probe()

    monkeypatch.setattr(driver, 'until', wait)
    monkeypatch.setattr(driver, 'ROOT', run.out.parent)
    driver.launch(run)
