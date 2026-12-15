import logging
import sys
import threading
import time
import traceback

from PyQt6.QtCore import QObject, Qt, pyqtSignal, QTimer
from pynput import keyboard

from sayink.platform import SYNTHETIC_KEY_TAG

log = logging.getLogger("SayInk")

# 短按防误触（毫秒）；计时器必须在 Qt 主线程启动，否则 Windows 上可能永不触发
MIN_HOLD_MS = 180  # 单次转写
MIN_HOLD_CONTINUOUS_MS = 300  # 持续转写：误触代价更高，门槛更长
# 松开早于该时长视为输入法/系统误触（如 Ctrl+Space 切换输入法），不提示用户
MIN_SHORT_TAP_MS = 50

KEY_MAP = {
    "alt": keyboard.Key.alt_l,
    "alt_l": keyboard.Key.alt_l,
    "alt_r": keyboard.Key.alt_r,
    "ctrl": keyboard.Key.ctrl_l,
    "ctrl_l": keyboard.Key.ctrl_l,
    "ctrl_r": keyboard.Key.ctrl_r,
    "shift": keyboard.Key.shift_l,
    "shift_l": keyboard.Key.shift_l,
    "shift_r": keyboard.Key.shift_r,
    "space": keyboard.Key.space,
    "tab": keyboard.Key.tab,
    "enter": keyboard.Key.enter,
    "esc": keyboard.Key.esc,
    "win": keyboard.Key.cmd,
    "cmd": keyboard.Key.cmd,
}
# The settings capture box offers function keys; a name parse_hotkey does not know
# would silently drop the main key and leave a modifier-only hotkey behind.
KEY_MAP.update(
    {f"f{n}": getattr(keyboard.Key, f"f{n}") for n in range(1, 25) if hasattr(keyboard.Key, f"f{n}")}
)

_ASCII_OEM_VK_FALLBACK = {
    "`": 0xC0,
    "-": 0xBD,
    "=": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    "\\": 0xDC,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
}
_HOLD_WATCH_POLL_MS = 100
_HEALTH_CHECK_INTERVAL_MS = 5000
_SLEEP_WAKE_GAP_S = 20.0
_WM_POWERBROADCAST = 0x0218
_WM_WTSSESSION_CHANGE = 0x02B1
_WTS_SESSION_LOCK = 0x7
_WTS_SESSION_UNLOCK = 0x8
_NOTIFY_FOR_THIS_SESSION = 0
_PBT_RESUME_EVENTS = frozenset({0x0006, 0x0007, 0x0012})  # CRITICAL, SUSPEND, AUTOMATIC
_CONTINUOUS_TOGGLE_DEBOUNCE_S = 0.35


_WM_KEYDOWN = 0x0100
_WM_KEYUP = 0x0101
_WM_SYSKEYDOWN = 0x0104
_WM_SYSKEYUP = 0x0105
_LLKHF_INJECTED = 0x10
_KEYEVENTF_KEYUP = 0x0002
# Unassigned VK used by AutoHotkey as a "menu mask": an event between Alt/Win
# down and up stops Windows from opening the menu bar / Start on release.
_VK_MENU_MASK = 0xE8

# Async-state VKs that satisfy each canonical modifier of a hotkey.
_MODIFIER_VKS = {
    keyboard.Key.alt_l: (0x12,),
    keyboard.Key.alt_r: (0xA5,),
    keyboard.Key.ctrl_l: (0x11,),
    keyboard.Key.ctrl_r: (0xA3,),
    keyboard.Key.shift_l: (0x10,),
    keyboard.Key.shift_r: (0xA1,),
    keyboard.Key.cmd: (0x5B, 0x5C),
}
_MASKED_MODIFIERS = (keyboard.Key.alt_l, keyboard.Key.alt_r, keyboard.Key.cmd)
_ALL_MODIFIER_VKS = frozenset(vk for vks in _MODIFIER_VKS.values() for vk in vks)
# Hardware typematic repeat intervals are <= 0.5 s after <= 1.0 s delay. Any gap
# beyond this without modifiers held means WM_KEYUP was lost (e.g. Win+L / UAC).
_SUPPRESSED_REPEAT_MAX_GAP_S = 1.2


def _main_key_vk(key) -> int | None:
    if isinstance(key, keyboard.Key):
        return getattr(key.value, "vk", None)
    vk = getattr(key, "vk", None)
    if vk:
        return int(vk)
    char = getattr(key, "char", None)
    if not char:
        return None
    ch = char[0]
    if "a" <= ch <= "z" or "A" <= ch <= "Z":
        return ord(ch.upper())
    if "0" <= ch <= "9":
        return ord(ch)
    if sys.platform != "win32":
        return _ASCII_OEM_VK_FALLBACK.get(ch)
    try:
        import ctypes

        user32 = _win32_kbd_user32(ctypes)
        scan = user32.VkKeyScanW(ch)
        if scan != -1:
            return scan & 0xFF
    except Exception:
        pass
    return _ASCII_OEM_VK_FALLBACK.get(ch)


_configured_kbd_user32 = None


def _win32_kbd_user32(ctypes_mod):
    """Return a Win32 user32 binding with explicit 64-bit keyboard prototypes."""
    global _configured_kbd_user32
    from ctypes import wintypes

    current = getattr(getattr(ctypes_mod, "windll", None), "user32", None)
    if (
        sys.platform == "win32"
        and hasattr(ctypes_mod, "WinDLL")
        and isinstance(current, ctypes_mod.WinDLL)
    ):
        if _configured_kbd_user32 is None:
            dll = ctypes_mod.WinDLL("user32", use_last_error=True)
            dll.VkKeyScanW.argtypes = [ctypes_mod.c_wchar]
            dll.VkKeyScanW.restype = ctypes_mod.c_short
            dll.GetAsyncKeyState.argtypes = [ctypes_mod.c_int]
            dll.GetAsyncKeyState.restype = wintypes.SHORT
            dll.keybd_event.argtypes = [
                wintypes.BYTE,
                wintypes.BYTE,
                wintypes.DWORD,
                ctypes_mod.c_size_t,
            ]
            dll.keybd_event.restype = None
            _configured_kbd_user32 = dll
        return _configured_kbd_user32
    if current is not None:
        for name, args, res in (
            ("VkKeyScanW", [ctypes_mod.c_wchar], ctypes_mod.c_short),
            ("GetAsyncKeyState", [ctypes_mod.c_int], wintypes.SHORT),
            (
                "keybd_event",
                [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes_mod.c_size_t],
                None,
            ),
        ):
            fn = getattr(current, name, None)
            if fn is not None and hasattr(fn, "argtypes"):
                fn.argtypes = args
                fn.restype = res
    return current


def parse_hotkey(hotkey_str: str) -> set:
    """Parse a hotkey string like 'alt+space' into a set of pynput keys.

    Modifiers map to a single canonical key (left variant); _normalize_key
    maps left/right to the same key so either physical key satisfies the combo.
    """
    keys = set()
    for part in hotkey_str.lower().split("+"):
        part = part.strip()
        if part == "ctrl":
            keys.add(KEY_MAP["ctrl_l"])
        elif part == "alt":
            keys.add(KEY_MAP["alt_l"])
        elif part == "shift":
            keys.add(KEY_MAP["shift_l"])
        elif part in KEY_MAP:
            keys.add(KEY_MAP[part])
        elif len(part) == 1:
            try:
                keys.add(keyboard.KeyCode.from_char(part))
            except Exception:
                pass
    return keys


class HotKeyManager(QObject):
    recording_start = pyqtSignal()
    recording_stop = pyqtSignal()
    recording_cancel = pyqtSignal()
    continuous_listen_start = pyqtSignal()
    continuous_listen_stop = pyqtSignal()
    paste_last_triggered = pyqtSignal()
    rewrite_start = pyqtSignal()
    rewrite_stop = pyqtSignal()
    rewrite_cancel = pyqtSignal()
    esc_pressed = pyqtSignal()
    esc_cancel_requested = pyqtSignal()
    hotkey_tap_too_short = pyqtSignal()
    listener_status = pyqtSignal(bool, str)
    session_lock_changed = pyqtSignal(bool)
    # 从 pynput 线程投递到 Qt 主线程，再启动 QTimer
    _arm_hold_on_main = pyqtSignal()
    # 将钩子线程日志异步投递到主线程，避免 RotatingFileHandler 同步磁盘 I/O 触发 LowLevelHooksTimeout
    _hook_log = pyqtSignal(int, str)

    def __init__(
        self,
        hotkey_str: str = "alt+x",
        parent=None,
        *,
        paste_last_hotkey: str = "",
        rewrite_hotkey: str = "",
    ):
        super().__init__(parent)
        self._hotkey_keys = parse_hotkey(hotkey_str)
        self._hotkey_str = hotkey_str
        self._paste_last_str = paste_last_hotkey or ""
        self._paste_last_keys = parse_hotkey(self._paste_last_str)
        self._rewrite_str = rewrite_hotkey or ""
        self._rewrite_keys = parse_hotkey(self._rewrite_str)
        self._pressed_keys = set()
        self._is_recording = False
        self._recording_kind = "dictate"
        self._continuous_trigger_mode = False
        self._continuous_listening_active = False
        self._continuous_awaiting_start_keyup = False
        self._awaiting_post_stop_keyup = False
        self._continuous_toggle_ready_at = 0.0
        self._cancellable_processing = False
        self._paused = False
        self._stopped = False
        self._listener = None
        self._verify_async_state: bool | None = None
        self._lock = threading.Lock()
        self._hold_timer = QTimer(self)
        self._hold_timer.setSingleShot(True)
        self._hold_timer.timeout.connect(self._on_hold_timeout)
        self._hold_watch_timer = QTimer(self)
        self._hold_watch_timer.setInterval(_HOLD_WATCH_POLL_MS)
        self._hold_watch_timer.timeout.connect(self._poll_recording_keys_held)
        self._health_timer = QTimer(self)
        self._health_timer.setInterval(_HEALTH_CHECK_INTERVAL_MS)
        self._health_timer.timeout.connect(self._on_health_tick)
        self._last_health_wall = time.time()
        self._last_health_mono = time.monotonic()
        self._power_resume_pending = False
        self._power_filter = None
        self._session_hwnds: set[int] = set()
        self._hook_error_count = 0
        self._last_hook_error = ""
        self._hook_rebuild_count = 0
        self._last_rebuild_cause = ""
        self._last_hook_log_mono = 0.0
        self._hold_pending = False
        self._hold_kind = "dictate"
        self._hold_activated = False
        self._hold_started_at = 0.0
        self._suppressed_vks: set[int] = set()
        self._suppressed_vk_at: dict[int, float] = {}
        self._suppressed_vk_async_visible: set[int] = set()
        self._main_keys_by_vk: dict[int, object] = {}
        self._combos_by_vk: dict[int, list[tuple[object, tuple]]] = {}
        self._hotkey_modifiers: tuple = ()
        self._rebuild_suppress_plan()
        self._arm_hold_on_main.connect(self._start_hold_timer_on_main_thread)
        self._hook_log.connect(self._emit_hook_log, Qt.ConnectionType.QueuedConnection)
        self.destroyed.connect(self._stop_listener_quietly)

    @staticmethod
    def _emit_hook_log(level: int, message: str) -> None:
        log.log(level, "%s", message)

    def _defer_hook_log(self, level: int, message: str, *args) -> None:
        if not log.isEnabledFor(level):
            return
        formatted = message % args if args else message
        self._hook_log.emit(level, formatted)

    def _record_hook_error(self, context: str, exc: BaseException, *, log_debug: bool = True) -> None:
        """Record hook/filter exceptions without throwing across low-level OS callbacks."""
        summary = f"{context}: {type(exc).__name__}: {exc}".strip()
        self._hook_error_count = int(getattr(self, "_hook_error_count", 0)) + 1
        self._last_hook_error = summary[:300]
        if not log_debug:
            return
        now = time.monotonic()
        if now - float(getattr(self, "_last_hook_log_mono", 0.0)) >= 30.0:
            self._last_hook_log_mono = now
            self._defer_hook_log(
                logging.DEBUG,
                "快捷键钩子可恢复异常 (#%d) %s",
                self._hook_error_count,
                self._last_hook_error,
            )

    def diagnostics_snapshot(self) -> dict[str, object]:
        """Thread-safe health and error counter snapshot for diagnostics export."""
        listener = getattr(self, "_listener", None)
        alive_fn = getattr(listener, "is_alive", None) if listener is not None else None
        return {
            "listener_alive": bool(callable(alive_fn) and alive_fn()),
            "stopped": bool(getattr(self, "_stopped", False)),
            "hook_error_count": int(getattr(self, "_hook_error_count", 0)),
            "last_hook_error": str(getattr(self, "_last_hook_error", "") or ""),
            "hook_rebuild_count": int(getattr(self, "_hook_rebuild_count", 0)),
            "last_rebuild_cause": str(getattr(self, "_last_rebuild_cause", "") or ""),
        }

    def _rebuild_suppress_plan(self) -> None:
        """Caller holds ``self._lock`` or is still in __init__."""
        modifiers = tuple(k for k in self._hotkey_keys if k in _MODIFIER_VKS)
        mains: dict[int, object] = {}
        combos_by_vk: dict[int, list[tuple[object, tuple]]] = {}
        for combo_keys in (self._hotkey_keys, self._rewrite_keys, self._paste_last_keys):
            if not combo_keys:
                continue
            c_mods = tuple(k for k in combo_keys if k in _MODIFIER_VKS)
            for key in combo_keys:
                if key in _MODIFIER_VKS:
                    continue
                vk = _main_key_vk(key)
                if vk:
                    mains.setdefault(vk, key)
                    combos_by_vk.setdefault(vk, []).append((key, c_mods))
        self._hotkey_modifiers = modifiers
        self._main_keys_by_vk = mains
        self._combos_by_vk = combos_by_vk
        self._suppressed_vks = set()
        self._suppressed_vk_at = {}
        self._suppressed_vk_async_visible = set()

    @staticmethod
    def _async_key_down(vk: int) -> bool:
        import ctypes

        return bool(_win32_kbd_user32(ctypes).GetAsyncKeyState(vk) & 0x8000)

    def _modifiers_held(self, modifiers: tuple) -> bool:
        return all(
            any(self._async_key_down(vk) for vk in _MODIFIER_VKS[mod])
            for mod in modifiers
        )

    def _should_reconcile_async_state(self) -> bool:
        if self._verify_async_state is not None:
            return bool(self._verify_async_state)
        return (
            sys.platform == "win32"
            and isinstance(self._listener, keyboard.Listener)
            and getattr(self._listener, "ident", None) is not None
        )

    def _prune_stale_modifiers_locked(self) -> None:
        """Remove modifiers whose WM_KEYUP was lost across Win+L / UAC."""
        for key in list(self._pressed_keys):
            if key in _MODIFIER_VKS and not self._modifiers_held((key,)):
                self._pressed_keys.discard(key)

    def _prune_stale_pressed_keys_locked(self, *, incoming_key=None) -> None:
        """Reconcile tracked pressed keys against OS async key state."""
        for key in list(self._pressed_keys):
            if key == incoming_key:
                continue
            if key in _MODIFIER_VKS:
                if not self._modifiers_held((key,)):
                    self._pressed_keys.discard(key)
                continue
            vk = _main_key_vk(key)
            if vk and vk not in self._suppressed_vks and not self._async_key_down(vk):
                self._pressed_keys.discard(key)

    @staticmethod
    def _send_menu_mask() -> None:
        import ctypes

        user32 = _win32_kbd_user32(ctypes)
        user32.keybd_event(_VK_MENU_MASK, 0, 0, SYNTHETIC_KEY_TAG)
        user32.keybd_event(_VK_MENU_MASK, 0, 0x0002, SYNTHETIC_KEY_TAG)

    @staticmethod
    def _tap_is_typing(modifiers: tuple) -> bool:
        """Shift+letter tapped briefly is the user typing a capital letter.

        Alt / Win / Ctrl combos are commands, not text: a bare Alt+Z tap types
        nothing (and replaying Alt would pop the menu bar), so those keep the
        「按住时间过短」 hint instead.
        """
        return bool(modifiers) and all(
            mod in (keyboard.Key.shift_l, keyboard.Key.shift_r) for mod in modifiers
        )

    def _taps_type_text(self) -> bool:
        """True when the Win32 filter replays short taps of this hotkey as typing.

        Then no part of the combo should raise the 「录音过短」 hint, whichever
        key the user lets go of first.
        """
        return bool(self._main_keys_by_vk) and self._tap_is_typing(self._hotkey_modifiers)

    def _replay_swallowed_tap(self, vk: int) -> None:
        """Type the key a too-short tap swallowed.

        With a Shift+letter hotkey such as Shift+X the filter has to eat X
        while Shift is held or a recording would type XXXX into the focused
        app, but then a
        normal capital X typed by the user would vanish too. When the hold
        never reached the threshold, re-send the keystroke as an injected
        event (which the filter lets through).
        """
        try:
            # Shift normally is still physically down when the letter goes up;
            # if the user already let go, hold it for the replay so the case
            # matches what they typed.
            shift_vk = _MODIFIER_VKS[keyboard.Key.shift_l][0]
            press_shift = not self._async_key_down(shift_vk)
            if press_shift:
                self._keybd_event(shift_vk, 0)
            self._keybd_event(vk, 0)
            self._keybd_event(vk, _KEYEVENTF_KEYUP)
            if press_shift:
                self._keybd_event(shift_vk, _KEYEVENTF_KEYUP)
        except Exception as exc:
            self._record_hook_error("replay_swallowed_tap", exc, log_debug=False)
            self._defer_hook_log(
                logging.ERROR,
                "补发被吞掉的按键失败\n%s",
                traceback.format_exc(),
            )

    @staticmethod
    def _keybd_event(vk: int, flags: int) -> None:
        import ctypes

        _win32_kbd_user32(ctypes).keybd_event(vk, 0, flags, SYNTHETIC_KEY_TAG)

    def _win32_event_filter(self, msg, data):
        """Keep the hotkey's main key (and its auto-repeat) out of the focused app.

        Suppressing an event also skips pynput's own on_press/on_release, so
        this path feeds the hotkey state machine directly.
        """
        try:
            if data.dwExtraInfo == SYNTHETIC_KEY_TAG:
                # Paste lifts and re-presses the held Alt; seen as the user's
                # keys, that would cancel the hold the user is making.
                return False
            if data.flags & _LLKHF_INJECTED:
                return True
            vk = int(data.vkCode)
            with self._lock:
                if self._paused:
                    return True
                candidates = list(self._combos_by_vk.get(vk, ()))
                already = vk in self._suppressed_vks
                has_suppressed = bool(self._suppressed_vks)
            if not candidates:
                if (
                    has_suppressed
                    and msg in (_WM_KEYDOWN, _WM_SYSKEYDOWN)
                    and vk not in _ALL_MODIFIER_VKS
                    and not self._modifiers_held(self._hotkey_modifiers)
                ):
                    with self._lock:
                        self._suppressed_vks.clear()
                        self._suppressed_vk_at.clear()
                        self._prune_stale_modifiers_locked()
                return True
            matched = next(
                ((mk, mods) for mk, mods in candidates if self._modifiers_held(mods)),
                candidates[0],
            )
            main_key, modifiers = matched
            held = self._modifiers_held(modifiers)
            if msg in (_WM_KEYDOWN, _WM_SYSKEYDOWN):
                now = time.monotonic()
                if not held:
                    with self._lock:
                        for mod in modifiers:
                            self._pressed_keys.discard(mod)
                        self._prune_stale_modifiers_locked()
                        if (
                            already
                            and now - self._suppressed_vk_at.get(vk, 0.0)
                            > _SUPPRESSED_REPEAT_MAX_GAP_S
                        ):
                            self._suppressed_vks.discard(vk)
                            self._suppressed_vk_at.pop(vk, None)
                            already = False
                if not already and not held:
                    return True
                with self._lock:
                    self._suppressed_vks.add(vk)
                    self._suppressed_vk_at[vk] = now
                    if self._async_key_down(vk):
                        self._suppressed_vk_async_visible.add(vk)
                # Auto-repeat of the main key keeps arriving after the user
                # let go of the modifier; feeding the modifier then would
                # re-arm a hold the user is not making.
                if held:
                    for mod in modifiers:
                        self._on_press(mod)
                self._on_press(main_key)
                if not already and any(m in _MASKED_MODIFIERS for m in modifiers):
                    self._send_menu_mask()
            elif msg in (_WM_KEYUP, _WM_SYSKEYUP):
                if not already:
                    return True
                with self._lock:
                    self._suppressed_vks.discard(vk)
                    self._suppressed_vk_at.pop(vk, None)
                    self._suppressed_vk_async_visible.discard(vk)
                # A tap that gets typed into the app is plain typing, not a
                # failed hold: no 「录音过短」 hint for it.
                replayable = self._tap_is_typing(modifiers)
                self._on_release(main_key, quiet=replayable)
                # The hold may already have been cut short by letting go of
                # Shift first; the swallowed letter still has to be typed.
                if replayable and not self._hold_activated:
                    self._replay_swallowed_tap(vk)
            else:
                return True
        except Exception as exc:
            self._record_hook_error("win32_event_filter", exc, log_debug=False)
            self._defer_hook_log(
                logging.ERROR,
                "快捷键过滤失败，按键照常传给前台应用\n%s",
                traceback.format_exc(),
            )
            return True
        listener = self._listener
        if listener is not None:
            listener.suppress_event()
        return True

    def _install_power_filter(self, app) -> None:
        if sys.platform != "win32" or self._power_filter is not None or app is None:
            return
        try:
            import ctypes.wintypes as wt
            from PyQt6.QtCore import QAbstractNativeEventFilter

            mgr_ref = self

            class _PowerResumeFilter(QAbstractNativeEventFilter):
                def nativeEventFilter(self, event_type, message):
                    try:
                        if bytes(event_type) == b"windows_generic_MSG" and message is not None:
                            msg = wt.MSG.from_address(int(message))
                            if msg.message == _WM_POWERBROADCAST and int(msg.wParam) in _PBT_RESUME_EVENTS:
                                mgr_ref.notify_power_resume()
                            elif msg.message == _WM_WTSSESSION_CHANGE:
                                event = int(msg.wParam)
                                if event == _WTS_SESSION_LOCK:
                                    mgr_ref.session_lock_changed.emit(True)
                                elif event == _WTS_SESSION_UNLOCK:
                                    mgr_ref.session_lock_changed.emit(False)
                    except Exception as exc:
                        mgr_ref._record_hook_error("power_resume_filter", exc)
                    return False, 0

            filt = _PowerResumeFilter()
            app.installNativeEventFilter(filt)
            self._power_filter = filt
            self.register_session_notifications()
        except Exception as exc:
            self._record_hook_error("install_power_filter", exc)
            self._power_filter = None

    def register_session_notifications(self) -> None:
        """Ask Windows to deliver lock and unlock events to current Qt windows."""
        if sys.platform != "win32":
            return
        try:
            import ctypes
            from PyQt6.QtWidgets import QApplication

            app = QApplication.instance()
            if app is None:
                return
            wts = ctypes.windll.wtsapi32
            hwnds = getattr(self, "_session_hwnds", None)
            if hwnds is None:
                self._session_hwnds = set()
                hwnds = self._session_hwnds
            for widget in app.topLevelWidgets():
                try:
                    hwnd = int(widget.winId())
                except Exception:
                    continue
                if not hwnd or hwnd in hwnds:
                    continue
                if wts.WTSRegisterSessionNotification(hwnd, _NOTIFY_FOR_THIS_SESSION):
                    hwnds.add(hwnd)
        except Exception:
            log.debug("注册锁屏通知失败", exc_info=True)

    def _unregister_session_notifications(self) -> None:
        hwnds = list(getattr(self, "_session_hwnds", ()) or ())
        self._session_hwnds = set()
        if sys.platform != "win32" or not hwnds:
            return
        try:
            import ctypes

            wts = ctypes.windll.wtsapi32
            for hwnd in hwnds:
                try:
                    wts.WTSUnRegisterSessionNotification(hwnd)
                except Exception:
                    pass
        except Exception:
            pass

    def _remove_power_filter(self) -> None:
        filt = getattr(self, "_power_filter", None)
        if filt is None:
            return
        self._power_filter = None
        try:
            from PyQt6.QtCore import QCoreApplication

            app = QCoreApplication.instance()
            if app is not None:
                app.removeNativeEventFilter(filt)
        except Exception:
            pass
        self._unregister_session_notifications()

    def notify_power_resume(self) -> None:
        """Mark a confirmed OS suspend/resume notification for hotkey recovery."""
        self._power_resume_pending = True
        if not self._stopped:
            try:
                QTimer.singleShot(0, self._on_health_tick)
            except Exception:
                pass

    def _stop_listener_quietly(self, *_args) -> None:
        self._remove_power_filter()
        listener = getattr(self, "_listener", None)
        if listener is not None and isinstance(listener, keyboard.Listener):
            try:
                listener.stop()
            except Exception:
                pass
            self._listener = None

    def __del__(self):
        try:
            self._stop_listener_quietly()
        except Exception:
            pass

    def _start_health_timer_if_possible(self) -> None:
        from PyQt6.QtCore import QCoreApplication, QThread

        app = QCoreApplication.instance()
        if app is not None and QThread.currentThread() is self._health_timer.thread():
            self._last_health_wall = time.time()
            self._last_health_mono = time.monotonic()
            self._install_power_filter(app)
            if not self._health_timer.isActive():
                self._health_timer.start(_HEALTH_CHECK_INTERVAL_MS)

    def _stop_timers_if_possible(self) -> None:
        from PyQt6.QtCore import QCoreApplication, QThread

        app = QCoreApplication.instance()
        if app is None or QThread.currentThread() is self._hold_watch_timer.thread():
            self._hold_watch_timer.stop()
            self._health_timer.stop()
            self._remove_power_filter()

    def _restart_listener(self) -> None:
        old = self._listener
        self._listener = None
        if old is not None:
            try:
                old.stop()
                old.join(timeout=1.0)
            except Exception as exc:
                self._record_hook_error("restart_listener_join", exc)
        with self._lock:
            self._pressed_keys.clear()
            self._suppressed_vks.clear()
            self._suppressed_vk_at.clear()
            self._suppressed_vk_async_visible.clear()
        self.start()

    def _on_health_tick(self) -> None:
        if self._stopped:
            self._health_timer.stop()
            return
        now_wall = time.time()
        now_mono = time.monotonic()
        wall_delta = now_wall - self._last_health_wall
        mono_delta = now_mono - self._last_health_mono
        self._last_health_wall = now_wall
        self._last_health_mono = now_mono

        power_resumed = self._power_resume_pending
        self._power_resume_pending = False
        listener = self._listener
        is_alive_fn = getattr(listener, "is_alive", None) if listener is not None else None
        listener_dead = listener is None or (callable(is_alive_fn) and not is_alive_fn())

        if power_resumed:
            cause = "power_resume"
        elif mono_delta >= _SLEEP_WAKE_GAP_S:
            cause = "timer_delay"
        elif wall_delta >= _SLEEP_WAKE_GAP_S:
            cause = "wall_clock_jump"
        elif listener_dead:
            cause = "listener_dead"
        else:
            return

        started = time.monotonic()
        if cause != "listener_dead":
            self._poll_recording_keys_held()
        self._hook_rebuild_count = int(getattr(self, "_hook_rebuild_count", 0)) + 1
        self._last_rebuild_cause = cause
        self._restart_listener()
        elapsed_ms = (time.monotonic() - started) * 1000.0
        if cause == "listener_dead":
            log.warning("检测到全局热键监听线程已停止 cause=%s elapsed_ms=%.1f，已自动恢复", cause, elapsed_ms)
        else:
            log.info(
                "全局热键监听已重建 cause=%s wall_delta=%.1fs mono_delta=%.1fs elapsed_ms=%.1f",
                cause, wall_delta, mono_delta, elapsed_ms,
            )

    def _poll_recording_keys_held(self) -> None:
        """100ms GetAsyncKeyState fallback while recording in hold-to-talk mode.

        Ensures releasing the hotkey inside an elevated Administrator window
        (where Windows UIPI drops WM_KEYUP to our low-level hook) stops recording
        immediately instead of latching the microphone open.
        """
        if not self._should_reconcile_async_state():
            self._hold_watch_timer.stop()
            return
        held_ms = None
        stop_kind = "dictate"
        now = time.monotonic()
        with self._lock:
            is_cont_dictate = self._continuous_trigger_mode and self._recording_kind != "rewrite"
            if not self._is_recording or is_cont_dictate or self._paused:
                self._hold_watch_timer.stop()
                return
            active_keys = self._active_hold_keys_locked(self._recording_kind)
            active_mods = tuple(k for k in active_keys if k in _MODIFIER_VKS)
            released = False
            if active_mods and not self._modifiers_held(active_mods):
                released = True
            if not released:
                for key in active_keys:
                    if key in _MODIFIER_VKS:
                        continue
                    vk = _main_key_vk(key)
                    if not vk:
                        continue
                    if vk not in self._suppressed_vks or vk in self._suppressed_vk_async_visible:
                        if not self._async_key_down(vk):
                            released = True
                            break
                    elif not active_mods:
                        last_at = self._suppressed_vk_at.get(vk, now)
                        if (now - last_at) > _SUPPRESSED_REPEAT_MAX_GAP_S:
                            released = True
                            break
            if released:
                stop_kind = self._recording_kind
                self._is_recording = False
                self._hold_pending = False
                self._pressed_keys.clear()
                self._suppressed_vks.clear()
                self._suppressed_vk_at.clear()
                self._suppressed_vk_async_visible.clear()
                held_ms = (now - self._hold_started_at) * 1000
        if held_ms is not None:
            self._hold_watch_timer.stop()
            log.info("快捷键按住 %.0f ms，轮询检测到松开", held_ms)
            if stop_kind == "rewrite":
                self.rewrite_stop.emit()
            else:
                self.recording_stop.emit()

    def start(self):
        self._stopped = False
        if self._listener is not None:
            is_alive_fn = getattr(self._listener, "is_alive", None)
            if not callable(is_alive_fn) or is_alive_fn():
                return
            self._stop_listener_quietly()
        kwargs = {}
        if sys.platform == "win32":
            kwargs["win32_event_filter"] = self._win32_event_filter
        # pynput 1.8 counts keyword-only parameters when deciding whether to
        # pass ``injected``, and stops the listener when a callback returns
        # False; ``_on_release`` has both, so pynput only sees these wrappers.
        def on_press(key):
            self._on_press(key)

        def on_release(key):
            self._on_release(key)

        self._listener = keyboard.Listener(
            on_press=on_press,
            on_release=on_release,
            **kwargs,
        )
        self._listener.daemon = True
        try:
            self._listener.start()
        except Exception as e:
            self._record_hook_error("listener_start", e, log_debug=False)
            log.error("全局快捷键监听启动失败: %s", e)
            self._listener = None
            self.listener_status.emit(False, f"快捷键监听启动失败: {e}")
            return
        if self._listener.is_alive():
            log.info("全局快捷键监听已启动: %s", self._hotkey_str)
            self._start_health_timer_if_possible()
            self.listener_status.emit(True, "")
        else:
            log.error("全局快捷键监听未运行: %s", self._hotkey_str)
            self._listener = None
            self.listener_status.emit(
                False,
                "快捷键监听未能启动，请在设置中更换快捷键后重试",
            )

    def stop(self):
        self._stopped = True
        self._cancel_hold_pending()
        self._stop_timers_if_possible()
        if self._listener:
            self._listener.stop()
            try:
                self._listener.join(timeout=2.0)
            except Exception:
                pass
            self._listener = None
        with self._lock:
            self._is_recording = False
            self._cancellable_processing = False
            self._continuous_listening_active = False
            self._continuous_awaiting_start_keyup = False
            self._awaiting_post_stop_keyup = False
            self._pressed_keys.clear()
            self._suppressed_vks.clear()
            self._suppressed_vk_at.clear()
            self._suppressed_vk_async_visible.clear()

    def pause(self):
        self._cancel_hold_pending()
        if self._hold_watch_timer.isActive():
            self._hold_watch_timer.stop()
        was_recording = False
        stop_kind = "dictate"
        with self._lock:
            self._paused = True
            if self._is_recording:
                was_recording = True
                stop_kind = self._recording_kind
                self._is_recording = False
            self._pressed_keys.clear()
            self._suppressed_vks.clear()
            self._suppressed_vk_at.clear()
            self._suppressed_vk_async_visible.clear()
        if was_recording:
            log.info("快捷键监听暂停时正在录音，自动结束本次录音以防麦克风常驻")
            if stop_kind == "rewrite":
                self.rewrite_stop.emit()
            else:
                self.recording_stop.emit()

    def resume(self):
        self._cancel_hold_pending()
        with self._lock:
            self._paused = False
            self._pressed_keys.clear()
            self._suppressed_vks.clear()
            self._suppressed_vk_at.clear()
            self._suppressed_vk_async_visible.clear()

    def update_hotkey(self, hotkey_str: str):
        self._cancel_hold_pending()
        with self._lock:
            self._hotkey_str = hotkey_str
            self._hotkey_keys = parse_hotkey(hotkey_str)
            self._rebuild_suppress_plan()
            self._pressed_keys.clear()
        log.info("快捷键已更新: %s", hotkey_str)
        self._ensure_listener_alive()

    def update_paste_last_hotkey(self, hotkey_str: str) -> None:
        with self._lock:
            self._paste_last_str = hotkey_str or ""
            self._paste_last_keys = parse_hotkey(self._paste_last_str)
            self._rebuild_suppress_plan()
            self._pressed_keys.clear()
        log.info("重贴上一句快捷键已更新: %s", self._paste_last_str or "(未启用)")
        self._ensure_listener_alive()

    def update_rewrite_hotkey(self, hotkey_str: str) -> None:
        self._cancel_hold_pending()
        with self._lock:
            self._rewrite_str = hotkey_str or ""
            self._rewrite_keys = parse_hotkey(self._rewrite_str)
            self._rebuild_suppress_plan()
            self._pressed_keys.clear()
        log.info("选中改写快捷键已更新: %s", self._rewrite_str or "(未启用)")
        self._ensure_listener_alive()

    def _ensure_listener_alive(self) -> None:
        listener = self._listener
        is_alive_fn = getattr(listener, "is_alive", None) if listener is not None else None
        if listener is None and not self._stopped:
            self.start()
        elif listener is not None and callable(is_alive_fn) and not is_alive_fn() and not self._stopped:
            self._restart_listener()

    def set_continuous_trigger_mode(self, enabled: bool) -> None:
        """When True, hold hotkey starts continuous listening (release does not stop)."""
        self._cancel_hold_pending()
        with self._lock:
            self._continuous_trigger_mode = enabled
            if not enabled:
                self._continuous_listening_active = False
                self._continuous_awaiting_start_keyup = False
                self._awaiting_post_stop_keyup = False
            self._pressed_keys.clear()
            self._is_recording = False

    def set_continuous_listening_active(self, active: bool) -> None:
        """Track active continuous dictation so a fresh >=300ms hold toggle-stops."""
        active_flag = bool(active)
        with self._lock:
            if active_flag:
                keys_down = self._hotkey_still_held_locked("dictate") or bool(self._suppressed_vks)
                if keys_down:
                    self._continuous_awaiting_start_keyup = True
            else:
                self._continuous_awaiting_start_keyup = False
                if self._hotkey_still_held_locked("dictate") or bool(self._suppressed_vks):
                    self._awaiting_post_stop_keyup = True
            self._continuous_listening_active = active_flag

    @property
    def continuous_listening_active(self) -> bool:
        return self._continuous_listening_active

    def set_cancellable_processing(self, active: bool) -> None:
        """Enable/disable Esc cancellation during post-release single-shot recognition."""
        with self._lock:
            self._cancellable_processing = bool(active)

    @property
    def cancellable_processing(self) -> bool:
        return self._cancellable_processing

    @property
    def hold_threshold_ms(self) -> int:
        if self._hold_kind == "rewrite":
            return MIN_HOLD_MS
        if self._continuous_trigger_mode or self._continuous_listening_active:
            return MIN_HOLD_CONTINUOUS_MS
        return MIN_HOLD_MS

    def _cancel_hold_pending(self):
        self._hold_timer.stop()
        self._hold_pending = False

    def _active_hold_keys_locked(self, kind: str | None = None) -> set:
        target = kind or (self._recording_kind if self._is_recording else self._hold_kind)
        return self._rewrite_keys if target == "rewrite" else self._hotkey_keys

    def _hotkey_still_held_locked(self, kind: str | None = None) -> bool:
        """Caller must hold ``self._lock``."""
        keys = self._active_hold_keys_locked(kind)
        return bool(keys and keys.issubset(self._pressed_keys))

    def _on_hold_timeout(self):
        start_continuous = stop_continuous = start_recording = start_rewrite = False
        reconcile = self._should_reconcile_async_state()
        with self._lock:
            if reconcile:
                self._prune_stale_pressed_keys_locked()
            kind = self._hold_kind
            if not self._hold_pending or self._paused or not self._hotkey_still_held_locked(kind):
                self._hold_pending = False
                return
            self._hold_pending = False
            self._hold_activated = True
            if kind == "rewrite":
                if not self._is_recording:
                    self._is_recording = True
                    self._recording_kind = "rewrite"
                    start_rewrite = True
            elif self._continuous_listening_active:
                now = time.monotonic()
                if not self._continuous_awaiting_start_keyup and now >= self._continuous_toggle_ready_at:
                    self._continuous_listening_active = False
                    self._awaiting_post_stop_keyup = True
                    stop_continuous = True
            elif self._continuous_trigger_mode:
                now = time.monotonic()
                self._continuous_awaiting_start_keyup = True
                self._continuous_toggle_ready_at = now + _CONTINUOUS_TOGGLE_DEBOUNCE_S
                start_continuous = True
            elif not self._is_recording:
                self._is_recording = True
                self._recording_kind = "dictate"
                start_recording = True
        if start_rewrite:
            log.debug("选中改写快捷键按住达标，开始指令录音")
            if reconcile:
                self._hold_watch_timer.start(_HOLD_WATCH_POLL_MS)
            self.rewrite_start.emit()
        elif stop_continuous:
            log.debug("持续监听中再次按住快捷键达标，请求结束持续监听")
            self.continuous_listen_stop.emit()
        elif start_continuous:
            log.debug("快捷键按住达标，请求开启持续监听")
            self.continuous_listen_start.emit()
        elif start_recording:
            log.debug("快捷键按住达标，开始录音")
            if reconcile:
                self._hold_watch_timer.start(_HOLD_WATCH_POLL_MS)
            self.recording_start.emit()

    def _all_configured_keys(self) -> set:
        return self._hotkey_keys | self._rewrite_keys | self._paste_last_keys

    def _normalize_key(self, key):
        all_keys = self._all_configured_keys()
        if key in (keyboard.Key.alt_l, keyboard.Key.alt_r, keyboard.Key.alt_gr):
            if keyboard.Key.alt_r in all_keys:
                return key
            return keyboard.Key.alt_l
        if key in (keyboard.Key.ctrl_l, keyboard.Key.ctrl_r):
            if keyboard.Key.ctrl_r in all_keys:
                return key
            return keyboard.Key.ctrl_l
        if key in (keyboard.Key.shift_l, keyboard.Key.shift_r):
            if keyboard.Key.shift_r in all_keys:
                return key
            return keyboard.Key.shift_l
        if isinstance(key, keyboard.KeyCode) and key not in all_keys:
            vk = getattr(key, "vk", None)
            if vk is not None:
                mapped = self._main_keys_by_vk.get(int(vk))
                if mapped is not None:
                    return mapped
            char = getattr(key, "char", None)
            if char and len(char) == 1:
                lower_kc = keyboard.KeyCode.from_char(char.lower())
                if lower_kc in all_keys:
                    return lower_kc
        return key

    @staticmethod
    def _is_menu_mask(key) -> bool:
        return getattr(key, "vk", None) == _VK_MENU_MASK

    def _on_press(self, key):
        if self._is_menu_mask(key):
            return
        normalized = self._normalize_key(key)
        newly_armed = False
        stale_held_ms = None
        stale_kind = "dictate"
        sync_hold_timer = False
        fire_paste_last = False
        cancel_kind: str | None = None
        emit_esc_cancel = False
        reconcile = self._should_reconcile_async_state()

        with self._lock:
            if self._paused:
                return
            if reconcile:
                self._prune_stale_pressed_keys_locked(incoming_key=normalized)
                if self._hold_pending and not self._hotkey_still_held_locked(self._hold_kind):
                    self._hold_pending = False
                    sync_hold_timer = True
                if self._is_recording and not self._hotkey_still_held_locked(self._recording_kind):
                    self._is_recording = False
                    stale_kind = self._recording_kind
                    stale_held_ms = (time.monotonic() - self._hold_started_at) * 1000
            was_dictate = self._hotkey_still_held_locked("dictate")
            was_rewrite = self._hotkey_still_held_locked("rewrite")
            was_paste_last = bool(
                self._paste_last_keys and self._paste_last_keys.issubset(self._pressed_keys)
            )
            self._pressed_keys.add(normalized)

            if key == keyboard.Key.esc:
                self.esc_pressed.emit()
                if self._hold_pending:
                    self._hold_pending = False
                    sync_hold_timer = True
                if self._is_recording:
                    self._is_recording = False
                    cancel_kind = self._recording_kind
                elif self._cancellable_processing:
                    self._cancellable_processing = False
                    emit_esc_cancel = True
                break_esc = True
            else:
                break_esc = False

            if not break_esc and not self._is_recording and not self._hold_pending:
                if (
                    not was_paste_last
                    and self._paste_last_keys
                    and self._paste_last_keys.issubset(self._pressed_keys)
                ):
                    fire_paste_last = True
                elif not was_rewrite and self._hotkey_still_held_locked("rewrite"):
                    self._hold_pending = True
                    self._hold_kind = "rewrite"
                    self._hold_activated = False
                    self._hold_started_at = time.monotonic()
                    newly_armed = True
                elif not was_dictate and self._hotkey_still_held_locked("dictate"):
                    self._hold_activated = False
                    now_mono = time.monotonic()
                    debounced_toggle = self._continuous_listening_active and (
                        self._continuous_awaiting_start_keyup
                        or now_mono < self._continuous_toggle_ready_at
                    )
                    if not self._awaiting_post_stop_keyup and not debounced_toggle:
                        self._hold_pending = True
                        self._hold_kind = "dictate"
                        self._hold_started_at = now_mono
                        newly_armed = True
        if cancel_kind == "rewrite":
            self.rewrite_cancel.emit()
        elif cancel_kind == "dictate":
            self.recording_cancel.emit()
        elif emit_esc_cancel:
            self.esc_cancel_requested.emit()
        if stale_held_ms is not None:
            self._defer_hook_log(logging.INFO, "快捷键按住 %.0f ms，检测到修饰键已释放", stale_held_ms)
            if stale_kind == "rewrite":
                self.rewrite_stop.emit()
            else:
                self.recording_stop.emit()
        if fire_paste_last:
            self.paste_last_triggered.emit()
        if newly_armed or sync_hold_timer:
            self._arm_hold_on_main.emit()

    def _on_release(self, key, *, quiet: bool = False) -> bool:
        if self._is_menu_mask(key):
            return False
        normalized = self._normalize_key(key)
        recording_held_ms = None
        stop_kind = "dictate"
        sync_hold_timer = False
        emit_short_tap = False
        short_tap_held_ms: float | None = None
        tapped = False

        with self._lock:
            if self._paused:
                return False
            self._pressed_keys.discard(normalized)
            self._pressed_keys.discard(key)
            active_pending_keys = self._active_hold_keys_locked(self._hold_kind)
            releases_hotkey = normalized in active_pending_keys or key in active_pending_keys

            if not self._hotkey_still_held_locked("dictate"):
                if self._continuous_awaiting_start_keyup:
                    self._continuous_awaiting_start_keyup = False
                    self._continuous_toggle_ready_at = time.monotonic() + _CONTINUOUS_TOGGLE_DEBOUNCE_S
                if self._awaiting_post_stop_keyup:
                    self._awaiting_post_stop_keyup = False

            if self._hold_pending and releases_hotkey:
                pending_kind = self._hold_kind
                self._hold_pending = False
                sync_hold_timer = True
                if not self._hold_activated:
                    tapped = True
                    held_ms = (time.monotonic() - self._hold_started_at) * 1000
                    quiet = (
                        quiet
                        or self._continuous_listening_active
                        or (pending_kind == "dictate" and self._taps_type_text())
                    )
                    if held_ms >= MIN_SHORT_TAP_MS and not quiet and pending_kind == "dictate":
                        emit_short_tap = True
                    else:
                        short_tap_held_ms = held_ms

            if self._is_recording and not self._hotkey_still_held_locked(self._recording_kind):
                self._is_recording = False
                stop_kind = self._recording_kind
                recording_held_ms = (time.monotonic() - self._hold_started_at) * 1000

        if short_tap_held_ms is not None:
            self._defer_hook_log(
                logging.DEBUG,
                "忽略极短快捷键组合 (%.0f ms)，可能为输入法占用",
                short_tap_held_ms,
            )
        if emit_short_tap:
            self.hotkey_tap_too_short.emit()
        if sync_hold_timer:
            self._arm_hold_on_main.emit()
        if recording_held_ms is not None:
            if self._hold_watch_timer.isActive():
                self._stop_timers_if_possible()
                self._start_health_timer_if_possible()
            self._defer_hook_log(logging.INFO, "快捷键按住 %.0f ms 后松开", recording_held_ms)
            if stop_kind == "rewrite":
                self.rewrite_stop.emit()
            else:
                self.recording_stop.emit()
        return tapped

    def _start_hold_timer_on_main_thread(self):
        """QTimer 只能在 Qt 主线程 start/stop。"""
        if self._hold_pending:
            self._hold_timer.start(self.hold_threshold_ms)
        else:
            self._hold_timer.stop()

    @property
    def hotkey_str(self) -> str:
        return self._hotkey_str

    @property
    def paste_last_hotkey_str(self) -> str:
        return self._paste_last_str

    @property
    def rewrite_hotkey_str(self) -> str:
        return self._rewrite_str
