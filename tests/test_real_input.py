import os
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
APP, OTHER = 10, 20
OTHER_PROCESS = os.getpid() + 1


class Desktop:
    def __init__(self):
        self.front, self.pointer, self.sent = OTHER, (900, 900), []
        self.shown_at = {(300, 112): APP, (900, 900): OTHER}
        self.pointer_goes_to = None
        self.moves = self.knows_frame = True
        self.covered_after_move = False
        self.topmost = False

    def GetForegroundWindow(self):
        return self.front

    def GetWindowThreadProcessId(self, handle, owner):
        owner._obj.value = {APP: os.getpid(), OTHER: OTHER_PROCESS}.get(handle, 0)

    def SetWindowPos(self, handle, order, *place):
        self.topmost = order == -1

    def GetWindowRect(self, handle, frame):
        frame._obj.left, frame._obj.top = 100, 100
        return self.knows_frame

    def WindowFromPoint(self, point):
        return self.shown_at.get((point.x, point.y))

    def GetAncestor(self, handle, kind):
        return handle

    def SetCursorPos(self, x, y):
        if self.moves:
            self.pointer = self.pointer_goes_to or (x, y)
        if self.covered_after_move:
            self.shown_at[x, y] = OTHER
        return self.moves

    def GetCursorPos(self, point):
        point._obj.x, point._obj.y = self.pointer
        return True

    def mouse_event(self, kind, *rest):
        self.sent.append(('mouse', kind, self.pointer))
        self.front = self.shown_at[self.pointer]

    def MapVirtualKeyW(self, vk, kind):
        return 0

    def keybd_event(self, vk, scan, flags, extra):
        self.sent.append(('key', vk, flags))


@pytest.fixture
def desktop():
    return Desktop()


@pytest.fixture
def keyboard(desktop, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from real_input import RealInput
    return RealInput(desktop)


def reached(condition):
    assert condition()


def refused():
    from real_input import InputRefused
    return pytest.raises(InputRefused)


@pytest.mark.parametrize('front', [OTHER, None])
def test_a_key_is_pressed_only_while_the_app_is_in_front_but_always_released(desktop, keyboard, front):
    desktop.front = APP
    keyboard.key(0x20)
    keyboard.key(0x28, extended=True)
    desktop.front = front
    with refused():
        keyboard.key(0x48)
    keyboard.key(0x20, up=True)
    assert desktop.sent == [('key', 0x20, 0), ('key', 0x28, 1), ('key', 0x20, 2)]


def test_the_app_comes_to_the_front_by_a_click_on_its_own_title_bar(desktop, keyboard):
    keyboard.bring_to_front(APP, reached)
    assert desktop.front == APP and not desktop.topmost
    assert desktop.sent == [('mouse', 2, (300, 112)), ('mouse', 4, (300, 112))]
    keyboard.bring_to_front(APP, reached)
    assert len(desktop.sent) == 2


@pytest.mark.parametrize('trouble', [
    {'shown_at': {(300, 112): OTHER}}, {'moves': False}, {'pointer_goes_to': (900, 900)}, {'pointer_goes_to': (300, 113)},
    {'pointer_goes_to': (300, 400), 'shown_at': {(300, 112): APP, (300, 400): APP}}, {'moves': False, 'pointer': (300, 112)},
    {'covered_after_move': True}, {'knows_frame': False},
])
def test_nothing_is_clicked_unless_the_pointer_is_on_the_app(desktop, keyboard, trouble):
    vars(desktop).update(trouble)
    with refused():
        keyboard.bring_to_front(APP, reached)
    assert desktop.sent == [] and desktop.front == OTHER and not desktop.topmost


def test_the_pointer_stays_where_it_was_when_the_app_is_covered(desktop, keyboard):
    desktop.shown_at[300, 112] = OTHER
    with refused():
        keyboard.bring_to_front(APP, reached)
    assert desktop.pointer == (900, 900)


def test_refusals_stay_when_python_drops_assertions():
    code = '''
from test_real_input import APP, OTHER, Desktop
from real_input import InputRefused, RealInput
desktop = Desktop()
desktop.shown_at = {(300, 112): OTHER}
for act in (lambda: RealInput(desktop).key(0x20), lambda: RealInput(desktop).bring_to_front(APP, lambda reached: None)):
    try:
        act()
    except InputRefused:
        print('refused')
print(__debug__, desktop.sent)
'''
    environment = {**os.environ, 'PYTHONPATH': os.pathsep.join((str(SCRIPTS), str(Path(__file__).parent)))}
    done = subprocess.run([sys.executable, '-O', '-c', code], env=environment, capture_output=True, text=True, check=True)
    assert done.stdout.split('\n')[:3] == ['refused', 'refused', 'False []']
