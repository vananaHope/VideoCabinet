import ctypes
from ctypes import wintypes
import os

ROOT_WINDOW, LEFT_DOWN, LEFT_UP = 2, 0x2, 0x4
KEY_EXTENDED, KEY_UP = 0x1, 0x2
TOPMOST, NOT_TOPMOST, KEEP_PLACE_AND_FOCUS = -1, -2, 0x13
TITLE_BAR = 200, 12


class InputRefused(RuntimeError):
    pass


def windows_user32():
    user32 = ctypes.WinDLL('user32')
    user32.GetForegroundWindow.restype = user32.WindowFromPoint.restype = user32.GetAncestor.restype = wintypes.HWND
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    return user32


class RealInput:
    def __init__(self, user32):
        self.user32 = user32

    def app_is_in_front(self):
        owner = wintypes.DWORD()
        self.user32.GetWindowThreadProcessId(self.user32.GetForegroundWindow(), ctypes.byref(owner))
        return owner.value == os.getpid()

    def require_window_at(self, handle, point):
        if self.user32.GetAncestor(self.user32.WindowFromPoint(point), ROOT_WINDOW) != handle:
            raise InputRefused('누를 자리에 다른 창이 있어 누르지 않음')

    def click_title_bar(self, handle):
        frame, pointer = wintypes.RECT(), wintypes.POINT()
        if not self.user32.GetWindowRect(handle, ctypes.byref(frame)):
            raise InputRefused('앱 창의 자리를 알 수 없어 누르지 않음')
        target = wintypes.POINT(frame.left + TITLE_BAR[0], frame.top + TITLE_BAR[1])
        self.require_window_at(handle, target)
        moved = self.user32.SetCursorPos(target.x, target.y) and self.user32.GetCursorPos(ctypes.byref(pointer))
        if not moved or (pointer.x, pointer.y) != (target.x, target.y):
            raise InputRefused('포인터가 제목 줄로 가지 않아 누르지 않음')
        self.require_window_at(handle, pointer)
        self.user32.mouse_event(LEFT_DOWN, 0, 0, 0, 0)
        self.user32.mouse_event(LEFT_UP, 0, 0, 0, 0)

    def bring_to_front(self, handle, wait_until):
        if self.user32.GetForegroundWindow() == handle:
            return
        self.user32.SetWindowPos(handle, TOPMOST, 0, 0, 0, 0, KEEP_PLACE_AND_FOCUS)
        try:
            self.click_title_bar(handle)
            wait_until(lambda: self.user32.GetForegroundWindow() == handle)
        finally:
            self.user32.SetWindowPos(handle, NOT_TOPMOST, 0, 0, 0, 0, KEEP_PLACE_AND_FOCUS)

    def key(self, vk, *, up=False, extended=False):
        if not up and not self.app_is_in_front():
            raise InputRefused('다른 앱이 앞에 있어 키를 보내지 않음')
        self.user32.keybd_event(vk, self.user32.MapVirtualKeyW(vk, 0), (KEY_EXTENDED if extended else 0) | (KEY_UP if up else 0), 0)
