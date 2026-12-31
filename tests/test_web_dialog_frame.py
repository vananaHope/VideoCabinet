"""#296 공용 대화상자 틀: 어느 대화상자든 같은 면·제목·설명·단추 줄이고, 끝내는 동작은 오른쪽 아래 [취소][확인]이다."""
import json

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import qGray
from PySide6.QtQuickWidgets import QQuickWidget
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from my_video_manager.random_continuous_play import RandomPlayScope
from my_video_manager.web_dialogs_entries import TagManager
from test_emergency_hide_ui import app, window  # noqa: F401
from test_emergency_hide_dialogs_ui import js, rename_dialog, settle, view
from test_web_dialogs import within
from qt_wait import wait_for

OPEN = "Array.from(document.querySelectorAll('[role=dialog], [role=alertdialog]')).filter(e => e.getClientRects().length).at(-1)"

# 보이는 결과만 잰다: 계산된 면·글자 모양, 틀 폭, 단추 줄의 위치와 단추 색(주 색·위험 색·윤곽선).
MEASURE = f"""(() => {{
  const content = {OPEN}
  if (!content) return null
  const tone = name => {{ const e = document.createElement('div'); e.style.background = `var(${{name}})`; document.body.append(e); const value = getComputedStyle(e).backgroundColor; e.remove(); return value }}
  const box = e => e.getBoundingClientRect()
  const style = getComputedStyle(content), frame = box(content)
  const title = content.querySelector('h2'), description = title.nextElementSibling
  const footer = content.lastElementChild, end = footer.lastElementChild
  const buttons = Array.from(end.querySelectorAll('button'))
  const kind = b => {{ const s = getComputedStyle(b); return s.backgroundColor === tone('--primary') ? 'primary'
    : s.backgroundColor === tone('--destructive') ? 'destructive' : s.borderTopWidth !== '0px' ? 'outline' : 'other' }}
  return JSON.stringify({{
    look: [style.borderRadius, style.padding, style.borderTopWidth, style.backgroundColor, style.boxShadow, style.rowGap,
      getComputedStyle(content.parentElement).backgroundColor, getComputedStyle(title).fontSize, getComputedStyle(title).fontWeight,
      getComputedStyle(description).fontSize, getComputedStyle(description).color, Math.round(box(title).top - frame.top)],
    width: Math.round(frame.width),
    footer: footer.tagName,
    end: buttons.map(b => [b.textContent, kind(b)]),
    right: Math.round(frame.left + content.clientLeft + content.clientWidth - parseFloat(style.paddingRight) - box(buttons.at(-1)).right),
    bottom: Math.round(frame.top + content.clientTop + content.clientHeight - parseFloat(style.paddingBottom) - box(footer).bottom),
    row: buttons.every((b, i) => !i || Math.abs(box(b).top - box(buttons[0]).top) < 1 && box(buttons[i - 1]).right <= box(b).left),
    start: footer.childElementCount > 1 && box(footer.firstElementChild).right <= box(buttons[0]).left,
  }})
}})()"""


def measure(window):
    shown = []
    def ready():
        result = js(window, MEASURE)
        shown[:] = [result]
        return result is not None
    wait_for(ready)
    settle(window)
    return json.loads(js(window, MEASURE))


def focus_view(window):
    """Qt 초점을 웹 뷰에 둔다. 앞 대화상자가 닫힌 뒤 늦게 돌려주는 초점보다 나중에 준다."""
    def focused():
        window.activateWindow()
        window.web_host.view.setFocus()
        return view(window).hasFocus()
    wait_for(focused)


def closed(window):
    wait_for(lambda: js(window, f"!{OPEN}") and not window.web_host.dialogs.blocks_shell_actions)


def wait_container_viewport(window, *, open_dialog=False):
    web_view = window.web_host.view
    container = window.web_host.dialogs.container
    target = container if container is not None else web_view
    wait_for(lambda: web_view.size() == target.size()
             and js(window, 'innerWidth') == target.width()
             and js(window, 'innerHeight') == target.height()
             and (not open_dialog or js(window, f"!!{OPEN}")))
    settle(window)


def test_every_dialog_shares_frame_and_bottom_right_buttons(window):
    window.resize(1100, 720)
    host, dialogs = window.web_host, window.web_host.dialogs
    wait_for(lambda: window.loaded and 'library' in host._ready_pages)
    shots = {}

    def task():
        shots['task'] = measure(window)
    within(rename_dialog(window), dialogs, task)

    def manager():
        shots['manager'] = measure(window)
    within(lambda: TagManager(window.core, window).exec(), dialogs, manager)

    def exclude():
        shots['confirm'] = measure(window)
    within(window.library_page.library_controls.exclude, dialogs, exclude)

    focus_view(window)
    js(window, "document.getElementById('library-grid').focus()")
    QTest.keyClick(view(window), Qt.Key.Key_F1)
    shots['guide'] = measure(window)
    QTest.keyClick(view(window), Qt.Key.Key_Escape)
    closed(window)

    # 닫은 키 안내가 초점을 격자로 돌려준 뒤에 무작위 범위 단추로 옮긴다.
    wait_for(lambda: js(window, "document.activeElement?.id") == 'library-grid')
    js(window, "document.querySelector('[data-page=library] [aria-label=\"무작위 재생 범위\"]').focus()")
    wait_for(lambda: js(window, "document.activeElement?.getAttribute('aria-label')") == '무작위 재생 범위')
    focus_view(window)
    QTest.keyClick(view(window), Qt.Key.Key_Down)
    # 메뉴가 뜨면 End로 마지막 항목('태그에서…')에 간다. 첫 초점이 메뉴 자체여도 End가 항목으로 옮긴다.
    wait_for(lambda: js(window, "!!document.querySelector('[data-slot=dropdown-menu-content]')"))
    QTest.keyClick(view(window), Qt.Key.Key_End)
    wait_for(lambda: js(window, "document.activeElement?.textContent.startsWith('태그에서')") is True)
    QTest.keyClick(view(window), Qt.Key.Key_Return)
    shots['random'] = measure(window)
    QTest.keyClick(view(window), Qt.Key.Key_Escape)
    closed(window)

    window.navigate_web_tab('settings')
    wait_for(lambda: host.active_tab == 'settings')
    js(window, "document.querySelector('#settings-category [data-category=keys]').click()")
    wait_for(lambda: js(window, "!!document.querySelector('button[data-command]')?.getClientRects().length"))
    js(window, "document.querySelector('button[data-command]').click()")
    shots['capture'] = measure(window)
    QTest.keyClick(view(window), Qt.Key.Key_Escape)
    closed(window)

    # 면·덮개·제목·설명 모양과 제목 자리는 어느 대화상자든 같다.
    looks = {name: shot['look'] for name, shot in shots.items()}
    assert len({json.dumps(look) for look in looks.values()}) == 1, looks
    # 폭은 확인·짧은 입력 512px, 업무 대화상자 640px, 키 안내 896px 그대로다.
    assert {name: shot['width'] for name, shot in shots.items()} == {
        'task': 640, 'manager': 640, 'confirm': 512, 'guide': 896, 'random': 512, 'capture': 512}
    # 단추 줄은 틀의 마지막 줄이고, 끝내는 동작은 한 줄로 오른쪽 아래 끝에 붙는다.
    for name, shot in shots.items():
        assert shot['footer'] == 'FOOTER' and shot['right'] == 0 and shot['bottom'] == 0 and shot['row'], (name, shot)
    assert shots['task']['end'] == [['취소', 'outline'], ['저장', 'primary']]
    assert shots['manager']['end'] == [['닫기', 'outline']] and shots['manager']['start']
    assert shots['confirm']['end'][0] == ['취소', 'outline'] and shots['confirm']['end'][1][1] == 'destructive'
    assert shots['guide']['end'] == [['닫기', 'outline']] and shots['guide']['start']
    assert shots['random']['end'] == [['취소', 'outline'], ['재생', 'primary']]
    assert shots['capture']['end'] == [['캡처 취소', 'outline']]


# 재생 중 컨테이너의 틀 위치·모서리, 본문과 단추 줄이 겹치지 않는지, 확인 단추 가운데 좌표.
CONTAINED = """(() => {
  const frame = document.querySelector('[data-dialog-frame]'), body = frame.querySelector('[data-dialog-body]'), footer = frame.querySelector('footer')
  const box = e => e.getBoundingClientRect(), confirm = Array.from(footer.querySelectorAll('button')).at(-1), target = box(confirm)
  return JSON.stringify({
    frame: [Math.round(box(frame).left), Math.round(box(frame).top), Math.ceil(box(frame).width), Math.ceil(box(frame).height)],
    radius: getComputedStyle(frame).borderTopLeftRadius,
    frame_scrolls: frame.scrollHeight > frame.clientHeight,
    body_spills: getComputedStyle(body).overflowY === 'visible' && body.scrollHeight > body.clientHeight,
    body_scrolls: body.scrollHeight > body.clientHeight,
    gap: Math.round(box(footer).top - box(body).bottom),
    confirm: [Math.round(target.left + target.width / 2), Math.round(target.top + target.height / 2)],
  })
})()"""


def test_playback_container_stays_in_window_and_long_body_keeps_buttons_reachable(window):
    """재생 중 무작위 범위(태그 35개, 긴 이름)는 원래 창 안의 각진 틀에 들고, 본문만 스크롤해 [취소][확인]이 보이고 눌린다."""
    window.resize(1100, 720)
    wait_for(lambda: window.loaded)
    core, dialogs = window.core, window.web_host.dialogs
    first, other = core.videos()
    for index in range(35):
        core.add_video_tag(other.id, f'{index:02d} 긴 태그 이름 ' + '한글태그' * 8)
    chosen = tuple(tag.id for tag in core.video_tags(other.id)[:3])
    window.play(first.id, random_scope=RandomPlayScope('tags', tag_ids=chosen))
    shots = {}

    def check():
        wait_for(lambda: dialogs.container is not None and dialogs.container.isVisible())
        container = dialogs.container
        shots['frame'] = measure(window)
        wait_for(lambda: [container.width(), container.height()] == json.loads(js(window, CONTAINED))['frame'][2:])
        wait_container_viewport(window)
        wait_for(lambda: [container.width(), container.height()] == json.loads(js(window, CONTAINED))['frame'][2:])
        shots['contained'] = layout = json.loads(js(window, CONTAINED))
        shots['container'] = [container.width(), container.height()]
        # 화면에서 확인 단추를 누른다. 단추가 본문에 덮여 있거나 틀 밖으로 밀려 있으면 대화상자가 닫히지 않는다.
        QTest.mouseClick(view(window), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(*layout['confirm']))
        wait_for(lambda: not dialogs.active)
    within(window.playback_page.random_scope_button.click, dialogs, check)
    # 옮겨 띄운 웹 뷰의 JS 응답이 창을 닫은 뒤에 오지 않게 한 번 왕복해 둔다.
    js(window, '1')

    contained, frame = shots['contained'], shots['frame']
    # 틀은 원래 창 크기 안에서 내용 크기를 갖고, 컨테이너 창은 그 크기다. 왼쪽 위에 붙고 모서리가 각지다.
    assert contained['frame'][:2] == [0, 0] and contained['radius'] == '0px', contained
    assert shots['container'] == contained['frame'][2:], shots
    assert shots['container'][0] <= window.width() and shots['container'][1] <= window.height(), shots
    # 태그 후보가 창보다 길어도 본문만 스크롤하고, 본문이 단추 줄 위로 넘치지 않는다.
    assert contained['body_scrolls'] and not contained['body_spills'] and not contained['frame_scrolls'], contained
    assert contained['gap'] >= 0, contained
    assert frame['end'] == [['취소', 'outline'], ['확인', 'primary']] and frame['right'] == 0 and frame['bottom'] == 0, frame
    assert core.random_continuous_scope == RandomPlayScope('tags', tag_ids=chosen)


def test_container_waits_for_a_full_dialog_frame():
    from PySide6.QtGui import QColor, QImage
    from my_video_manager.web_dialogs_host import has_dialog_frame
    from my_video_manager.web_tokens import web_tokens

    colors = web_tokens()['colors']
    image = QImage(896, 298, QImage.Format.Format_RGB32)
    assert not has_dialog_frame(QImage())
    for background in (colors['background'], 'white', colors['popover']):
        image.fill(QColor(background))
        assert not has_dialog_frame(image)
    image.setPixelColor(0, 0, QColor(colors['border']))
    assert not has_dialog_frame(image)
    for x in range(image.width()):
        image.setPixelColor(x, 0, QColor(colors['border']))
    for y in range(image.height()):
        image.setPixelColor(0, y, QColor(colors['border']))
    assert has_dialog_frame(image)
    image.setDevicePixelRatio(2)
    assert has_dialog_frame(image)
    # 뷰만 먼저 커졌을 때 오른쪽이나 아래쪽에는 이전 화면이 남을 수 있다.
    image.setPixelColor(image.width() - 7, image.height() - 7, QColor('white'))
    assert not has_dialog_frame(image)
    image.fill(QColor('white'))
    assert not has_dialog_frame(image)


@pytest.mark.parametrize('finish', ['paint', 'same-dialog', 'hide', 'deadline', 'no-renderer'])
def test_dialog_does_not_reveal_a_previous_dialog_before_paint(qapp, monkeypatch, finish):
    from types import SimpleNamespace
    from PySide6.QtCore import QThreadPool
    from PySide6.QtGui import QImage, QPaintEvent
    from PySide6.QtWidgets import QWidget
    from my_video_manager import web_dialogs_host as dialogs

    class Renderer(QWidget):
        unread = blank = False

        def grabFramebuffer(self):
            if self.unread:
                return QImage()
            image = QImage(60, 60, QImage.Format.Format_RGB32)
            image.fill(0)
            if self.blank:
                return image
            # 창을 열자마자 읽으면 직전 대화상자의 온전한 테두리가 남아 있다.
            image.setPixel(6, 0, 0xffffff)
            image.setPixel(0, 6, 0xffffff)
            return image

    monkeypatch.setattr(dialogs, 'QApplication', SimpleNamespace(platformName=lambda: 'windows'))
    monkeypatch.setattr(dialogs, 'QQuickWidget', Renderer)
    queued = []
    monkeypatch.setattr(QThreadPool, 'globalInstance', lambda: SimpleNamespace(start=queued.append))
    painted = []

    def paint_dialog(visible):
        painted.append(visible)
        if finish == 'same-dialog':  # 웹 화면이 바로 따르고, 다시 그린 대화상자가 직전 그림과 화소까지 같다.
            renderer.blank = not visible

    owner = SimpleNamespace(window=QWidget(), host=SimpleNamespace(view=QWidget()), paint_dialog=paint_dialog)
    renderer = Renderer(owner.host.view)
    container = dialogs.DialogContainer(owner)
    try:
        container.show()
        first = container.first_frame
        assert container.windowOpacity() == 0 and first.renderer is renderer
        container.hide()
        assert first.completed is None and not container.deadline.isActive()
        if finish == 'no-renderer':
            renderer.setParent(owner.window)
        container.show()
        first.check()
        if finish != 'no-renderer':
            assert container.first_frame is not first and container.windowOpacity() == 0
        if finish in ('paint', 'hide'):
            # 첫 Paint에서도 같은 크기의 옛 대화상자가 올 수 있다.
            qapp.sendEvent(renderer, QPaintEvent(renderer.rect()))
            qapp.processEvents()
            assert container.windowOpacity() == 0
            # 읽지 못한 그림은 지워진 화면으로 치지 않는다.
            renderer.unread = True
            container.first_frame.check()
            assert container.windowOpacity() == 0 and painted[-1] is False
            # 대화상자가 지워진 화면을 본 다음에 그리게 하므로 이전과 같은 내용도 새로 그려진 것이다.
            renderer.unread, renderer.blank = False, True
            container.first_frame.check()
            assert container.windowOpacity() == 0 and painted[-1] is True
            renderer.blank = False
            qapp.sendEvent(renderer, QPaintEvent(renderer.rect()))
            wait_for(lambda: queued or container.windowOpacity() == 1, timeout=1)
            assert container.windowOpacity() == 0 and len(queued) == 1
            if finish == 'hide':
                container.hide()
                container.show()
            queued.pop()()
            if finish == 'hide':
                qapp.processEvents()
                assert container.windowOpacity() == 0 and container.deadline.isActive()
                container.deadline.timeout.emit()
            wait_for(lambda: container.windowOpacity() == 1, timeout=1)
        elif finish == 'same-dialog':
            qapp.sendEvent(renderer, QPaintEvent(renderer.rect()))
            wait_for(lambda: queued, timeout=1)
            assert container.deadline.isActive() and container.windowOpacity() == 0
            queued.pop()()
            wait_for(lambda: container.windowOpacity() == 1, timeout=1)
        elif finish == 'deadline':
            container.deadline.timeout.emit()
        assert container.first_frame is None and painted[-1] is True and not container.deadline.isActive()
        assert container.windowOpacity() == 1
    finally:
        container.hide()
        owner.window.deleteLater()
        owner.host.view.deleteLater()


@pytest.mark.parametrize('scale', [1, 1.5, 2])
def test_confirm_frame_is_a_centred_panel_on_an_empty_background(qapp, scale):
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QColor, QImage, QPainter
    from my_video_manager.web_dialogs_host import has_confirm_frame
    from my_video_manager.web_tokens import web_tokens

    colors = web_tokens()['colors']

    def draw(*boxes, background=colors['background']):
        image = QImage(round(640 * scale), round(320 * scale), QImage.Format.Format_RGB32)
        image.setDevicePixelRatio(scale)
        image.fill(QColor(background))
        painter = QPainter(image)
        painter.setPen(QColor(colors['border']))
        painter.setBrush(QColor(colors['popover']))
        for x, y, w, h in boxes:
            painter.drawRoundedRect(QRectF(x, y, w, h), 12, 12)
        painter.end()
        return image

    assert not has_confirm_frame(QImage())
    for background in (colors['background'], 'white', colors['popover']):
        assert not has_confirm_frame(draw(background=background))
    panel = (64, 60, 512, 200)
    assert has_confirm_frame(draw(panel))
    assert has_confirm_frame(draw((63, 61, 512, 200)))  # 화면 배율 때문에 조금 치우친 판
    assert not has_confirm_frame(draw((0, 0, 639, 319)))  # 창을 채운 일반 대화상자
    assert not has_confirm_frame(draw((16, 60, 400, 200)))  # 이전 목록처럼 한쪽에 놓인 판
    # 뷰만 먼저 커졌을 때 오른쪽과 아래에 남는 하얀 여백
    for strip in ((600, 0, 40, 320), (0, 300, 640, 20)):
        image = draw(panel)
        painter = QPainter(image)
        painter.fillRect(QRectF(*strip), QColor('white'))
        painter.end()
        assert not has_confirm_frame(image)
    # 반투명 덮개는 조각마다 색이 한 단계 다르게 그려질 수 있다.
    image = draw(panel)
    edge = round(620 * scale)
    for x in range(edge, image.width()):
        for y in range(image.height()):
            image.setPixelColor(x, y, QColor(colors['background']).lighter(112))
    assert image.pixel(edge, 6) != image.pixel(6, 6) and has_confirm_frame(image)


PLAYBACK_CONFIRMS = {'onscreen-region-delete': '영역 지우기', 'video-exclude': '확인', 'scene-index': '색인 시작'}


@pytest.fixture
def confirm_over_playback(window, monkeypatch):
    """재생 중 확인 창만 있는 대화상자를 연다. 창을 투명하게 여는 Windows·X11의 길로 실제 웹 화면을 그린다."""
    from types import SimpleNamespace
    from my_video_manager import web_dialogs_host
    from my_video_manager.onscreen_subtitles import RegionRect

    if QApplication.platformName() == 'offscreen':
        monkeypatch.setattr(web_dialogs_host, 'QApplication', SimpleNamespace(platformName=lambda: 'xcb'))
    window.resize(1100, 720)
    host, core = window.web_host, window.core
    wait_for(lambda: window.loaded and 'library' in host._ready_pages)
    video = core.videos()[0]
    core._onscreen._ocr = SimpleNamespace(language_available=lambda language: True)
    core.add_onscreen_subtitle_region(video.id, RegionRect(0.1, 0.7, 0.8, 0.2), 'en')
    region, = core.onscreen_subtitle_regions(video.id)
    window.play(video.id)

    def open_confirm(kind, callback):
        context = {'region_id': region.id} if kind == 'onscreen-region-delete' else {}

        def check():
            wait_for(lambda: host.dialogs.container is not None)
            callback(host.dialogs.container)
        within(lambda: host.dialogs.run(kind, video_id=video.id, **context), host.dialogs, check)
    return open_confirm


def confirm_button(window, label):
    """확인 창의 단추 가운데 좌표. 웹 화면이 옮긴 창 크기로 배치된 뒤에 잰다."""
    wait_container_viewport(window, open_dialog=True)
    return QPoint(*json.loads(js(window, f"""(() => {{
      const box = Array.from({OPEN}.querySelectorAll('button')).find(b => b.textContent === '{label}').getBoundingClientRect()
      return JSON.stringify([Math.round(box.left + box.width / 2), Math.round(box.top + box.height / 2)])
    }})()""")))


@pytest.mark.parametrize('kind', PLAYBACK_CONFIRMS)
def test_confirmation_during_playback_appears_when_drawn_not_at_the_deadline(
        window, confirm_over_playback, monkeypatch, kind):
    from my_video_manager.web_dialogs_host import DialogContainer
    renderer = window.web_host.view.findChild(QQuickWidget)
    reveal, revealed = DialogContainer.reveal, []

    def record(container):
        revealed.append((container.deadline.isActive(), renderer.grabFramebuffer()))
        reveal(container)
    monkeypatch.setattr(DialogContainer, 'reveal', record)

    def check(container):
        wait_for(lambda: container.windowOpacity() == 1)
        target = confirm_button(window, PLAYBACK_CONFIRMS[kind])
        final = renderer.grabFramebuffer()
        (before_deadline, shown), = revealed
        assert before_deadline
        # 보인 순간의 화면에서 확인 단추 자리에 확인 창이 그려져 있고 둘레는 빈 바탕이다. 이전 목록이나 빈 화면이 아니다.
        w, h, scale = shown.width(), shown.height(), shown.devicePixelRatio()
        assert shown.size() == final.size()
        background = qGray(final.pixel(6, 6))
        assert all(abs(qGray(shown.pixel(x, y)) - background) <= 4 for x in (6, w - 7) for y in (6, h - 7))
        assert qGray(shown.pixel(round(target.x() * scale), round(target.y() * scale))) - background > 8
        revealed.clear()
    # 두 번째에는 직전에 닫은 같은 확인 창이 웹 뷰에 남아 있다.
    for _ in range(2):
        confirm_over_playback(kind, check)
    # 확인 창은 직전 대화상자의 창 크기로 열린다. 넓은 하이라이트 창 뒤에도, 그 창을 새 확인 창으로 잘못 알지 않는다.
    dialogs = window.web_host.dialogs
    within(window.show_highlights, dialogs, lambda: wait_for(lambda: dialogs.container and dialogs.container.windowOpacity() == 1))
    revealed.clear()
    confirm_over_playback(kind, check)


@pytest.mark.parametrize('press', ['click', 'keys'])
def test_region_is_not_deleted_before_its_confirmation_is_visible(window, confirm_over_playback, monkeypatch, press):
    from my_video_manager import web_dialogs_host
    core = window.core
    video = core.videos()[0]
    # 렌더러가 확인 창을 늦게 그리는 동안을 붙잡아 둔다.
    monkeypatch.setattr(web_dialogs_host.DialogContainer, 'new_dialog_frame', lambda self, image: False)

    def delete(target):
        if press == 'click':
            QTest.mouseClick(view(window), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, target)
        else:  # 초점은 취소에서 시작한다.
            QTest.keyClick(view(window), Qt.Key.Key_Tab)
            QTest.keyClick(view(window), Qt.Key.Key_Return)

    def check(container):
        target = confirm_button(window, PLAYBACK_CONFIRMS['onscreen-region-delete'])
        wait_for(lambda: js(window, "document.activeElement.textContent") == '취소')
        delete(target)
        js(window, '1')  # 입력이 갔다면 웹 화면이 처리하고 지우기 요청을 보낼 때까지 기다린다.
        QTest.qWait(200)
        assert core.onscreen_subtitle_regions(video.id)
        assert window.web_host.dialogs.active and container.windowOpacity() == 0
        container.reveal()
        delete(target)
        wait_for(lambda: not window.web_host.dialogs.active)
        assert not core.onscreen_subtitle_regions(video.id)
    confirm_over_playback('onscreen-region-delete', check)


def test_escape_cancels_a_confirmation_before_it_is_visible(window, confirm_over_playback, monkeypatch):
    from my_video_manager import web_dialogs_host
    monkeypatch.setattr(web_dialogs_host.DialogContainer, 'new_dialog_frame', lambda self, image: False)

    def check(container):
        confirm_button(window, '취소')
        QTest.keyClick(view(window), Qt.Key.Key_Escape)
        wait_for(lambda: not window.web_host.dialogs.active)
    confirm_over_playback('onscreen-region-delete', check)
    assert window.core.onscreen_subtitle_regions(window.core.videos()[0].id)


def test_highlights_close_button_follows_window_resized_during_playback(window):
    window.resize(1100, 720)
    host = window.web_host
    wait_for(lambda: window.loaded and 'library' in host._ready_pages)
    window.play(window.core.videos()[0].id)

    def close_highlights():
        wait_for(lambda: host.dialogs.container is not None and host.dialogs.container.isVisible())
        wait_for(lambda: js(window, "!!document.querySelector('[data-dialog-frame] footer button')"))
        # 이동 전 뷰에서 온 응답이 현재 창의 모양을 대신하지 않게 한다.
        width = min(window.width(), 896)
        wait_for(lambda: host.dialogs.container.width() == width
                 and [host.dialogs.container.width(), host.dialogs.container.height()] == json.loads(js(window, CONTAINED))['frame'][2:])
        wait_container_viewport(window)
        layout = json.loads(js(window, CONTAINED))
        assert layout['frame'][2:] == [width, host.view.height()]
        point = QPoint(*layout['confirm'])
        assert host.view.rect().contains(point)
        # 창이 보이기 전의 클릭은 앱이 막는다.
        wait_for(lambda: host.dialogs.container.windowOpacity() == 1)
        QTest.mouseClick(view(window), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
        wait_for(lambda: not host.dialogs.active)

    # 첫 창을 닫고 계속 재생해도 다음 창은 바뀐 주 창 너비를 따라야 한다.
    for width in (780, 1100):
        window.resize(width, 590)
        within(window.show_highlights, host.dialogs, close_highlights)
        assert window.core.playback.session is not None
