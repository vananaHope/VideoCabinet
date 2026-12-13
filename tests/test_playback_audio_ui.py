"""재생 화면의 음량·음소거·음량 평준화·음성 트랙. MainWindow에 가짜 플레이어를 넣고 실제 AppCore·임시 DB를 쓴다."""

from datetime import datetime, timezone
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from my_video_manager.audio import AudioTrack
from my_video_manager.core import AppCore, Command, CommandType, MediaInfo
from my_video_manager.ui import MainWindow
from qt_wait import wait_for, while_button_menu_open


class Media:
    def read(self, path):
        return MediaInfo(120, "matroska")

    def capture(self, path, destination, seconds):
        pass


JPN = dict(language="jpn", title="원어")
KOR = dict(language="kor", title="더빙")
COMMENTARY = dict(language="kor", title="해설")


class Player:
    """소리 값과 음성 트랙을 기록하는 가짜 플레이어. 파일 이름마다 트랙 목록을 Player.tracks에서 읽는다."""

    tracks = {}
    created = []

    def __init__(self, surface):
        self.created.append(self)
        self.options = (1, True)
        self.commands = []
        self.statuses = []
        self.positions = []
        self.paused = False
        self.closed = False
        self.volume = self.muted = self.normalization = None
        self.path = None
        self._tracks = ()
        self.selected = None

    def play(self, path, start, *, subtitle):
        # 실제 엔진처럼 파일을 연 뒤(file-loaded) 기억한 트랙을 고른다. 없으면 파일 기본(첫) 트랙이다.
        self.path = path
        specs = self.tracks.get(path.name, (JPN,))
        self._tracks = tuple(AudioTrack(index + 10, index + 1, channels="2ch", default=index == 0, **spec)
                             for index, spec in enumerate(specs))
        self.selected = self._tracks[0].id if self._tracks else None
        chooser = getattr(self, "chooser", None)
        track = chooser(self.audio_tracks()) if chooser else None
        if track is not None:
            self.selected = track.id

    def prefer_audio_track(self, chooser):
        self.chooser = chooser

    def audio_tracks(self):
        return tuple(AudioTrack(t.id, t.order, t.language, t.title, t.channels, t.default, t.id == self.selected)
                     for t in self._tracks)

    def select_audio_track(self, track_id):
        self.selected = track_id

    def selected_title(self):
        return next(t.title for t in self._tracks if t.id == self.selected)

    def set_volume(self, volume):
        self.volume = volume

    def set_muted(self, muted):
        self.muted = muted

    def set_loudness_normalization(self, enabled):
        self.normalization = enabled

    def prepare_close(self):
        pass

    def close(self):
        self.closed = True

    def take_positions(self):
        positions, self.positions = self.positions, []
        return positions

    def take_eof(self):
        return False

    def playback_options(self):
        return self.options

    def apply_playback_options(self, options):
        self.options = options

    def seek_to(self, position, *, resume=False):
        pass

    def pause(self):
        self.paused = True

    def show_status(self, text, duration):
        self.statuses.append(text)

    def execute(self, command):
        self.commands.append(command)


@pytest.fixture(scope="module")
def app(qapp):
    return qapp


@pytest.fixture
def make_window(tmp_path, app, monkeypatch):
    monkeypatch.setattr(Player, "tracks", {})
    monkeypatch.setattr(Player, "created", [])
    windows = []

    def make(names=("강의 01강.mkv", "강의 02강.mkv")):
        core = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc),
                       database=tmp_path / "data/library.sqlite3")
        for index, name in enumerate(names, 1):
            path = tmp_path / name
            if not path.exists():
                path.write_bytes(bytes([index]) * index)
                core.add_file(path)
        window = MainWindow(core, player_factory=Player)
        window.show()
        window.activateWindow()
        app.processEvents()
        windows.append(window)
        return window

    yield make
    for window in windows:
        window.tray.quit()
        window.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def play(window, index=0):
    videos = sorted(window.core.videos(), key=lambda video: video.title)
    window.play(videos[index].id)
    window.sync_position()
    QApplication.processEvents()
    return window.player


@pytest.fixture
def window(make_window):
    window = make_window()
    play(window)
    return window


def key(window, key, modifiers=Qt.KeyboardModifier.NoModifier):
    window.activateWindow()
    QApplication.processEvents()
    QTest.keyClick(QApplication.focusWidget() or window.surface, key, modifiers)
    QApplication.processEvents()


def press_times(window, qt_key, times):
    for _ in range(times):
        key(window, qt_key)


def rebind(window, command, keys):
    bindings = {row.command: row.keys for row in window.core.key_bindings()}
    bindings[command] = keys
    window.core.save_key_bindings(bindings)
    window.playback_page.refresh_key_help()


# --- #437 키로 음량·음소거 ---

def test_new_player_starts_at_full_volume_unmuted_without_normalization(window):
    assert (window.player.volume, window.player.muted, window.player.normalization) == (100, False, False)


def test_volume_keys_step_by_five_and_stop_at_the_edges(window):
    player = window.player
    key(window, Qt.Key.Key_0)
    assert player.statuses == []  # 100%에서 올리기는 바뀌지 않아 표시하지 않는다.
    key(window, Qt.Key.Key_9)
    assert (player.volume, player.statuses[-1]) == (95, "🔊 95%")
    press_times(window, Qt.Key.Key_9, 25)
    assert player.volume == 0
    assert player.statuses[-1] == "🔊 0%"
    count = len(player.statuses)
    key(window, Qt.Key.Key_9)
    assert len(player.statuses) == count
    key(window, Qt.Key.Key_0)
    assert (player.volume, player.statuses[-1]) == (5, "🔊 5%")
    assert player.commands == []  # 소리 명령은 엔진 명령이 아니라 앱 값으로 넣는다.


def test_mute_toggles_and_volume_change_unmutes(window):
    player = window.player
    press_times(window, Qt.Key.Key_9, 11)
    assert player.volume == 45
    key(window, Qt.Key.Key_M)
    assert (player.muted, player.volume, player.statuses[-1]) == (True, 45, "🔇 음소거")
    key(window, Qt.Key.Key_M)
    assert (player.muted, player.volume, player.statuses[-1]) == (False, 45, "🔊 45%")
    key(window, Qt.Key.Key_M)
    key(window, Qt.Key.Key_0)
    assert (player.muted, player.volume, player.statuses[-1]) == (False, 50, "🔊 50%")
    # 100%에서 올리기도 음소거는 푼다.
    press_times(window, Qt.Key.Key_0, 10)
    key(window, Qt.Key.Key_M)
    key(window, Qt.Key.Key_0)
    assert (player.muted, player.volume, player.statuses[-1]) == (False, 100, "🔊 100%")


def test_rebound_volume_and_mute_keys(window):
    rebind(window, Command(CommandType.CHANGE_VOLUME, -5), ("J",))
    rebind(window, Command(CommandType.TOGGLE_MUTE), ("K",))
    key(window, Qt.Key.Key_J)
    assert window.player.volume == 95
    key(window, Qt.Key.Key_9)
    assert window.player.volume == 95
    key(window, Qt.Key.Key_K)
    assert window.player.muted is True
    key(window, Qt.Key.Key_M)
    assert window.player.muted is True


def test_volume_and_mute_follow_the_next_video_and_emergency_hide(window):
    press_times(window, Qt.Key.Key_9, 4)
    key(window, Qt.Key.Key_M)
    first = window.player
    key(window, Qt.Key.Key_PageDown)
    assert window.player is not first
    assert (window.player.volume, window.player.muted) == (80, True)
    key(window, Qt.Key.Key_PageUp)
    assert (window.player.volume, window.player.muted) == (80, True)
    window.emergency_hide()
    QApplication.processEvents()
    window.tray.open()
    wait_for(window.isVisible)
    assert (window.core.audio.volume, window.core.audio.muted) == (80, True)
    assert (window.player.volume, window.player.muted) == (80, True)


def test_volume_follows_reel_items(window):
    from test_reel import mark
    core = window.core
    window.end_playback()
    for video in core.videos():
        mark(core, video, 10)
    core.audio.set_volume(30)
    window.reel.open()
    window.reel.start()
    window.sync_position()
    first = window.player
    assert first.volume == 30
    key(window, Qt.Key.Key_End)
    assert window.player is not first
    assert window.player.volume == 30


def test_restart_keeps_volume_and_normalization_but_not_mute(make_window):
    window = make_window()
    play(window)
    press_times(window, Qt.Key.Key_9, 3)
    key(window, Qt.Key.Key_M)
    window.core.audio.set_loudness_normalization(True)
    window.end_playback()
    again = make_window()
    player = play(again)
    assert (player.volume, player.muted, player.normalization) == (85, False, True)


def test_key_guide_lists_audio_commands(window):
    key(window, Qt.Key.Key_F1)
    text = window.playback_page.help_panel.text.text()
    for label in ("음량 5 내리기", "음량 5 올리기", "음소거 켜기 / 끄기", "음성 트랙 바꾸기", "음량 평준화 켜기 / 끄기"):
        assert label in text


# --- #438 음량 단추·팝업 ---

def test_volume_button_shows_volume_and_mute_and_follows_keys(window):
    page = window.playback_page
    assert page.volume_button.label == "100%"
    assert page.volume_button.icon_name == "volume-2"
    assert page.volume_button.accessibleName() == "음량 100%"
    key(window, Qt.Key.Key_9)
    assert page.volume_button.label == "95%"
    key(window, Qt.Key.Key_M)
    assert page.volume_button.label == "음소거"
    assert page.volume_button.icon_name == "volume-x"
    assert page.volume_button.accessibleName() == "음량 음소거"
    assert page.volume_button.toolTip() == "음량 음소거 · 올리기 0 / 내리기 9 · 음소거 M · 휠로 조절"
    rebind(window, Command(CommandType.CHANGE_VOLUME, 5), ("U",))
    assert page.volume_button.toolTip() == "음량 음소거 · 올리기 U / 내리기 9 · 음소거 M · 휠로 조절"
    key(window, Qt.Key.Key_M)
    assert page.volume_button.toolTip().startswith("음량 95% · ")
    page.volume_button.set_compact(True)
    assert (page.volume_button.text(), page.volume_button.label, page.volume_button.icon_name) == ("", "95%", "volume-2")


def wheel(widget, delta):
    center = QPointF(widget.rect().center())
    event = QWheelEvent(center, QPointF(widget.mapToGlobal(widget.rect().center())), QPoint(0, 0), QPoint(0, delta),
                        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(widget, event)
    QApplication.processEvents()


def test_wheel_over_volume_button_uses_the_volume_key_step(window):
    page = window.playback_page
    wheel(page.volume_button, -120)
    assert (window.player.volume, window.player.statuses[-1]) == (95, "🔊 95%")
    wheel(page.volume_button, -60)
    assert window.player.volume == 95
    wheel(page.volume_button, -60)
    assert window.player.volume == 90
    wheel(page.volume_button, 240)
    assert window.player.volume == 100


def test_volume_popup_slider_and_mute_follow_key_rules_and_return_focus(window):
    page = window.playback_page
    key(window, Qt.Key.Key_M)

    def during():
        panel = page.audio_panel
        assert panel.mute_box.isChecked()
        assert panel.slider.value() == 100
        panel.slider.setValue(40)
        assert (window.player.volume, window.player.muted, window.player.statuses[-1]) == (40, False, "🔊 40%")
        assert not panel.mute_box.isChecked()
        panel.mute_box.click()
        assert (window.player.muted, window.player.statuses[-1]) == (True, "🔇 음소거")

    while_button_menu_open(page.volume_button, page.volume_menu, during)
    assert page.volume_button.label == "음소거"
    wait_for(window.surface.hasFocus)
    key(window, Qt.Key.Key_M)
    assert window.player.muted is False


def test_playback_keys_work_while_volume_button_has_focus(window):
    page = window.playback_page
    page.volume_button.setFocus()
    key(window, Qt.Key.Key_9)
    assert window.player.volume == 95


# --- #439 음량 평준화 ---

def test_loudness_normalization_command_has_no_default_key_and_applies_immediately(window):
    assert window.core.command_for_key("N") is None
    rebind(window, Command(CommandType.TOGGLE_LOUDNESS_NORMALIZATION), ("N",))
    player = window.player
    key(window, Qt.Key.Key_N)
    assert (player.normalization, player.statuses[-1]) == (True, "음량 평준화 켜짐")
    key(window, Qt.Key.Key_PageDown)
    assert window.player.normalization is True
    key(window, Qt.Key.Key_N)
    assert (window.player.normalization, window.player.statuses[-1]) == (False, "음량 평준화 꺼짐")


def test_loudness_normalization_checkbox_in_popup(window):
    page = window.playback_page

    def during():
        assert not page.audio_panel.normalization_box.isChecked()
        page.audio_panel.normalization_box.click()

    while_button_menu_open(page.volume_button, page.volume_menu, during)
    assert (window.player.normalization, window.player.statuses[-1]) == (True, "음량 평준화 켜짐")
    assert window.core.audio.loudness_normalization


# --- #440 음성 트랙 고르기·기억 ---

def test_cycle_audio_track_wraps_and_is_remembered(make_window):
    Player.tracks = {"강의 01강.mkv": (JPN, KOR, COMMENTARY)}
    window = make_window()
    player = play(window)
    assert player.selected_title() == "원어"
    key(window, Qt.Key.Key_A)
    assert (player.selected_title(), player.statuses[-1]) == ("더빙", "음성 트랙 2/3 · 한국어")
    key(window, Qt.Key.Key_A)
    key(window, Qt.Key.Key_A)
    assert (player.selected_title(), player.statuses[-1]) == ("원어", "음성 트랙 1/3 · 일본어")
    key(window, Qt.Key.Key_A)
    # 다른 영상을 보고 돌아와도, 앱을 다시 켜도 고른 트랙으로 나온다.
    key(window, Qt.Key.Key_PageDown)
    key(window, Qt.Key.Key_PageUp)
    assert window.player.selected_title() == "더빙"
    window.end_playback()
    assert play(make_window()).selected_title() == "더빙"


def test_single_and_missing_audio_tracks_only_explain(make_window):
    Player.tracks = {"강의 01강.mkv": (JPN,), "강의 02강.mkv": ()}
    window = make_window()
    player = play(window)
    key(window, Qt.Key.Key_A)
    assert player.statuses[-1] == "음성 트랙이 하나뿐입니다"
    player = play(window, 1)
    key(window, Qt.Key.Key_A)
    assert player.statuses[-1] == "이 영상에는 음성이 없습니다"


def test_popup_lists_tracks_marks_current_and_hides_single_track(make_window):
    Player.tracks = {"강의 01강.mkv": (JPN, KOR, {}), "강의 02강.mkv": (JPN,)}
    window = make_window()
    play(window)
    page = window.playback_page
    seen = {}

    def during():
        panel = page.audio_panel
        seen["labels"] = [button.text() for button in panel.track_buttons]
        seen["checked"] = [button.isChecked() for button in panel.track_buttons]
        seen["no_audio"] = panel.no_audio_label.isVisible()
        panel.track_buttons[2].click()

    while_button_menu_open(page.volume_button, page.volume_menu, during)
    assert seen == {"labels": ["일본어 · 원어 · 2ch", "한국어 · 더빙 · 2ch", "트랙 3 · 2ch"],
                    "checked": [True, False, False], "no_audio": False}
    assert window.player.selected == 12
    assert window.player.statuses[-1] == "음성 트랙 3/3 · 트랙 3"
    play(window, 1)

    def single():
        seen["single"] = (page.audio_panel.track_buttons, page.audio_panel.tracks_box.isVisible(),
                          page.audio_panel.no_audio_label.isVisible())

    while_button_menu_open(page.volume_button, page.volume_menu, single)
    assert seen["single"] == ([], False, False)
    play(window, 0)
    assert window.player.selected == 12


def test_no_audio_popup_keeps_the_slider(make_window):
    Player.tracks = {"강의 01강.mkv": ()}
    window = make_window()
    play(window)
    page = window.playback_page
    seen = []
    while_button_menu_open(page.volume_button, page.volume_menu, lambda: seen.append(
        (page.audio_panel.no_audio_label.isVisible(), page.audio_panel.slider.isEnabled())))
    assert seen == [(True, True)]


def test_remembered_track_missing_from_file_falls_back_to_default(make_window, tmp_path):
    Player.tracks = {"강의 01강.mkv": (JPN, KOR, COMMENTARY)}
    window = make_window()
    play(window)
    key(window, Qt.Key.Key_A)
    key(window, Qt.Key.Key_A)
    assert window.player.selected_title() == "해설"
    window.end_playback()
    Player.tracks = {"강의 01강.mkv": (JPN, KOR)}
    assert play(window).selected_title() == "원어"


def test_renamed_file_keeps_the_remembered_track(make_window, tmp_path):
    Player.tracks = {"강의 01강.mkv": (JPN, KOR), "옮긴 강의.mkv": (JPN, KOR)}
    window = make_window(("강의 01강.mkv",))
    play(window)
    key(window, Qt.Key.Key_A)
    video_id = window.core.playback.session.video_id
    window.end_playback()
    (tmp_path / "강의 01강.mkv").rename(tmp_path / "옮긴 강의.mkv")
    window.core.add_file(tmp_path / "옮긴 강의.mkv")
    window.play(video_id)
    window.sync_position()
    assert window.player.path.name == "옮긴 강의.mkv"
    assert window.player.selected_title() == "더빙"


# --- #441 시리즈 화가 음성 트랙 선택을 따른다 ---

SERIES = ("시리즈 01화.mkv", "시리즈 02화.mkv", "시리즈 03화.mkv", "시리즈 04화.mkv")


def series_window(make_window):
    window = make_window(SERIES)
    assert window.core.series_for_video(window.core.videos()[0].id) is not None
    return window


def test_series_episodes_follow_language_and_title_then_language_then_order(make_window):
    Player.tracks = {
        "시리즈 01화.mkv": (JPN, KOR, COMMENTARY),
        # 순서가 달라도 같은 언어+제목을 고른다.
        "시리즈 02화.mkv": (COMMENTARY, JPN, KOR),
        # 같은 제목이 없으면 같은 언어.
        "시리즈 03화.mkv": (JPN, dict(language="kor", title="Korean")),
        # 언어 정보가 없으면 순서.
        "시리즈 04화.mkv": ({}, {}, {}),
    }
    window = series_window(make_window)
    play(window, 0)
    key(window, Qt.Key.Key_A)
    assert window.player.selected_title() == "더빙"
    assert play(window, 1).selected_title() == "더빙"
    assert play(window, 2).selected_title() == "Korean"
    assert play(window, 3).selected == 11


def test_series_episode_without_match_uses_default_and_direct_choice_wins(make_window):
    Player.tracks = {
        "시리즈 01화.mkv": (JPN, KOR, COMMENTARY),
        "시리즈 02화.mkv": (JPN, KOR, COMMENTARY),
        "시리즈 03화.mkv": (JPN,),
    }
    window = series_window(make_window)
    play(window, 1)
    key(window, Qt.Key.Key_A)
    key(window, Qt.Key.Key_A)
    assert window.player.selected_title() == "해설"  # 2화는 직접 정함
    # 직접 고른 적 없는 1화는 2화에서 고른 해설로 나온다. 1화에서 다시 고르면 시리즈 마지막 선택이 바뀐다.
    assert play(window, 0).selected_title() == "해설"
    key(window, Qt.Key.Key_A)
    key(window, Qt.Key.Key_A)
    assert window.player.selected_title() == "더빙"
    assert play(window, 1).selected_title() == "해설"
    assert play(window, 2).selected_title() == "원어"  # 3화에는 3번째 트랙이 없다


def test_series_choice_is_used_in_reel_items(make_window):
    from test_reel import mark
    Player.tracks = {name: (JPN, KOR) for name in SERIES}
    window = series_window(make_window)
    play(window, 0)
    key(window, Qt.Key.Key_A)
    window.end_playback()
    second = sorted(window.core.videos(), key=lambda video: video.title)[1]
    mark(window.core, second, 10)
    window.reel.open()
    window.reel.start()
    window.sync_position()
    assert window.player.path.name == "시리즈 02화.mkv"
    assert window.player.selected_title() == "더빙"


def test_episode_removed_from_series_keeps_only_its_own_choice(make_window):
    Player.tracks = {name: (JPN, KOR) for name in SERIES}
    window = series_window(make_window)
    core = window.core
    ordered = sorted(core.videos(), key=lambda video: video.title)
    series = core.series_for_video(ordered[0].id)
    core.update_series(series.id, name=series.name, video_ids=tuple(video.id for video in ordered[:3]))
    assert core.series_for_video(ordered[3].id) is None
    play(window, 0)
    key(window, Qt.Key.Key_A)
    assert play(window, 1).selected_title() == "더빙"
    assert play(window, 3).selected_title() == "원어"


def test_track_from_popup_opened_on_previous_video_is_ignored(make_window):
    Player.tracks = {"강의 01강.mkv": (JPN, KOR), "강의 02강.mkv": (KOR, JPN)}
    window = make_window()
    play(window)
    page = window.playback_page
    page.show_audio_panel()
    stale = page.audio_panel.track_buttons[1]
    # 팝업이 열린 채로 다음 영상으로 자동 전환된 것과 같다.
    second = play(window, 1)
    stale.click()
    assert second.selected_title() == "더빙"
    window.end_playback()
    assert play(window, 1).selected_title() == "더빙"
    assert play(window, 0).selected_title() == "원어"


def test_deleted_series_choice_does_not_follow_a_reused_series_id(make_window):
    Player.tracks = {name: (JPN, KOR) for name in SERIES}
    window = series_window(make_window)
    core = window.core
    play(window, 0)
    key(window, Qt.Key.Key_A)
    window.end_playback()
    old = core.series_for_video(sorted(core.videos(), key=lambda video: video.title)[0].id)
    # 자동 묶기(regroup)가 더는 맞지 않는 시리즈를 지우는 것과 같다.
    with core._connect() as db:
        db.execute("DELETE FROM series WHERE id=?", (old.id,))
    ordered = sorted(core.videos(), key=lambda video: video.title)
    created = core.create_series("새 시리즈", (ordered[2].id, ordered[3].id))
    assert created.id == old.id
    assert play(window, 2).selected_title() == "원어"
