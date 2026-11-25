import asyncio
import ctypes
from ctypes import wintypes
from threading import Event, Thread

import win32gui

from desktop_monitor.client.preprocess import Input

USER = ctypes.WinDLL("user32", use_last_error=True)
KERNEL = ctypes.WinDLL("kernel32", use_last_error=True)
KERNEL.GetTickCount64.restype = ctypes.c_ulonglong
KERNEL.GetCurrentThreadId.restype = wintypes.DWORD
KERNEL.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
KERNEL.GetModuleHandleW.restype = wintypes.HMODULE
USER.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
USER.GetAsyncKeyState.argtypes = [ctypes.c_int]
USER.GetAsyncKeyState.restype = ctypes.c_short
CALLBACK = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
USER.SetWindowsHookExW.argtypes = [ctypes.c_int, CALLBACK, wintypes.HMODULE, wintypes.DWORD]
USER.SetWindowsHookExW.restype = wintypes.HHOOK
USER.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
USER.CallNextHookEx.restype = ctypes.c_ssize_t
USER.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
USER.GetMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
]
USER.PeekMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
    wintypes.UINT,
]
USER.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]


class Mouse(ctypes.Structure):
    _fields_ = [
        ("point", wintypes.POINT),
        ("data", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("extra", ctypes.c_size_t),
    ]


class Key(ctypes.Structure):
    _fields_ = [
        ("vk", wintypes.DWORD),
        ("scan", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("extra", ctypes.c_size_t),
    ]


_BUTTONS = {
    0x201: ("down", "left"),
    0x202: ("up", "left"),
    0x204: ("down", "right"),
    0x205: ("up", "right"),
}
_KEYS = {
    0x0D: "Enter",
    0x09: "Tab",
    0x1B: "Escape",
    0x08: "Backspace",
    0x2E: "Delete",
    0x25: "Left",
    0x26: "Up",
    0x27: "Right",
    0x28: "Down",
}
_SAFE_CONTROLS = {
    "button",
    "edit",
    "listbox",
    "combobox",
    "scrollbar",
    "richedit20w",
    "richedit50w",
}


def physical_coordinates():
    USER.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))


def ticks():
    return KERNEL.GetTickCount64()


def event_tick(value):
    current = ticks()
    return current - ((current - value) & 0xFFFFFFFF)


def windows():
    result = []

    def named(handle, _):
        if win32gui.IsWindowVisible(handle) and (title := win32gui.GetWindowText(handle)):
            result.append((handle, title))

    win32gui.EnumWindows(named, None)
    return result


def scope(handle):
    if win32gui.GetForegroundWindow() != handle or win32gui.IsIconic(handle):
        return None
    return win32gui.GetWindowRect(handle)


class EventSource:
    def __init__(self, window, loop):
        self.window = window
        self.loop = loop
        self.queue = asyncio.Queue(maxsize=2048)
        self.dropped = 0
        self.ready = Event()
        self.thread_id = None
        self.error = None
        self.enabled = True
        self.thread = Thread(target=self._listen, daemon=True)

    async def __aenter__(self):
        self.thread.start()
        if not await asyncio.to_thread(self.ready.wait, 3) or self.error:
            await self.__aexit__()
            raise RuntimeError("Could not install Windows input hooks.")
        return self

    async def __aexit__(self, *_):
        self.enabled = False
        if self.thread_id:
            USER.PostThreadMessageW(self.thread_id, 0x12, 0, 0)
        await asyncio.to_thread(self.thread.join, 2)

    def _enqueue(self, raw):
        if self.enabled:
            try:
                self.queue.put_nowait(raw)
            except asyncio.QueueFull:
                self.dropped += 1

    def _mouse(self, msg, address):
        event = ctypes.cast(address, ctypes.POINTER(Mouse)).contents
        point = event.point.x, event.point.y
        hit = win32gui.WindowFromPoint(point)
        if not hit or win32gui.GetAncestor(hit, 2) != self.window:
            return None
        name = win32gui.GetClassName(hit).lower()
        target = hit if hit != self.window and name in _SAFE_CONTROLS else None
        tick = event_tick(event.time)
        if msg in _BUTTONS:
            kind, button = _BUTTONS[msg]
            return Input(tick, kind, button, target, point)
        if msg == 0x20A:
            delta = ctypes.c_short(event.data >> 16).value
            if delta:
                return Input(
                    tick,
                    "scroll",
                    "向上滚动" if delta > 0 else "向下滚动",
                    target,
                    point,
                    max(1, abs(delta) // 120),
                )
        return None

    @staticmethod
    def _keyboard(msg, address):
        if msg not in (0x100, 0x104):
            return None
        event = ctypes.cast(address, ctypes.POINTER(Key)).contents
        vk = event.vk
        tick = event_tick(event.time)
        control = USER.GetAsyncKeyState(0x11) < 0
        alt = USER.GetAsyncKeyState(0x12) < 0
        if control and not alt and vk in map(ord, "ACFSVXYZ"):
            return Input(tick, "shortcut", "Ctrl+" + chr(vk))
        if vk in _KEYS:
            return Input(tick, "shortcut", _KEYS[vk])
        if not (control or alt) and (
            0x30 <= vk <= 0x5A or 0x60 <= vk <= 0x69 or 0xBA <= vk <= 0xE2 or vk in (0x20, 0xE5)
        ):
            return Input(tick, "text_input")
        return None

    def _listen(self):
        @CALLBACK
        def mouse(code, message, address):
            return route(self._mouse, code, message, address)

        @CALLBACK
        def keyboard(code, message, address):
            return route(self._keyboard, code, message, address)

        def route(convert, code, message, address):
            if code >= 0 and self.enabled and win32gui.GetForegroundWindow() == self.window:
                try:
                    raw = convert(message, address)
                    if raw is not None:
                        self.loop.call_soon_threadsafe(self._enqueue, raw)
                except (OSError, RuntimeError, win32gui.error):
                    pass
            return USER.CallNextHookEx(None, code, message, address)

        msg = wintypes.MSG()
        USER.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self.thread_id = KERNEL.GetCurrentThreadId()
        module = KERNEL.GetModuleHandleW(None)
        hooks = [
            USER.SetWindowsHookExW(14, mouse, module, 0),
            USER.SetWindowsHookExW(13, keyboard, module, 0),
        ]
        try:
            self.error = not all(hooks)
            self.ready.set()
            if not self.error:
                while USER.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    pass
        finally:
            for hook in hooks:
                if hook:
                    USER.UnhookWindowsHookEx(hook)
