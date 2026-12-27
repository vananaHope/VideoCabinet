"""실창 녹화에서 복귀 요청 이후의 공백과 영상 재노출을 놓치지 않는다."""
from pathlib import Path

import numpy as np
import pytest


@pytest.fixture
def tool(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    import check_return_transition
    return check_return_transition


def test_escape_requires_the_resized_dialog_and_its_overlay(tool):
    ready = dict(moved=True, visible=True, settled=True, active=True, keyboard=True,
                 viewport=[896, 298], content=[896, 298], view=[896, 298], window=[1100, 720])
    assert tool.dialog_ready(ready)
    small = {**ready, 'window': [796, 580], 'view': [796, 298], 'viewport': [796, 298]}
    assert not tool.dialog_ready(small)  # 대화상자가 뷰보다 넓어 닫기 단추가 잘린다.
    assert tool.dialog_ready({**small, 'content': [796, 298]})
    # 웹의 초점과 data-dialog-container는 이동 전의 큰 창에서도 이미 참이다.
    assert not tool.dialog_ready({**ready, 'viewport': [1100, 720]})
    assert not tool.dialog_ready({**ready, 'view': [640, 320]})
    assert not tool.dialog_ready({**ready, 'content': [896, 296]})
    for key in ('moved', 'visible', 'settled', 'active', 'keyboard'):
        assert not tool.dialog_ready({**ready, key: False})
    assert not tool.dialog_ready({})


def test_blank_frame_can_contain_both_the_dialog_and_window_backgrounds(tool):
    rgb = np.full((100, 192, 3), (9, 9, 11), dtype=np.uint8)
    assert tool.classify_frame(rgb)[0] == 'blank'
    rgb[30:] = 255
    rgb[:, 90:] = 255
    assert tool.classify_frame(rgb)[0] == 'blank'
    rgb[30:] = 60
    assert tool.classify_frame(rgb)[0] == 'inspect'
    rgb[30:] = (36, 205, 219)
    assert tool.classify_frame(rgb)[0] == 'library'
    rgb[:30] = (200, 60, 170)
    assert tool.classify_frame(rgb)[0] == 'mixed'
    rgb[30:] = (9, 9, 11)
    assert tool.classify_frame(rgb)[0] == 'video'


@pytest.mark.parametrize('kinds, failed', [
    (['video', 'library'], False), (['video', 'inspect', 'library'], False),
    (['video', 'library', 'inspect', 'library'], True), (['video', 'library', 'inspect'], True),
    (['video', 'blank', 'library'], True), (['video', 'mixed', 'library'], True),
    (['video', 'library', 'video', 'library'], True), (['video'], True), ([], True),
])
def test_blank_before_the_request_does_not_decide_the_return_result(tool, kinds, failed):
    frames = [dict(kind='blank', after_request=False)]
    frames.extend(dict(kind=kind, after_request=True) for kind in kinds)
    assert tool.failed_return(frames) is failed


def test_dialog_must_not_expose_old_library_before_the_return_request(tool):
    frames = [dict(kind='video', after_request=False), dict(kind='mixed', after_request=False),
              dict(kind='video', after_request=True), dict(kind='library', after_request=True)]
    assert tool.failed_return(frames)
    frames[1]['kind'] = 'video'
    assert not tool.failed_return(frames)


def test_dialog_content_on_a_white_frame_fails_the_recording(tool):
    rgb = np.full((100, 192, 3), 255, dtype=np.uint8)
    rgb[:30, :90] = (39, 39, 42)
    rgb[3:5, 3:42] = (245, 245, 245)
    assert tool.classify_frame(rgb)[0] == 'blank'
