"""설정의 '장면 색인' 절: 공개 브리지와 화면으로 장면 색인 가속을 읽고 바꾼다."""
import json
import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from qt_wait import wait_for
from test_web_library_page import window_factory  # noqa: F401
from test_web_search_pending import js
from test_web_settings_recommend import clock, core, settings  # noqa: F401


def test_scene_index_acceleration_is_saved_from_the_settings_page_and_unknown_values_are_refused(settings, core):
    window, bridge = settings
    assert json.loads(bridge.snapshot())['sceneIndexAcceleration'] == 'auto'
    assert json.loads(bridge.setSceneIndexAcceleration('cpu'))['sceneIndexAcceleration'] == 'cpu'
    assert core.scene_index_acceleration() == 'cpu'
    assert '장면 색인 가속' in json.loads(bridge.setSceneIndexAcceleration('gpu'))['error']
    assert json.loads(bridge.snapshot())['sceneIndexAcceleration'] == 'cpu'

    wait_for(lambda: js(window, '!!document.querySelector("[data-category=scenes]")'))
    js(window, 'document.querySelector("[data-category=scenes]").click()')
    chosen = 'document.querySelector("#settings-scene-acceleration-options [data-state=checked][role=radio]")?.value'
    wait_for(lambda: js(window, chosen) == 'cpu')
    js(window, 'document.querySelector("#settings-scene-acceleration-options [role=radio][value=auto]").click()')
    wait_for(lambda: core.scene_index_acceleration() == 'auto' and js(window, chosen) == 'auto')
