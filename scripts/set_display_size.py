"""러너의 화면을 1920×1080으로 바꾼다(Windows 전용). 기본 1024×768에서는 1100×720 창이 화면을 넘어 첫 클릭부터 빗나간다."""
import ctypes
from ctypes import wintypes


class DEVMODE(ctypes.Structure):
    _fields_ = [('dmDeviceName', wintypes.WCHAR * 32), ('dmSpecVersion', wintypes.WORD),
                ('dmDriverVersion', wintypes.WORD), ('dmSize', wintypes.WORD), ('dmDriverExtra', wintypes.WORD),
                ('dmFields', wintypes.DWORD), ('dmUnion', ctypes.c_byte * 16), ('dmColor', ctypes.c_short),
                ('dmDuplex', ctypes.c_short), ('dmYResolution', ctypes.c_short), ('dmTTOption', ctypes.c_short),
                ('dmCollate', ctypes.c_short), ('dmFormName', wintypes.WCHAR * 32), ('dmLogPixels', wintypes.WORD),
                ('dmBitsPerPel', wintypes.DWORD), ('dmPelsWidth', wintypes.DWORD), ('dmPelsHeight', wintypes.DWORD),
                ('dmRest', wintypes.DWORD * 10)]


mode = DEVMODE(dmSize=ctypes.sizeof(DEVMODE), dmFields=0x180000, dmPelsWidth=1920, dmPelsHeight=1080)
result = ctypes.windll.user32.ChangeDisplaySettingsW(ctypes.byref(mode), 0)
size = [ctypes.windll.user32.GetSystemMetrics(index) for index in (0, 1)]
print(result, size)
assert size == [1920, 1080]
