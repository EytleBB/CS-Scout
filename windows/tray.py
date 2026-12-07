"""Pure Win32 ctypes system tray controller for CS-Scout."""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
import time
from typing import Callable

log = logging.getLogger("cs_scout.tray")

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_USER = 0x0400
WM_TRAYICON = WM_USER + 20
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
LR_DEFAULTSIZE = 0x0040
IDI_APPLICATION = 32512
SM_CXSMICON = 49
SM_CYSMICON = 50

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_LEFTALIGN = 0x0000
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

CMD_OPEN = 1001
CMD_LOGS = 1002
CMD_EXIT = 1003

if sys.platform == "win32":
    from ctypes import wintypes

    LRESULT = ctypes.c_ssize_t
    WPARAM = getattr(wintypes, "WPARAM", ctypes.c_size_t)
    LPARAM = getattr(wintypes, "LPARAM", ctypes.c_ssize_t)
    HCURSOR = getattr(wintypes, "HCURSOR", wintypes.HANDLE)
    HBRUSH = getattr(wintypes, "HBRUSH", wintypes.HANDLE)
    HICON = getattr(wintypes, "HICON", wintypes.HANDLE)
    HINSTANCE = getattr(wintypes, "HINSTANCE", wintypes.HANDLE)
    HMENU = getattr(wintypes, "HMENU", wintypes.HANDLE)
    HWND = getattr(wintypes, "HWND", wintypes.HANDLE)
    UINT = wintypes.UINT
    DWORD = wintypes.DWORD
    LPCWSTR = wintypes.LPCWSTR
    BOOL = wintypes.BOOL

    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, HWND, UINT, WPARAM, LPARAM)

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", UINT),
            ("style", UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", HINSTANCE),
            ("hIcon", HICON),
            ("hCursor", HCURSOR),
            ("hbrBackground", HBRUSH),
            ("lpszMenuName", LPCWSTR),
            ("lpszClassName", LPCWSTR),
            ("hIconSm", HICON),
        ]

    class POINT(ctypes.Structure):
        _fields_ = [
            ("x", wintypes.LONG),
            ("y", wintypes.LONG),
        ]

    class MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", HWND),
            ("message", UINT),
            ("wParam", WPARAM),
            ("lParam", LPARAM),
            ("time", DWORD),
            ("pt", POINT),
            ("lPrivate", DWORD),
        ]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", DWORD),
            ("hWnd", HWND),
            ("uID", UINT),
            ("uFlags", UINT),
            ("uCallbackMessage", UINT),
            ("hIcon", HICON),
            ("szTip", ctypes.c_wchar * 128),
            ("dwState", DWORD),
            ("dwStateMask", DWORD),
            ("szInfo", ctypes.c_wchar * 256),
            ("uVersion", UINT),
            ("szInfoTitle", ctypes.c_wchar * 64),
            ("dwInfoFlags", DWORD),
            ("guidItem", ctypes.c_byte * 16),
            ("hBalloonIcon", HICON),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)

    _kernel32.GetModuleHandleW.argtypes = [LPCWSTR]
    _kernel32.GetModuleHandleW.restype = HINSTANCE

    _user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    _user32.RegisterClassExW.restype = wintypes.ATOM

    _user32.UnregisterClassW.argtypes = [LPCWSTR, HINSTANCE]
    _user32.UnregisterClassW.restype = BOOL

    _user32.CreateWindowExW.argtypes = [
        DWORD,
        LPCWSTR,
        LPCWSTR,
        DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        HWND,
        HMENU,
        HINSTANCE,
        wintypes.LPVOID,
    ]
    _user32.CreateWindowExW.restype = HWND

    _user32.DestroyWindow.argtypes = [HWND]
    _user32.DestroyWindow.restype = BOOL

    _user32.DefWindowProcW.argtypes = [HWND, UINT, WPARAM, LPARAM]
    _user32.DefWindowProcW.restype = LRESULT

    _user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), HWND, UINT, UINT]
    _user32.GetMessageW.restype = BOOL

    _user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
    _user32.TranslateMessage.restype = BOOL

    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
    _user32.DispatchMessageW.restype = LRESULT

    _user32.PostMessageW.argtypes = [HWND, UINT, WPARAM, LPARAM]
    _user32.PostMessageW.restype = BOOL

    _user32.PostQuitMessage.argtypes = [ctypes.c_int]
    _user32.PostQuitMessage.restype = None

    _user32.RegisterWindowMessageW.argtypes = [LPCWSTR]
    _user32.RegisterWindowMessageW.restype = UINT

    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetSystemMetrics.restype = ctypes.c_int

    _user32.LoadImageW.argtypes = [
        HINSTANCE,
        LPCWSTR,
        UINT,
        ctypes.c_int,
        ctypes.c_int,
        UINT,
    ]
    _user32.LoadImageW.restype = HICON

    _user32.LoadIconW.argtypes = [HINSTANCE, ctypes.c_void_p]
    _user32.LoadIconW.restype = HICON

    _user32.DestroyIcon.argtypes = [HICON]
    _user32.DestroyIcon.restype = BOOL

    _user32.CreatePopupMenu.argtypes = []
    _user32.CreatePopupMenu.restype = HMENU

    _user32.AppendMenuW.argtypes = [HMENU, UINT, ctypes.c_size_t, LPCWSTR]
    _user32.AppendMenuW.restype = BOOL

    _user32.SetMenuDefaultItem.argtypes = [HMENU, UINT, UINT]
    _user32.SetMenuDefaultItem.restype = BOOL

    _user32.DestroyMenu.argtypes = [HMENU]
    _user32.DestroyMenu.restype = BOOL

    _user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    _user32.GetCursorPos.restype = BOOL

    _user32.SetForegroundWindow.argtypes = [HWND]
    _user32.SetForegroundWindow.restype = BOOL

    _user32.TrackPopupMenu.argtypes = [
        HMENU,
        UINT,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        HWND,
        ctypes.c_void_p,
    ]
    _user32.TrackPopupMenu.restype = BOOL

    _shell32.Shell_NotifyIconW.argtypes = [DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    _shell32.Shell_NotifyIconW.restype = BOOL


def format_tooltip(version: str) -> str:
    """Return the system tray tooltip text bounded to the Win32 127-char limit."""
    clean = str(version or "").strip() or "0.0.0"
    return f"CS-Scout v{clean}"[:127]


class TrayController:
    """Manage a Win32 system tray icon and popup menu on the main thread."""

    def __init__(
        self,
        *,
        version: str,
        icon_path: str | os.PathLike[str] | None = None,
        on_open: Callable[[], None] | None = None,
        on_open_logs: Callable[[], None] | None = None,
        on_exit: Callable[[], None] | None = None,
    ) -> None:
        self.version = str(version or "").strip() or "0.0.0"
        self.icon_path = os.fspath(icon_path) if icon_path else ""
        self._on_open = on_open
        self._on_open_logs = on_open_logs
        self._on_exit = on_exit

        self._lock = threading.Lock()
        self._hwnd = None
        self._hicon = None
        self._owns_icon = False
        self._nid = None
        self._wndproc = None
        self._class_name = f"CSScoutTrayWindow_{id(self)}"
        self._taskbar_created_msg = 0
        self._stop_requested = False
        self._running = False
        self._last_open_at = 0.0

    def _safe_call(self, callback: Callable[[], None] | None) -> None:
        if callback is None:
            return
        try:
            callback()
        except Exception:
            log.exception("Unhandled exception in tray callback")

    def _trigger_open(self) -> None:
        now = time.monotonic()
        if (now - self._last_open_at) < 0.45:
            return
        self._last_open_at = now
        self._safe_call(self._on_open)

    def _trigger_exit(self) -> None:
        if self._on_exit is not None:
            threading.Thread(
                target=self._safe_call,
                args=(self._on_exit,),
                daemon=True,
            ).start()
        else:
            self.stop()

    def _load_tray_icon(self):
        if self.icon_path and os.path.isfile(self.icon_path):
            cx = _user32.GetSystemMetrics(SM_CXSMICON) or 16
            cy = _user32.GetSystemMetrics(SM_CYSMICON) or 16
            icon = _user32.LoadImageW(
                None,
                self.icon_path,
                IMAGE_ICON,
                cx,
                cy,
                LR_LOADFROMFILE | LR_DEFAULTSIZE,
            )
            if icon:
                self._owns_icon = True
                return icon
        self._owns_icon = False
        return _user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))

    def _add_notify_icon(self, hwnd) -> None:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self._hicon
        nid.szTip = format_tooltip(self.version)
        self._nid = nid
        if not _shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
            log.warning("Shell_NotifyIconW(NIM_ADD) failed (error=%s)", ctypes.get_last_error())

    def _remove_notify_icon(self) -> None:
        if self._nid is not None:
            _shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
            self._nid = None

    def _show_context_menu(self, hwnd) -> None:
        menu = _user32.CreatePopupMenu()
        if not menu:
            return
        try:
            _user32.AppendMenuW(menu, MF_STRING, CMD_OPEN, "打开 CS-Scout")
            _user32.AppendMenuW(menu, MF_STRING, CMD_LOGS, "打开日志目录")
            _user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            _user32.AppendMenuW(menu, MF_STRING, CMD_EXIT, "退出 CS-Scout")
            _user32.SetMenuDefaultItem(menu, CMD_OPEN, 0)

            pt = POINT()
            _user32.GetCursorPos(ctypes.byref(pt))
            _user32.SetForegroundWindow(hwnd)
            cmd = _user32.TrackPopupMenu(
                menu,
                TPM_LEFTALIGN | TPM_RIGHTBUTTON | TPM_NONOTIFY | TPM_RETURNCMD,
                pt.x,
                pt.y,
                0,
                hwnd,
                None,
            )
            _user32.PostMessageW(hwnd, WM_NULL, 0, 0)
            if cmd == CMD_OPEN:
                self._trigger_open()
            elif cmd == CMD_LOGS:
                self._safe_call(self._on_open_logs)
            elif cmd == CMD_EXIT:
                self._trigger_exit()
        finally:
            _user32.DestroyMenu(menu)

    def _handle_window_message(self, hwnd, msg, wparam, lparam) -> int:
        if self._taskbar_created_msg and msg == self._taskbar_created_msg:
            self._add_notify_icon(hwnd)
            return 0

        if msg == WM_TRAYICON:
            event = int(lparam) & 0xFFFF
            if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                self._trigger_open()
            elif event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self._show_context_menu(hwnd)
            return 0

        if msg == WM_COMMAND:
            cmd = int(wparam) & 0xFFFF
            if cmd == CMD_OPEN:
                self._trigger_open()
            elif cmd == CMD_LOGS:
                self._safe_call(self._on_open_logs)
            elif cmd == CMD_EXIT:
                self._trigger_exit()
            return 0

        if msg == WM_CLOSE:
            self._remove_notify_icon()
            _user32.DestroyWindow(hwnd)
            return 0

        if msg == WM_DESTROY:
            self._remove_notify_icon()
            with self._lock:
                self._hwnd = None
            _user32.PostQuitMessage(0)
            return 0

        return int(_user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    def run(self) -> None:
        """Create the hidden message window, show the tray icon, and run the Win32 loop."""
        if sys.platform != "win32":
            raise RuntimeError("TrayController is only supported on Windows.")

        with self._lock:
            if self._stop_requested:
                return
            self._running = True

        hinstance = _kernel32.GetModuleHandleW(None)
        self._taskbar_created_msg = _user32.RegisterWindowMessageW("TaskbarCreated")
        self._wndproc = WNDPROC(self._handle_window_message)

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinstance
        wc.lpszClassName = self._class_name

        atom = _user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            err = ctypes.get_last_error()
            if err != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                raise ctypes.WinError(err)

        hwnd = None
        try:
            self._hicon = self._load_tray_icon()
            hwnd = _user32.CreateWindowExW(
                0,
                self._class_name,
                format_tooltip(self.version),
                0,
                0,
                0,
                0,
                0,
                None,
                None,
                hinstance,
                None,
            )
            if not hwnd:
                raise ctypes.WinError(ctypes.get_last_error())

            with self._lock:
                self._hwnd = hwnd
                stop_now = self._stop_requested

            if stop_now:
                _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            else:
                self._add_notify_icon(hwnd)

            msg = MSG()
            while True:
                ret = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._remove_notify_icon()
            with self._lock:
                self._hwnd = None
                self._running = False
            if self._hicon and self._owns_icon:
                _user32.DestroyIcon(self._hicon)
                self._hicon = None
            _user32.UnregisterClassW(self._class_name, hinstance)

    def stop(self) -> None:
        """Thread-safely request the Win32 message loop to close and exit."""
        with self._lock:
            self._stop_requested = True
            hwnd = self._hwnd
        if sys.platform == "win32" and hwnd:
            _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
