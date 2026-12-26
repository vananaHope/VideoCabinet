"""--probe-vulkan 자식 전용. 그래픽 드라이버를 불러오므로 앱 프로세스에서는 호출하지 않는다."""

import ctypes
import sys

_LOADER = "vulkan-1.dll" if sys.platform == "win32" else "libvulkan.so.1"
_MINIMUM_VERSION = 1 << 22 | 2 << 12  # llama.cpp의 Vulkan 빌드는 1.2 이상이 필요하다.
_GPU_TYPES = (1, 2, 3)  # 내장, 외장, 가상 GPU. 0(기타)과 4(CPU 에뮬레이션)는 GPU로 보지 않는다.


class _InstanceCreateInfo(ctypes.Structure):
    _fields_ = [("sType", ctypes.c_int32), ("pNext", ctypes.c_void_p), ("flags", ctypes.c_uint32),
                ("pApplicationInfo", ctypes.c_void_p), ("enabledLayerCount", ctypes.c_uint32),
                ("ppEnabledLayerNames", ctypes.c_void_p), ("enabledExtensionCount", ctypes.c_uint32),
                ("ppEnabledExtensionNames", ctypes.c_void_p)]


class _DeviceProperties(ctypes.Structure):
    # 앞의 다섯 값만 읽는다. 드라이버는 VkPhysicalDeviceProperties 전체(824바이트)를 쓴다.
    _fields_ = [("apiVersion", ctypes.c_uint32), ("driverVersion", ctypes.c_uint32), ("vendorID", ctypes.c_uint32),
                ("deviceID", ctypes.c_uint32), ("deviceType", ctypes.c_uint32), ("rest", ctypes.c_ubyte * 4096)]


def probe_vulkan_device() -> bool:
    try:
        api = ctypes.CDLL(_LOADER)
    except OSError:
        return False  # Vulkan을 지원하는 드라이버가 없다.
    api.vkCreateInstance.argtypes = [ctypes.POINTER(_InstanceCreateInfo), ctypes.c_void_p,
                                     ctypes.POINTER(ctypes.c_void_p)]
    api.vkEnumeratePhysicalDevices.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32),
                                               ctypes.POINTER(ctypes.c_void_p)]
    api.vkGetPhysicalDeviceProperties.argtypes = [ctypes.c_void_p, ctypes.POINTER(_DeviceProperties)]
    api.vkGetPhysicalDeviceProperties.restype = None
    api.vkDestroyInstance.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    api.vkDestroyInstance.restype = None
    instance = ctypes.c_void_p()
    if api.vkCreateInstance(ctypes.byref(_InstanceCreateInfo(sType=1)), None, ctypes.byref(instance)):
        return False
    try:
        count = ctypes.c_uint32()
        if api.vkEnumeratePhysicalDevices(instance, ctypes.byref(count), None) or not count.value:
            return False
        devices = (ctypes.c_void_p * count.value)()
        if api.vkEnumeratePhysicalDevices(instance, ctypes.byref(count), devices):
            return False
        for device in devices[:count.value]:
            properties = _DeviceProperties()
            api.vkGetPhysicalDeviceProperties(device, ctypes.byref(properties))
            if properties.apiVersion >= _MINIMUM_VERSION and properties.deviceType in _GPU_TYPES:
                return True
        return False
    finally:
        api.vkDestroyInstance(instance, None)
