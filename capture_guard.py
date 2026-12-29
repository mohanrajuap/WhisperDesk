"""Windows screen-share capture exclusion helpers (WDA_EXCLUDEFROMCAPTURE).

Hides the PC window and any dropdown popups from DXGI Desktop Duplication
capture (Teams, Zoom, Google Meet screen sharing) while remaining visible to
the user locally.
"""

import ctypes
import logging
from ctypes import wintypes

log = logging.getLogger("voice_answer")

WDA_EXCLUDEFROMCAPTURE = 0x00000011
GA_ROOT = 2
_GW_CHILD = 5
_GW_HWNDNEXT = 2
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_APPWINDOW = 0x00040000
_SWP_FRAME_FLAGS = 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020  # NOSIZE|NOMOVE|NOZORDER|NOACTIVATE|FRAMECHANGED

try:
    ctypes.windll.user32.SetWindowDisplayAffinity.argtypes = (
        wintypes.HWND,
        wintypes.DWORD,
    )
    ctypes.windll.user32.SetWindowDisplayAffinity.restype = ctypes.c_bool
    ctypes.windll.user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    ctypes.windll.user32.IsWindowVisible.restype = wintypes.BOOL
    ctypes.windll.user32.GetWindowThreadProcessId.argtypes = (
        wintypes.HWND,
        wintypes.LPDWORD,
    )
    ctypes.windll.user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    DXVA_AVAILABLE = True
    MY_PID = ctypes.windll.kernel32.GetCurrentProcessId()
except (AttributeError, OSError):
    DXVA_AVAILABLE = False
    MY_PID = 0

_POPUP_CLASSES = (
    "#32768",
    "SysShadow",
    "MenuWindowClass",
    "EmbeddedMenuWindowClass",
)
_EVENT_OBJECT_CREATE = 0x8000
_EVENT_OBJECT_SHOW = 0x8002
_WINEVENT_OUTOFCONTEXT = 0
_win_event_hook = None
_win_event_callback = None
_enum_results = []


def apply_affinity_to_hwnd(hwnd):
    """Apply WDA_EXCLUDEFROMCAPTURE to a single HWND. Returns True on success."""
    if not DXVA_AVAILABLE or not hwnd:
        return False
    try:
        return bool(
            ctypes.windll.user32.SetWindowDisplayAffinity(
                wintypes.HWND(int(hwnd)), WDA_EXCLUDEFROMCAPTURE
            )
        )
    except Exception:
        return False


def apply_affinity_to_tree(parent_hwnd):
    """Recursively apply WDA_EXCLUDEFROMCAPTURE to a window and its children."""
    if not DXVA_AVAILABLE or not parent_hwnd:
        return
    apply_affinity_to_hwnd(parent_hwnd)
    try:
        child = ctypes.windll.user32.GetWindow(
            wintypes.HWND(int(parent_hwnd)), _GW_CHILD
        )
        while child:
            apply_affinity_to_tree(child)
            child = ctypes.windll.user32.GetWindow(child, _GW_HWNDNEXT)
    except Exception:
        pass


def get_root_hwnd(tk_widget):
    """Return the real top-level OS HWND for a Tk widget."""
    try:
        hwnd = int(tk_widget.winfo_id())
        if not hwnd:
            return 0
        root_hwnd = ctypes.windll.user32.GetAncestor(
            wintypes.HWND(hwnd), GA_ROOT
        )
        return int(root_hwnd) if root_hwnd else hwnd
    except Exception:
        return 0


def hide_from_taskbar(tk_widget):
    """Force WS_EX_TOOLWINDOW and clear WS_EX_APPWINDOW so Windows never
    creates a taskbar button for the window or any dropdown popup."""
    if not DXVA_AVAILABLE:
        return False
    root_hwnd = get_root_hwnd(tk_widget)
    if not root_hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        ex = user32.GetWindowLongW(wintypes.HWND(root_hwnd), _GWL_EXSTYLE)
        new_ex = (ex | _WS_EX_TOOLWINDOW) & ~_WS_EX_APPWINDOW
        if new_ex != ex:
            user32.SetWindowLongW(wintypes.HWND(root_hwnd), _GWL_EXSTYLE, new_ex)
            user32.SetWindowPos(
                wintypes.HWND(root_hwnd), None, 0, 0, 0, 0, _SWP_FRAME_FLAGS
            )
        return True
    except Exception:
        return False


def exclude_widget_from_capture(tk_widget, recursive=True):
    """Apply WDA_EXCLUDEFROMCAPTURE to the top-level window owning `tk_widget`."""
    if not DXVA_AVAILABLE:
        return False
    root_hwnd = get_root_hwnd(tk_widget)
    if not root_hwnd:
        return False
    ok = apply_affinity_to_hwnd(root_hwnd)
    if recursive:
        apply_affinity_to_tree(root_hwnd)
    return ok


def _enum_windows_callback(hwnd, _lparam):
    try:
        pid = wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == MY_PID:
            _enum_results.append(hwnd)
    except Exception:
        pass
    return True


_ENUM_PROC = None
if DXVA_AVAILABLE:
    _ENUM_PROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
    )(_enum_windows_callback)


def get_all_process_windows():
    """Return all top-level HWNDs (visible or not) belonging to this process."""
    if not DXVA_AVAILABLE or _ENUM_PROC is None:
        return []
    _enum_results.clear()
    try:
        ctypes.windll.user32.EnumWindows(_ENUM_PROC, wintypes.LPARAM(0))
    except Exception:
        pass
    return list(_enum_results)


def _on_popup_window_event(_hook, event, hwnd, id_object, _id_child,
                           _id_thread, _dwms):
    if not hwnd or id_object != 0:
        return
    if event not in (_EVENT_OBJECT_CREATE, _EVENT_OBJECT_SHOW):
        return
    try:
        buf = ctypes.create_unicode_buffer(64)
        ctypes.windll.user32.GetClassNameW(
            wintypes.HWND(hwnd), buf, len(buf)
        )
        if buf.value in _POPUP_CLASSES:
            ctypes.windll.user32.SetWindowDisplayAffinity(
                wintypes.HWND(hwnd), WDA_EXCLUDEFROMCAPTURE
            )
    except Exception:  # noqa: BLE001
        pass


def install_win_event_affinity_hook():
    """Install a process-wide WinEvent hook hiding native popup menus instantly."""
    global _win_event_hook, _win_event_callback
    if _win_event_hook or not DXVA_AVAILABLE:
        return bool(_win_event_hook)
    try:
        _win_event_callback = ctypes.WINFUNCTYPE(
            None,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.HWND,
            wintypes.LONG,
            wintypes.LONG,
            wintypes.DWORD,
            wintypes.DWORD,
        )(_on_popup_window_event)
        _win_event_hook = ctypes.windll.user32.SetWinEventHook(
            _EVENT_OBJECT_CREATE,
            _EVENT_OBJECT_SHOW,
            None,
            _win_event_callback,
            MY_PID,
            0,
            _WINEVENT_OUTOFCONTEXT,
        )
        if _win_event_hook:
            log.info("WinEvent popup-affinity hook installed")
            return True
        _win_event_callback = None
    except Exception as exc:  # noqa: BLE001
        log.warning("WinEvent affinity hook failed: %s", exc)
    return False
