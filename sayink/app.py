import logging
import os
import re
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Callable, ClassVar
from uuid import uuid4

import numpy as np
import pyperclip
from PyQt6.QtCore import QEvent, QObject, Qt, QThread, QTimer, pyqtSignal

# Tests replace ``QTimer.singleShot`` to run or swallow delayed work. The
# child-timer path below must keep honoring that replacement.
_QT_SINGLE_SHOT = QTimer.singleShot
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon, QMessageBox

from sayink.ui.prompts import confirm, retire_modal_dialog

from sayink.config import (
    Config,
    # Tests replace ``Config`` with a mock constructor. Destination rules stay
    # on the real class, which only reads ``get`` / ``set``.
    Config as _ConfigRules,
    DEFAULT_HOTKEY,
    format_hotkey,
    TRIGGER_MODE_CONTINUOUS,
    TRIGGER_MODE_HOTKEY,
    TRIGGER_MODE_MEETING,
)
from sayink.hotkey_manager import (
    HotKeyManager,
    MIN_HOLD_MS,
    MIN_HOLD_CONTINUOUS_MS,
)
from sayink.audio_devices import (
    INPUT_SOURCE_MICROPHONE,
    INPUT_SOURCE_SYSTEM,
    INPUT_SOURCE_MIXED,
    input_source_label,
    sanitize_system_device_index,
)
from sayink.audio_recorder import AudioRecorder, AudioRecorder as _RealAudioRecorder, HoldCaptureStats
from sayink.audio_utils import TARGET_SAMPLE_RATE
from sayink.speaker_embedding import SpeakerEmbedder, make_embedder
from sayink.speaker_clustering import bounded_final_assignments
from sayink.speaker_session import SpeakerSession, recluster, voice_embedding
from sayink.meeting_speakers import MeetingSpeakerSession, voice_sample_is_clear
from sayink.speaker_turns import SpeakerTurnDetector
from sayink.speech_recognizer import (
    AUX_MODEL_SILERO_VAD,
    AUX_MODEL_SPEAKER,
    AUX_MODEL_SPEAKER_ACTIVITY,
    DEFAULT_MODEL_ID,
    SpeechRecognizer,
    has_ram_for_warm_swap,
    set_models_dir,
    normalize_asr_output,
    join_segment_texts,
    restore_glossary_case,
)

_ORIG_HAS_RAM_FOR_WARM_SWAP = has_ram_for_warm_swap
from sayink.recognition_settings import RecognitionSettings, aux_model_path
import sayink.vad_segmenter as _vad_mod
from sayink.vad_segmenter import SILENCE_HOLD_SEC, VAD_SILERO
from sayink.history_store import HistoryStore, HistoryStore as _RealHistoryStore, SegmentRecord
from sayink.meeting_session import (
    MeetingController,
    MeetingOptions,
    MeetingState,
    resolve_capabilities,
)
from sayink.text_polisher import (
    TextPolisher,
    canonical_remote_origin,
    polish_settings_complete,
    resolve_app_style_rule,
    validate_rewrite_output,
)
from sayink.platform.window_input import (
    HeadlessWindowInputBackend,
    Win32WindowInputBackend,
    is_terminal_process,
)
from sayink.asr_correction import apply_glossary_variants
from sayink.text_paster import PasteResult, TextPaster, capture_paste_target_snapshot
from sayink.sound_manager import SoundManager
if TYPE_CHECKING:
    from sayink.ui.floating_window import FloatingWindow
    from sayink.ui.main_window import MainWindow
    from sayink.ui.tray_icon import TrayIcon


_LAZY_UI_IMPORTS: dict[str, tuple[str, str]] = {
    "FloatingWindow": ("sayink.ui.floating_window", "FloatingWindow"),
    "TrayIcon": ("sayink.ui.tray_icon", "TrayIcon"),
    "MainWindow": ("sayink.ui.main_window", "MainWindow"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_UI_IMPORTS.get(name)
    if target is not None:
        import importlib

        mod = importlib.import_module(target[0])
        cls = getattr(mod, target[1])
        globals()[name] = cls
        return cls
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _ui_class(name: str) -> Any:
    return getattr(sys.modules[__name__], name)
from sayink.runtime_status import (
    ModelLoadPhase,
    OutputStage,
    RuntimeStatus,
    RuntimeState,
    SegmentationStatus,
)
from sayink.update_controller import UpdateController
from sayink.onboarding import OnboardingController
from sayink.output_pipeline import (
    CAPTURE_LOST_NOTICE,
    OUTPUT_WATCHDOG_MS,
    RECENT_OUTPUT_CONTEXT_S,
    RESULT_TOAST_MS,
    RESULT_TOAST_WITH_HINT_MS,
    SEGMENT_PUMP_DELAY_MS,
    OutputPipeline,
    UtteranceContext,
    _PendingHistoryRecord,
    _QueuedSegment,
    _SegmentContext,
)
from sayink.reload_coordinator import DEFERRED_APPLY_NOTICE, ReloadCoordinator

log = logging.getLogger("SayInk")

MIN_AUDIO_SAMPLES = 1600  # 0.1s at 16kHz — ignore recordings shorter than this
# A hold at least this long that produced no audio was heard, not tapped: the
# speech gate never opened, so the hint is "no speech", not "too short".
HOLD_NO_SPEECH_SEC = 1.0
SHORT_TAP_TRAY_COOLDOWN_S = 300  # 托盘「按过短」提示最少间隔，避免输入法反复弹窗
# Queued speech beyond this pauses continuous listening (≈11 MB of float32);
# captured audio is never dropped, only further capture stops.
MAX_BACKLOG_AUDIO_SECONDS = 180

HISTORY_DISABLED_MEETING_REFUSAL = "历史数据库不可用，会议文字稿无法保存；请重启应用或在 设置 → 通用 更换历史位置后再开始会议"

BAR_REFRESH_AFTER_STOP_MS = 1200
MEETING_BAR_REFRESH_MS = 1500
MEETING_IDLE_REMINDER_SEC = 15 * 60
# Rolling character cap for floating-bar subtitles during long continuous
# dictation or meetings (the 480 px bar displays only the trailing ~25 chars).
STREAM_BAR_MAX_CHARS = 400
# One event-loop turn after the bar painted 「录音中」 before opening the device.
CONTINUOUS_START_DELAY_MS = 50
QUIT_POLL_MS = 80
QUIT_NATIVE_DRAIN_TIMEOUT_S = 8.0
UPDATE_CHECK_STARTUP_DELAY_MS = 5000
# A hold that never sees key-up (RDP/KVM drop, stuck GetAsyncKeyState) ends here.
MAX_SINGLE_HOLD_MS = 300_000
# Continuous empty-ASR hint only for sustained, clearly voiced audio (not coughs/keys).
UNRECOGNIZED_SPEECH_MIN_SEC = 1.2


def _force_process_exit(code: int = 0) -> None:
    """Bypass interpreter teardown when a native C++ worker thread is wedged."""
    for handler in logging.getLogger().handlers:
        try:
            handler.flush()
        except Exception:
            pass
    os._exit(code)


from sayink.polish_fidelity import polish_rejection_reason


def auto_start_command() -> str:
    """Command line for the Run registry key.

    A frozen build is its own executable; ``sys.executable`` is absolute there
    (``sys.argv[0]`` may be relative to wherever the shortcut started us). From
    a source checkout the interpreter alone would just open Python, so pass
    ``run.py`` as well. Append ``--autostart`` so Windows login starts silently
    in the system tray while manual shortcut launches open the main window.
    """
    exe = os.path.abspath(sys.executable)
    if getattr(sys, "frozen", False) or hasattr(sys, "_MEIPASS"):
        return f'"{exe}" --autostart'
    run_py = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "run.py")
    return f'"{exe}" "{run_py}" --autostart'


def _activity_state(embedder, requested: bool) -> str:
    """Multi-speaker detection as it actually runs this session, for the log."""
    if getattr(embedder, "activity_guard", None) is not None:
        return "已加载"
    if getattr(embedder, "activity_guard_error", ""):
        return "加载失败"
    return "未加载" if requested else "关"


def meeting_overlap_analyzer(detector, guard):
    """Apply the file-import overlap check to one captured utterance."""
    from sayink.speaker_turns import review_turns_for_overlap

    if guard is None:
        return detector

    def reviewed(clip, cancelled=None):
        return review_turns_for_overlap(detector, guard, clip, cancelled=cancelled)

    return reviewed


def should_apply_overlap_review(trigger_mode: str) -> bool:
    """Meeting and continuous captures share the import overlap check."""
    return trigger_mode in (TRIGGER_MODE_MEETING, TRIGGER_MODE_CONTINUOUS)


def speaker_review_for_segment(prior: str, *, learnable: bool) -> str:
    """Keep an overlap mark even when the speaker number is still unknown."""
    tokens: list[str] = []
    for part in str(prior or "").split(","):
        cleaned = part.strip()
        if cleaned and cleaned not in tokens:
            tokens.append(cleaned)
    if not learnable and "overlap" not in tokens and "unlearnable" not in tokens:
        tokens.append("unlearnable")
    return ",".join(tokens)


@dataclass(frozen=True)
class _RewriteContext:
    target_hwnd: int
    target_app: str
    selected_text: str
    api_url: str
    api_key: str
    model_name: str


def _collaborator_attr_spec(cls: Any, *extra: str) -> list[str]:
    """Attribute allowlist for ``MagicMock(spec=...)`` without spoofing ``isinstance(..., cls)``."""
    names: set[str] = {name for name in dir(cls) if not name.startswith("__")}
    mro = getattr(cls, "__mro__", None)
    if isinstance(mro, tuple):
        for base in mro:
            init = getattr(base, "__dict__", {}).get("__init__")
            code = getattr(init, "__code__", None)
            if code is not None:
                names.update(n for n in code.co_names if not n.startswith("__"))
    names.update(extra)
    return sorted(names)


_HEADLESS_FLOATING_SPEC: tuple[str, ...] = (
    "call_when_painted",
    "cancel_requested",
    "clear_live_transcript",
    "clear_model_loading_lock",
    "clear_unsaved_history_error",
    "close",
    "continuous_stop_requested",
    "copy_unsaved_requested",
    "deleteLater",
    "dismiss_if_idle",
    "end_capture",
    "end_meeting_state",
    "end_requested",
    "excerpt_text",
    "hide",
    "hide_passive_overlay",
    "history_requested",
    "isVisible",
    "meeting_active",
    "meeting_mark_requested",
    "meeting_open_requested",
    "placement_reset",
    "position_committed",
    "reapply_theme",
    "refresh_continuous_ui",
    "reposition_for_preference",
    "reset_to_default_position",
    "retry_save_requested",
    "set_autohide",
    "set_autohide_idle_ms",
    "set_esc_stops_continuous",
    "set_input_source",
    "set_meeting_source",
    "set_placement_preference",
    "set_saved_positions",
    "set_speech_capturing",
    "settings_requested",
    "show",
    "show_busy_transcribing",
    "show_cancelled",
    "show_continuous_idle",
    "show_continuous_stopped",
    "show_error",
    "show_info",
    "show_listening",
    "show_live_transcript",
    "show_meeting",
    "show_meeting_paused",
    "show_model_loading",
    "show_polishing",
    "show_recognizing",
    "show_recording",
    "show_success",
    "show_unsaved_history_error",
    "show_warning",
    "status_text",
    "update_meeting_clock",
    "update_partial_text",
    "update_volume",
)

_HEADLESS_TRAY_SPEC: tuple[str, ...] = (
    "activated",
    "auto_start_toggled",
    "check_update_requested",
    "contextMenu",
    "deleteLater",
    "end_meeting_requested",
    "flash_attention",
    "hide",
    "history_requested",
    "isVisible",
    "meeting_end_requested",
    "meeting_start_requested",
    "meetings_requested",
    "menu_about_to_show",
    "menu_closed",
    "messageClicked",
    "model_switched",
    "notice_kind",
    "open_settings",
    "quit_app",
    "reapply_theme",
    "set_activity_tooltip",
    "set_auto_start",
    "set_continuous_listening",
    "set_meeting_in_progress",
    "set_recording",
    "set_status_summary",
    "show",
    "showMessage",
    "show_update_notice",
    "stop_continuous_requested",
    "toolTip",
    "update_models",
    "wake_island",
)


@dataclass(frozen=True)
class AppModules:
    """Optional pre-built collaborators for DI and headless testing without global patches."""

    hotkey_mgr: HotKeyManager | None = None
    recorder: AudioRecorder | None = None
    recognizer: SpeechRecognizer | None = None
    polisher: TextPolisher | None = None
    paster: TextPaster | None = None
    sound: SoundManager | None = None
    history: HistoryStore | None = None
    meeting: MeetingController | None = None
    floating: "FloatingWindow | None" = None
    tray: "TrayIcon | None" = None
    updates: UpdateController | None = None
    onboarding: OnboardingController | None = None
    window_input: Any = None
    confirm_rewrite_remote_fn: Callable[[str], bool] | None = None
    aux_model_path_fn: Callable[[str], object] | None = None
    is_model_downloaded_fn: Callable[[str], bool] | None = None
    set_models_dir_fn: Callable[[str | None], bool] | None = None
    skip_theme_init: bool = False


class App(QObject):
    """Central orchestrator that connects capture, recognition, meeting, UI, and lifecycle."""

    _history_committed = pyqtSignal()
    _history_failed = pyqtSignal(str)
    # Writer-thread ticket settlement hops to the GUI thread through this signal.
    _history_ticket_settled = pyqtSignal(int, bool, str)

    @property
    def output_pipeline(self) -> OutputPipeline:
        """Public typed access to ``OutputPipeline`` collaborator."""
        return self._output_pipeline()

    @property
    def output_snapshot(self):
        """Public read-only snapshot of output pipeline state."""
        return self._output_pipeline().snapshot()

    @property
    def reload_coordinator(self) -> ReloadCoordinator:
        """Public typed access to ``ReloadCoordinator`` collaborator."""
        return self._reload_coordinator()

    @property
    def applied_recognition_settings(self) -> RecognitionSettings:
        """Currently applied ``RecognitionSettings`` snapshot."""
        return self._reload_coordinator().applied_recognition_settings

    @property
    def reload_snapshot(self):
        """Public read-only snapshot of deferred reload & model-loading state."""
        return self._reload_coordinator().snapshot()

    # 友好化错误信息映射
    ERROR_HINTS: ClassVar[dict[str, str]] = {
        "已断开": "音频设备已断开\n请重新连接设备，或在设置 → 通用 → 录音与输入 中刷新并选择其他设备",
        "麦克风": "无法访问麦克风\n请检查：1) 麦克风是否已连接\n2) 是否被其他应用占用\n3) 系统隐私设置",
        "模型未就绪": "语音模型未就绪\n请打开 SayInk（点击托盘图标）→ 引擎 → 下载模型",
        "模型未下载": "语音模型未下载\n请打开 SayInk（点击托盘图标）→ 引擎 → 下载模型",
        "录音过短": "录音过短\n请按住快捷键说完一句再松开",
        "未采到音频": "未采到音频\n请按住快捷键说完一句再松开。若再次出现，请到通用 → 测试声音",
        "未识别": "未识别到语音内容\n请确保音频来源与设备正确，并靠近麦克风或播放电脑声音",
        "音频设备": "无法打开音频设备\n请在设置 → 通用 → 录音与输入 中刷新并选择设备",
        "系统声音": "无法采集系统声音\nWindows 可启用立体声混音或安装 PyAudioWPatch；混合模式需配置电脑播放设备",
        "输出失败": "输出失败\n请确保目标窗口可接收文本输入",
    }

    # 先匹配更具体的来源。``ERROR_HINTS`` 里「麦克风」写在「音频设备」和
    # 「系统声音」前面，按字典顺序会把混音失败说成麦克风问题。
    _ERROR_HINT_ORDER: ClassVar[tuple[str, ...]] = (
        "系统声音",
        "已断开",
        "音频设备",
        "麦克风",
        "模型未就绪",
        "模型未下载",
        "录音过短",
        "未采到音频",
        "未识别",
        "输出失败",
    )

    @classmethod
    def _friendly_error(cls, original_msg: str) -> str:
        """将技术性错误信息转换为友好提示"""
        for keyword in cls._ERROR_HINT_ORDER:
            if keyword in original_msg:
                return cls.ERROR_HINTS[keyword]
        return original_msg

    @classmethod
    def create_headless(
        cls,
        config: Config | None = None,
        *,
        modules: AppModules | None = None,
        on_release_instance_lock: Callable[[], None] | None = None,
        strict_specs: bool = True,
        **overrides,
    ) -> "App":
        """Construct a real ``App`` with lightweight mock collaborators and no OS/UI hooks."""
        from unittest.mock import MagicMock

        def _mock(target_cls: type | tuple[str, ...], *extra: str) -> MagicMock:
            if not strict_specs:
                return MagicMock()
            if isinstance(target_cls, tuple):
                return MagicMock(spec=sorted({*target_cls, *extra}))
            return MagicMock(spec=_collaborator_attr_spec(target_cls, *extra))

        base = modules or AppModules()
        recorder = overrides.pop("recorder", base.recorder)
        if recorder is None:
            recorder = _mock(
                AudioRecorder,
                "is_recording",
                "is_continuous",
                "storage_busy",
                "recovery_available",
                "input_source",
                "input_source_display",
            )
            recorder.is_recording = False
            recorder.is_continuous = False
            recorder.storage_busy = False
            recorder.recovery_available = False
            recorder.input_source = (
                str(config.get("audio.input_source", "microphone"))
                if config is not None
                else "microphone"
            )
            recorder.input_source_display = "麦克风"
        recognizer = overrides.pop("recognizer", base.recognizer)
        if recognizer is None:
            recognizer = _mock(
                SpeechRecognizer,
                "is_ready",
                "is_loading",
                "is_silent_loading",
                "current_model_id",
                "running_workers",
                "running_transcribe_workers",
                "for_model_id",
            )
            recognizer.is_ready = True
            recognizer.is_loading = False
            recognizer.is_silent_loading = False
            recognizer.current_model_id = (
                str(config.get("stt.model_id", DEFAULT_MODEL_ID) or DEFAULT_MODEL_ID)
                if config is not None
                else DEFAULT_MODEL_ID
            )
            recognizer.running_workers = ()
            recognizer.running_transcribe_workers = ()
        floating = overrides.pop("floating", base.floating)
        if floating is None:
            floating = _mock(_HEADLESS_FLOATING_SPEC)
            floating.call_when_painted.side_effect = lambda fn: fn()
        fields: dict[str, object] = {
            "hotkey_mgr": overrides.pop("hotkey_mgr", base.hotkey_mgr) or _mock(HotKeyManager),
            "recorder": recorder,
            "recognizer": recognizer,
            "polisher": overrides.pop("polisher", base.polisher) or _mock(TextPolisher),
            "paster": overrides.pop("paster", base.paster) or _mock(TextPaster),
            "sound": overrides.pop("sound", base.sound) or _mock(SoundManager),
            "floating": floating,
            "tray": overrides.pop("tray", base.tray) or _mock(_HEADLESS_TRAY_SPEC),
            "meeting": overrides.pop("meeting", base.meeting),
            "updates": overrides.pop("updates", base.updates),
            "onboarding": overrides.pop("onboarding", base.onboarding),
            "aux_model_path_fn": overrides.pop(
                "aux_model_path_fn", base.aux_model_path_fn or (lambda _mid: None)
            ),
            "is_model_downloaded_fn": overrides.pop(
                "is_model_downloaded_fn", base.is_model_downloaded_fn or (lambda _mid: True)
            ),
            "set_models_dir_fn": overrides.pop(
                "set_models_dir_fn", base.set_models_dir_fn or (lambda _p: True)
            ),
            "window_input": overrides.pop("window_input", base.window_input),
            "confirm_rewrite_remote_fn": overrides.pop(
                "confirm_rewrite_remote_fn", base.confirm_rewrite_remote_fn
            ),
            "skip_theme_init": overrides.pop("skip_theme_init", True),
        }
        history = overrides.pop("history", base.history)
        if history is None:
            history = _mock(HistoryStore, "disabled")
            history.disabled = False
        fields["history"] = history
        if overrides:
            unknown = ", ".join(sorted(overrides))
            raise TypeError(f"Unexpected create_headless collaborator(s): {unknown}")
        app = cls(
            config=config,
            modules=AppModules(**fields),  # type: ignore[arg-type]
            on_release_instance_lock=on_release_instance_lock,
        )
        app._onboarding.show_welcome = lambda: None
        app._onboarding.show_setup = lambda: None
        app._onboarding.ask_history_enabled = lambda: False
        app._updates.maybe_auto_check = lambda: None
        return app

    def __init__(
        self,
        config: Config | None = None,
        *,
        modules: AppModules | None = None,
        on_release_instance_lock: Callable[[], None] | None = None,
    ):
        super().__init__()

        self._modules = modules
        self._config = config if config is not None else Config()
        self._current_transcription = ""
        self._live_committed = ""
        self._live_raw_committed = ""
        self._stream_bar_committed = ""
        self._live_inflight = ""
        self._hold_paste_sent = False
        self._hold_in_progress = False
        self._last_meeting_refusal = ""
        self._hold_target = (0, "")
        self._hold_duration_ms = 0
        self._hold_failed_slices = 0
        self._hold_opened_at = 0.0
        self._hold_request = 0
        self._hold_utterance: UtteranceContext | None = None
        self._recorder_error_seq = 0
        self._open_utterance_history_only: deque[bool] = deque(maxlen=256)
        self._continuous_failed_segments = 0
        self._toast_guard_until = 0.0
        self._transcribing_segment: _QueuedSegment | None = None
        self._is_transcribing = False
        self._segment_queue: list[_QueuedSegment] = []
        self._prefetch_segment: _QueuedSegment | None = None
        self._failed_cached_audio = []
        self._embedder: SpeakerEmbedder | None = None
        self._embedder_policy_key: tuple[bool, bool] | None = None
        self._reload_coord = self._build_reload_coordinator()
        self._output_pipe = self._build_output_pipeline()
        self._reload_coord.init_models_dir_notice()

        self._speakers = self._new_speaker_session()
        self._reclustered_session_id: str | None = None
        self._draining_dictation_sessions: dict[str, SpeakerSession] = {}
        self._continuous_user_stopped = False
        self._continuous_start_pending = False
        self._conflict_dialog_open = False
        self._hold_session_id: str | None = None
        self._current_session_id: str | None = None
        self._current_seq = 0
        self._pending_turn_context: _SegmentContext | None = None
        self._pending_turn_audio: np.ndarray | None = None
        self._short_tap_tray_last_at = 0.0
        self._hotkey_conflict_warned = False
        self._exit_dialog_open = False
        self._exit_started = False
        self._on_release_instance_lock = on_release_instance_lock
        self._instance_lock_released = False
        self._quit_drain_deadline: float | None = None
        self._quit_drain_timeout_s = QUIT_NATIVE_DRAIN_TIMEOUT_S
        self._recovery_busy = False
        self._meeting_capture_pending = False
        self._meeting_user_paused = False
        self._restore_main_after_menu = False
        self._hotkey_mgr: HotKeyManager
        self._recorder: AudioRecorder
        self._recognizer: SpeechRecognizer
        self._polisher: TextPolisher
        self._paster: TextPaster
        self._sound: SoundManager
        self._history: HistoryStore
        self._meeting: MeetingController
        self._floating: "FloatingWindow"
        self._tray: "TrayIcon"
        self._main: "MainWindow | None" = None

        log.info("正在初始化各模块...")
        self._init_modules()
        log.info("正在初始化界面...")
        self._init_ui()
        self._updates = (
            modules.updates
            if modules is not None and modules.updates is not None
            else UpdateController(
                self._config,
                parent=self,
                status_sink=self._settings_widget,
                tray=self._tray,
                show_about=lambda: self._show_main_window("about"),
                confirm_exit=lambda: self._confirm_exit(install_update=True),
                finish_quit=self._finish_quit,
                exit_started=lambda: self._exit_started,
            )
        )
        self._onboarding = (
            modules.onboarding
            if modules is not None and modules.onboarding is not None
            else OnboardingController(
                self._config,
                parent=self,
                dialog_parent=self._visible_main_window,
                is_continuous_mode=self._is_continuous_mode,
                show_main_window=self._show_main_window,
            )
        )
        self._connect_signals()
        self._sync_hotkey_trigger_mode()
        self._configure_stt(boot=True)
        self._update_tray_models()

    def _safe_attr(self, name: str, default=None):
        """Read an instance attribute without triggering ``QObject.__getattr__`` on ``__new__`` stubs."""
        return self.__dict__.get(name, default)

    def _aux_model_path(self, model_id: str):
        modules = self._safe_attr("_modules")
        if modules is not None and modules.aux_model_path_fn is not None:
            return modules.aux_model_path_fn(model_id)
        return aux_model_path(model_id)

    def _is_model_downloaded(self, model_id: str) -> bool:
        modules = self._safe_attr("_modules")
        if modules is not None and modules.is_model_downloaded_fn is not None:
            return bool(modules.is_model_downloaded_fn(model_id))
        from sayink.speech_recognizer import is_model_downloaded

        return bool(is_model_downloaded(model_id))

    def _is_asr_model_downloaded(self, model_id: str) -> bool:
        from sayink.speech_recognizer import is_aux_model

        if not model_id or is_aux_model(model_id):
            return False
        return bool(self._is_model_downloaded(model_id))

    def _on_output_watchdog_reset(self) -> None:
        self._inflight_rewrite_target = None
        self._inflight_rewrite_token = 0

    def _build_output_pipeline(self) -> OutputPipeline:
        from sayink.asr_correction import correction_rejection_reason

        pipe = OutputPipeline(
            schedule_later=lambda ms, fn: self._later(ms, fn),
            pump_queue=lambda: self._pump_segment_queue(),
            schedule_queue_pump=lambda: self._schedule_queue_pump(),
            finish_empty_recognition=lambda: self._finish_empty_recognition(),
            refresh_continuous_ui=lambda: self._refresh_continuous_ui_after_output(),
            maybe_finish_dictation_speakers=lambda: self._maybe_finish_dictation_speakers(),
            stop_continuous_user_session=lambda: self._stop_continuous_user_session(),
            ask_history_output_conflict=lambda **kw: self._ask_history_output_conflict(**kw),
            glossary_for_pending_segment=lambda: self._glossary_for_pending_segment(),
            continuous_session_active=lambda: self._continuous_session_active(),
            continuous_user_stopped=lambda: bool(self._safe_attr("_continuous_user_stopped", False)),
            has_queued_segments=lambda: bool(self._safe_attr("_segment_queue")),
            meeting_active=lambda: self._meeting_active(),
            exit_started=lambda: bool(self._safe_attr("_exit_started", False)),
            hold_target=lambda: self._safe_attr("_hold_target", (0, "")),
            clear_transcribing=lambda: setattr(self, "_is_transcribing", False),
            on_watchdog_reset=lambda: self._on_output_watchdog_reset(),
            friendly_error=self._friendly_error,
            output_text_dispatch=lambda text, **kw: self._output_text(text, **kw),
            handle_paste_result_dispatch=lambda result, **kw: self._handle_paste_result(result, **kw),
            copy_to_clipboard=lambda text: pyperclip.copy(text),
            now_monotonic=lambda: time.monotonic(),
            now_wall=lambda: time.time(),
            platform_name=lambda: sys.platform,
            watchdog_ms=lambda: OUTPUT_WATCHDOG_MS,
            recent_context_window_s=lambda: RECENT_OUTPUT_CONTEXT_S,
            polish_reject_fn=lambda raw, pol: polish_rejection_reason(raw, pol),
            correction_reject_fn=lambda raw, pol, g: correction_rejection_reason(raw, pol, g),
            llm_remote_host_pending=lambda: self._llm_remote_host_pending(),
            notify_llm_consent_required=lambda host: self._notify_llm_consent_required(host),
            record_unsaved_meeting_segment=lambda row: self._record_unsaved_meeting_segment(row),
        )
        self._sync_output_pipeline_refs(pipe)
        return pipe

    def _llm_remote_host_pending(self) -> str:
        """Unconfirmed remote ``scheme://host`` for dictation polish/correction, else ""."""
        from sayink.llm.endpoint import llm_remote_host_needing_confirmation

        config = self._safe_attr("_config")
        if not isinstance(config, _ConfigRules):
            return ""
        return llm_remote_host_needing_confirmation(config)

    def _notify_llm_consent_required(self, host: str) -> None:
        warned = self.__dict__.setdefault("_llm_consent_warned", set())
        if host in warned:
            return
        warned.add(host)
        tray = self._safe_attr("_tray")
        show = getattr(tray, "showMessage", None)
        if callable(show):
            show(
                "SayInk",
                f"文字润色未发送：尚未确认远程 AI 服务 {host}。本次已直接输出原文；"
                "请在 设置 → AI 服务 重新开启「文字润色」并确认后生效。",
                QSystemTrayIcon.MessageIcon.Warning,
                8000,
            )

    def _record_unsaved_meeting_segment(self, row: SegmentRecord) -> None:
        record_fn = getattr(self._meeting_or_none(), "record_unsaved_segment", None)
        if callable(record_fn):
            record_fn(row.session_id, row)

    def _sync_output_pipeline_refs(self, pipe: OutputPipeline) -> None:
        d = self.__dict__
        pipe.config = d.get("_config")
        pipe.polisher = d.get("_polisher")
        pipe.paster = d.get("_paster")
        pipe.history = d.get("_history")
        pipe.floating = d.get("_floating")
        pipe.tray = d.get("_tray")
        pipe.recorder = d.get("_recorder")

    def _output_pipeline(self) -> OutputPipeline:
        d = self.__dict__
        pipe = d.get("_output_pipe")
        if pipe is None:
            pipe = self._build_output_pipeline()
            d["_output_pipe"] = pipe
        else:
            self._sync_output_pipeline_refs(pipe)
        return pipe

    def _reset_continuous_stop_flags(self) -> None:
        self._continuous_user_stopped = False
        self._output_pipeline().keep_unsaved_continuous_text = False

    def _rebuild_speaker_embedder(self) -> None:
        self._embedder = None
        self._embedder_policy_key = None
        self._speaker_embedder()
        if not self._meeting_active() and self._safe_attr("_current_session_id") is None:
            self._speakers = self._new_speaker_session()

    # ── ReloadHostProtocol implementation ─────────────────────────

    def is_meeting_active(self) -> bool:
        return self._meeting_active()

    def meeting_save_audio_override(self) -> bool | None:
        return getattr(getattr(self._safe_attr("_meeting"), "options", None), "save_audio", None)

    def is_reload_pipeline_busy(self) -> bool:
        return self._pipeline_busy() or bool(
            getattr(self._safe_attr("_meeting"), "importing_media", False)
        )

    def queued_audio_segment_count(self) -> int:
        return len(self._safe_attr("_segment_queue") or ())

    def is_recovery_busy(self) -> bool:
        return bool(self._safe_attr("_recovery_busy", False))

    def is_exit_started(self) -> bool:
        return bool(self._safe_attr("_exit_started", False))

    def is_onboarding_active(self) -> bool:
        return getattr(self._safe_attr("_onboarding"), "_setup_dialog", None) is not None

    def is_main_window_visible(self) -> bool:
        return self._visible_main_window() is not None

    def clear_queued_audio(self) -> None:
        self._clear_queued_audio()

    def stop_continuous_listening(self) -> None:
        self._stop_continuous_listening()

    def reset_continuous_stop_flags(self) -> None:
        self._reset_continuous_stop_flags()

    def rebuild_speaker_embedder(self) -> None:
        self._rebuild_speaker_embedder()

    def sync_hotkey_trigger_mode(self) -> None:
        self._sync_hotkey_trigger_mode()

    def sync_settings_runtime_status(self, status: Any = None) -> None:
        self._sync_settings_runtime_status(status)

    def sync_recognition_runtime_status(self) -> None:
        self._sync_recognition_runtime_status()

    def sync_deferred_settings_notice(self, notice: str = "") -> None:
        self._sync_deferred_settings_notice(notice)

    def sync_tray_status_summary(self, status: Any = None) -> None:
        self._sync_tray_status_summary(status)

    def _build_reload_coordinator(self) -> ReloadCoordinator:
        modules = self._safe_attr("_modules")
        set_dir_fn = (
            modules.set_models_dir_fn
            if modules is not None and modules.set_models_dir_fn is not None
            else (lambda p: set_models_dir(p))
        )
        coord = ReloadCoordinator(
            host=self,
            config=self._safe_attr("_config"),
            aux_model_path_fn=lambda mid: self._aux_model_path(mid),
            set_models_dir_fn=set_dir_fn,
            is_model_downloaded_fn=(
                modules.is_model_downloaded_fn
                if modules is not None and modules.is_model_downloaded_fn is not None
                else None
            ),
            now_monotonic=lambda: time.monotonic(),
        )
        self._sync_reload_coordinator_refs(coord)
        return coord

    def _sync_reload_coordinator_refs(self, coord: ReloadCoordinator) -> None:
        d = self.__dict__
        coord.sync_config_if_needed(d.get("_config"))
        coord.recorder = d.get("_recorder")
        coord.recognizer = d.get("_recognizer")
        coord.floating = d.get("_floating")
        coord.tray = d.get("_tray")
        coord.sound = d.get("_sound")
        coord.paster = d.get("_paster")

    def _reload_coordinator(self) -> ReloadCoordinator:
        d = self.__dict__
        coord = d.get("_reload_coord")
        if coord is None:
            coord = self._build_reload_coordinator()
            d["_reload_coord"] = coord
        else:
            self._sync_reload_coordinator_refs(coord)
        return coord

    def _init_modules(self):
        m = self._modules
        self._active_rewrite: _RewriteContext | None = None
        self._inflight_rewrite_target: tuple[int, str] | None = None
        self._inflight_rewrite_token: int = 0
        self._hotkey_mgr = (
            m.hotkey_mgr
            if m is not None and m.hotkey_mgr is not None
            else HotKeyManager(
                self._config.get("hotkey", DEFAULT_HOTKEY),
                paste_last_hotkey=str(self._config.get("audio.paste_last_hotkey", "") or ""),
                rewrite_hotkey=str(self._config.get("audio.rewrite_hotkey", "") or ""),
            )
        )
        self._recorder = m.recorder if m is not None and m.recorder is not None else AudioRecorder()
        cfg_dir = getattr(self._config, "config_dir", None)
        if isinstance(cfg_dir, (str, os.PathLike)):
            from pathlib import Path
            from sayink.audio_recovery import (
                normalize_meeting_audio_retention_days,
                purge_expired_saved_recordings,
                sweep_orphan_pending,
            )

            rec_root = Path(cfg_dir) / "audio-recovery"
            sweep_orphan_pending(rec_root)
            retention_days = normalize_meeting_audio_retention_days(
                self._config.get("meeting.audio_retention_days", 0)
            )
            if retention_days > 0:
                purge_expired_saved_recordings(rec_root, retention_days=retention_days)
        self._apply_audio_options()
        self._apply_audio_config()
        self._recognizer = (
            m.recognizer if m is not None and m.recognizer is not None else SpeechRecognizer()
        )
        self._polisher = m.polisher if m is not None and m.polisher is not None else TextPolisher()
        self._paster = (
            m.paster
            if m is not None and m.paster is not None
            else TextPaster(
                restore_clipboard=self._config.get("output.restore_clipboard", True),
                keep_on_unverified=True,
            )
        )
        self._sound = (
            m.sound
            if m is not None and m.sound is not None
            else SoundManager(enabled=self._config.get("sound_enabled", False))
        )
        self._history = (
            m.history
            if m is not None and m.history is not None
            else HistoryStore(db_path=self._config.config_dir / "history.db")
        )
        self._meeting = (
            m.meeting
            if m is not None and m.meeting is not None
            else MeetingController(
                self._config,
                self._history,
                pending_segments=self._pending_segment_count,
                drain_stage=self._meeting_drain_stage,
                parent=self,
            )
        )
        if callable(getattr(self._meeting, "set_external_block", None)):
            self._meeting.set_external_block(self._media_import_conflict)
        if callable(getattr(self._meeting, "set_media_runner", None)):
            self._meeting.set_media_runner(self._run_media_import)
        finished = getattr(self._meeting, "media_import_finished", None)
        failed = getattr(self._meeting, "media_import_failed", None)
        if hasattr(finished, "connect") and hasattr(failed, "connect"):
            finished.connect(self._on_media_import_settled)
            failed.connect(self._on_media_import_failed_notify)
        self._reload_coordinator().deferred_audio_settings = False
        self._meeting_idle_warned = False
        self._unrecognized_meeting_notice = ""
        self._pending_system_silent_warning = ""
        self._meeting_idle_timer = QTimer(self)
        self._meeting_idle_timer.setInterval(30_000)
        self._meeting_idle_timer.timeout.connect(self._on_meeting_idle_tick)

    def _init_ui(self):
        m = self._modules
        self._floating = m.floating if m is not None and m.floating is not None else _ui_class("FloatingWindow")()
        self._tray = m.tray if m is not None and m.tray is not None else _ui_class("TrayIcon")()

        self._tray.set_auto_start(self._config.get("auto_start", False))
        self._tray.show()
        self._floating.set_input_source(
            self._config.get("audio.input_source", "microphone")
        )
        self._floating.set_esc_stops_continuous(self._config.get("audio.esc_stops_continuous", True))
        self._floating.position_committed.connect(self._on_listen_bar_position_committed)
        self._floating.placement_reset.connect(self._on_listen_bar_placement_reset)
        self._apply_listen_bar_preferences()
        if m is None or not m.skip_theme_init:
            # Re-apply after surfaces exist so cold-start dark/system is not stuck
            # on import-time light snapshots for inline-styled widgets.
            self.apply_appearance_theme()
            from sayink.ui.theme import watch_system_color_scheme

            watch_system_color_scheme(self._on_system_color_scheme_changed)

    def _on_system_color_scheme_changed(self) -> None:
        if self._config.get("appearance.theme_mode", "dark") == "system":
            log.info("系统浅/深色外观已变化，重新换肤")
            self.apply_appearance_theme()

    def _meeting_or_none(self) -> MeetingController | None:
        return self._safe_attr("_meeting")

    def _meeting_active(self) -> bool:
        """A meeting owns the audio pipeline (live, paused or draining)."""
        meeting = self._meeting_or_none()
        if meeting is None:
            return False
        active = getattr(meeting, "is_active", None)
        if callable(active):
            try:
                return bool(active())
            except Exception:
                return False
        return bool(active)

    def _capture_open(self) -> bool:
        """A hold or continuous listen still owns the device."""
        if self._safe_attr("_continuous_start_pending", False):
            return True
        recorder = self._safe_attr("_recorder")
        return bool(recorder is not None and getattr(recorder, "is_recording", False))

    def _draining_trigger_mode(self) -> str | None:
        """Keep utterance-level trigger_mode bound until in-flight/queued audio finishes draining."""
        if self._safe_attr("_hold_in_progress", False):
            return TRIGGER_MODE_HOTKEY
        pipe = self.__dict__.get("_output_pipe")
        if self._safe_attr("_is_transcribing", False) and pipe is not None:
            pending = pipe.pending_record
            if pending is not None and pending.trigger_mode in (TRIGGER_MODE_HOTKEY, TRIGGER_MODE_CONTINUOUS):
                return pending.trigger_mode
        queue = self._safe_attr("_segment_queue")
        if queue:
            first = queue[0]
            ctx = first[1] if isinstance(first, tuple) and len(first) >= 2 else getattr(first, "context", None)
            if ctx is not None and getattr(ctx, "trigger_mode", None) in (TRIGGER_MODE_HOTKEY, TRIGGER_MODE_CONTINUOUS):
                return ctx.trigger_mode
        if self._safe_attr("_continuous_user_stopped", False) and pipe is not None and pipe.busy:
            rec = pipe.record_for_output()
            if rec is not None and rec.trigger_mode in (TRIGGER_MODE_HOTKEY, TRIGGER_MODE_CONTINUOUS):
                return rec.trigger_mode
        return None

    def _is_continuous_mode(self) -> bool:
        # A meeting is a continuous session whatever the dictation trigger
        # mode is: segments flow through the same VAD → queue → history path.
        if self._meeting_active():
            return True
        # The saved trigger mode can change while this capture is still open.
        # Stop, paste and segment identity stay on the mode that started it.
        if self._capture_open():
            locked = self._safe_attr("_locked_trigger_mode")
            if locked in (TRIGGER_MODE_HOTKEY, TRIGGER_MODE_CONTINUOUS):
                return locked == TRIGGER_MODE_CONTINUOUS
        draining = self._draining_trigger_mode()
        if draining in (TRIGGER_MODE_HOTKEY, TRIGGER_MODE_CONTINUOUS):
            return draining == TRIGGER_MODE_CONTINUOUS
        return self._config.get("audio.trigger_mode", TRIGGER_MODE_HOTKEY) == TRIGGER_MODE_CONTINUOUS

    def _continuous_session_active(self) -> bool:
        """True while continuous listen session is running (hotkey started, not yet stopped)."""
        return self._is_continuous_mode() and (
            bool(self._recorder.is_continuous)
            or bool(self._safe_attr("_continuous_start_pending", False))
        )

    def _continuous_hotkey_label(self) -> str:
        return format_hotkey(self._config.get("hotkey", DEFAULT_HOTKEY))

    def _refresh_continuous_ui_after_output(self) -> None:
        floating = self._floating
        if getattr(floating, "_unsaved_recovery_active", False) or self._toast_guard_active():
            return
        if self._pipeline_busy():
            return
        if self._continuous_session_active():
            floating.show_listening()
        elif self._continuous_user_stopped and self._pending_segment_count() > 0:
            pending = self._pending_segment_count()
            self._floating.show_continuous_stopped(f"正在处理剩余内容（{pending} 段）")
        else:
            self._floating.dismiss_if_idle()

    def _sync_hotkey_trigger_mode(self) -> None:
        if self._meeting_active():
            continuous = True
        elif self._capture_open() and self._safe_attr("_locked_trigger_mode") in (
            TRIGGER_MODE_HOTKEY,
            TRIGGER_MODE_CONTINUOUS,
        ):
            continuous = self._locked_trigger_mode == TRIGGER_MODE_CONTINUOUS
        else:
            continuous = (
                self._config.get("audio.trigger_mode", TRIGGER_MODE_HOTKEY) == TRIGGER_MODE_CONTINUOUS
            )
        self._hotkey_mgr.set_continuous_trigger_mode(continuous)

    def _connect_signals(self):
        self._hotkey_mgr.recording_start.connect(self._on_recording_start)
        self._hotkey_mgr.recording_stop.connect(self._on_recording_stop)
        self._hotkey_mgr.recording_cancel.connect(self._on_recording_cancel)
        self._hotkey_mgr.continuous_listen_start.connect(self._on_continuous_hotkey_start)
        paste_last_sig = getattr(self._hotkey_mgr, "paste_last_triggered", None)
        if paste_last_sig is not None and hasattr(paste_last_sig, "connect"):
            paste_last_sig.connect(self.paste_last_transcript)
        rewrite_start_sig = getattr(self._hotkey_mgr, "rewrite_start", None)
        if rewrite_start_sig is not None and hasattr(rewrite_start_sig, "connect"):
            rewrite_start_sig.connect(self.start_select_and_rewrite)
        rewrite_stop_sig = getattr(self._hotkey_mgr, "rewrite_stop", None)
        if rewrite_stop_sig is not None and hasattr(rewrite_stop_sig, "connect"):
            rewrite_stop_sig.connect(self.stop_select_and_rewrite)
        rewrite_cancel_sig = getattr(self._hotkey_mgr, "rewrite_cancel", None)
        if rewrite_cancel_sig is not None and hasattr(rewrite_cancel_sig, "connect"):
            rewrite_cancel_sig.connect(self.cancel_select_and_rewrite)
        self._hotkey_mgr.hotkey_tap_too_short.connect(self._on_hotkey_tap_too_short)
        self._hotkey_mgr.esc_pressed.connect(self._on_esc_pressed)
        self._history.add_committed_callback(self._history_committed.emit)
        self._history_committed.connect(self._refresh_open_history_ui)
        # Writer-thread failures hop to the GUI thread through the signal.
        self._history.add_failed_callback(self._history_failed.emit)
        self._history_failed.connect(self._on_history_write_failed)
        self._connect_history_settlement()
        self._connect_stage1_signals()
        self._hotkey_mgr.listener_status.connect(self._on_hotkey_listener_status)
        lock_sig = getattr(self._hotkey_mgr, "session_lock_changed", None)
        if lock_sig is not None and hasattr(lock_sig, "connect"):
            lock_sig.connect(self._on_session_lock_changed)

        self._recorder.volume_changed.connect(self._floating.update_volume)
        self._recorder.recording_finished.connect(self._on_recording_finished)
        self._recorder.segment_ready.connect(self._on_segment_ready)
        opened = getattr(self._recorder, "utterance_opened", None)
        if opened is not None and hasattr(opened, "connect"):
            opened.connect(self._on_utterance_opened)
        self._recorder.segmentation_changed.connect(self._on_segmentation_changed)
        self._recorder.error.connect(self._on_recorder_error)
        self._recorder.warning.connect(self._on_recorder_warning)
        self._recorder.no_speech_warning.connect(self._on_no_speech_warning)
        lane_levels = getattr(self._recorder, "lane_levels_changed", None)
        if lane_levels is not None and hasattr(lane_levels, "connect"):
            lane_levels.connect(self._on_recorder_lane_levels)
        sys_silent = getattr(self._recorder, "system_silent_warning", None)
        if sys_silent is not None and hasattr(sys_silent, "connect"):
            sys_silent.connect(self._on_recorder_system_silent_warning)

        self._recognizer.final_result.connect(self._on_final_result)
        self._recognizer.meeting_result.connect(self._on_speaker_turn_result)
        self._recognizer.partial_result.connect(self._on_partial_result)
        self._recognizer.error.connect(self._on_recognizer_error)
        self._recognizer.ready.connect(self._on_stt_ready)
        self._recognizer.model_load_progress.connect(self._on_model_load_progress)

        self._polisher.polish_complete.connect(self._on_polish_complete)
        self._polisher.polish_error.connect(self._on_polish_error)
        rewrite_ok = getattr(self._polisher, "rewrite_complete", None)
        if rewrite_ok is not None and hasattr(rewrite_ok, "connect"):
            rewrite_ok.connect(self._on_rewrite_complete)
        rewrite_err = getattr(self._polisher, "rewrite_error", None)
        if rewrite_err is not None and hasattr(rewrite_err, "connect"):
            rewrite_err.connect(self._on_rewrite_error)

        self._floating.continuous_stop_requested.connect(self._stop_continuous_user_session)
        cancel_sig = getattr(self._floating, "cancel_requested", None)
        if cancel_sig is not None and hasattr(cancel_sig, "connect"):
            cancel_sig.connect(self._on_floating_cancel_requested)
        self._floating.settings_requested.connect(self._show_settings)
        self._floating.history_requested.connect(self._show_history_window)
        self._floating.meeting_mark_requested.connect(lambda: self._meeting.add_mark())
        self._floating.meeting_open_requested.connect(self._show_meeting_window)

        self._meeting.clock_tick.connect(self._floating.update_meeting_clock)
        self._meeting.notice.connect(self._on_meeting_notice)
        self._meeting.state_changed.connect(self._on_meeting_state_changed)
        self._meeting.generation_finished.connect(self._on_minutes_generated)
        self._meeting.generation_failed.connect(self._on_minutes_failed)

        self._tray.open_settings.connect(self._show_settings)
        self._tray.wake_island.connect(self._on_tray_wake)
        self._tray.history_requested.connect(self._show_history_window)
        self._tray.meeting_start_requested.connect(self._start_meeting_from_tray)
        self._tray.meeting_end_requested.connect(self._end_meeting)
        self._tray.meetings_requested.connect(self._show_meeting_window)
        self._tray.quit_app.connect(self._quit)
        self._tray.auto_start_toggled.connect(self._on_auto_start_toggled)
        self._tray.model_switched.connect(self._on_tray_model_switch)
        self._tray.menu_about_to_show.connect(self._note_main_before_tray_menu)
        self._tray.menu_closed.connect(self._restore_main_after_tray_menu)
        self._tray.check_update_requested.connect(self._updates.check_from_tray)
        self._tray.messageClicked.connect(self._updates.on_tray_message_clicked)

    @staticmethod
    def _connect_optional(owner: object, signal_name: str, slot: Callable[..., Any]) -> bool:
        sig = getattr(owner, signal_name, None)
        if sig is None or not hasattr(sig, "connect"):
            return False
        sig.connect(slot)
        return True

    def _connect_history_settlement(self) -> None:
        """Bridge ``HistoryStore`` per-ticket settlement to the GUI thread (Qt queued signal)."""
        self._history_ticket_settled.connect(self._on_history_ticket_settled)
        setter = getattr(self._history, "set_ticket_settled_callback", None)
        if callable(setter):
            setter(self._history_ticket_settled.emit)
        # Only a real store settles its tickets; mocks keep immediate feedback.
        self._output_pipeline().ticket_settlement_enabled = isinstance(self._history, _RealHistoryStore)

    def _connect_stage1_signals(self) -> None:
        conn = self._connect_optional
        conn(self._recorder, "speech_active_changed", self._on_speech_active_changed)
        conn(self._hotkey_mgr, "continuous_listen_stop", self._on_continuous_hotkey_stop)
        conn(self._hotkey_mgr, "esc_cancel_requested", self._on_esc_cancel_processing)
        conn(self._tray, "stop_continuous_requested", self._stop_continuous_user_session)
        conn(self._floating, "retry_save_requested", self._on_retry_unsaved_history)
        conn(self._floating, "copy_unsaved_requested", self._on_copy_unsaved_history)

    def _on_history_ticket_settled(self, ticket: int, ok: bool, error_msg: str) -> None:
        if self._safe_attr("_exit_started", False):
            return
        self._output_pipeline().on_history_ticket_settled(ticket, ok, error_msg)

    def _on_retry_unsaved_history(self) -> None:
        self._output_pipeline().retry_unsaved_records()

    def _on_copy_unsaved_history(self) -> None:
        self._output_pipeline().copy_unsaved_records()

    def _on_speech_active_changed(self, active: bool) -> None:
        setter = getattr(self._floating, "set_speech_capturing", None)
        if callable(setter):
            setter(bool(active))

    def _on_continuous_hotkey_stop(self) -> None:
        """A fresh >=300 ms hold of the dictation hotkey ends continuous listening."""
        if self._meeting_active():
            return
        if self._continuous_session_active():
            log.info("快捷键长按：结束持续转写")
            self._stop_continuous_user_session()

    def _on_session_lock_changed(self, locked: bool) -> None:
        """Stop continuous listening and pause a live meeting when the desktop locks."""
        if locked:
            self._session_locked = True
            if self._continuous_session_active():
                log.info("锁屏：停止持续转写")
                self._session_lock_notice = "continuous"
                self._stop_continuous_user_session()
            elif self._meeting_active() and self._meeting.state is MeetingState.LIVE:
                log.info("锁屏：暂停会议采集")
                self._session_lock_notice = "meeting"
                self.pause_meeting_capture()
                self._meeting.pause("锁屏期间已暂停采集")
                self._floating.show_meeting_paused(self._meeting.paused_detail)
            return
        notice = str(self._safe_attr("_session_lock_notice", "") or "")
        self._session_lock_notice = ""
        self._session_locked = False
        if notice == "continuous":
            self._floating.show_info("锁屏期间已停止持续转写", "需要时再长按快捷键开始")
        elif notice == "meeting":
            self._floating.show_meeting_paused("锁屏期间已暂停采集，解锁后可在会议页继续")

    def _sync_continuous_listening_ui(self, active: bool) -> None:
        """Tray stop entry + hotkey toggle-stop follow the continuous session."""
        for owner, name in (
            (self._safe_attr("_tray"), "set_continuous_listening"),
            (self._safe_attr("_hotkey_mgr"), "set_continuous_listening_active"),
        ):
            setter = getattr(owner, name, None)
            if callable(setter):
                setter(bool(active))
        tray = self._safe_attr("_tray")
        set_recording = getattr(tray, "set_recording", None)
        if callable(set_recording) and not self._meeting_active():
            set_recording(bool(active))
        main = self._safe_attr("_main")
        mark = getattr(main, "set_continuous_listening", None)
        if callable(mark):
            mark(bool(active))

    def _set_cancellable_processing(self, active: bool) -> None:
        setter = getattr(self._safe_attr("_hotkey_mgr"), "set_cancellable_processing", None)
        if callable(setter):
            setter(bool(active))

    def _on_esc_cancel_processing(self) -> None:
        """Esc after key-up while the single-shot sentence is still being recognized or polished."""
        if self._meeting_active() or self._continuous_session_active():
            return
        if self._recorder.is_recording:
            return
        pipe = self._output_pipeline()
        if pipe.busy and pipe.stage is OutputStage.POLISH and not (
            self._is_transcribing or self._segment_queue
        ):
            log.info("Esc：取消正在进行的润色")
            self._cancel_inflight_polish()
            return
        if self._is_transcribing or self._segment_queue:
            log.info("Esc：取消正在识别的上一句")
            self._cancel_latest_hold_recognition()
            return
        self._set_cancellable_processing(False)

    def _apply_audio_config(self):
        self._reload_coordinator().apply_audio_config()

    def _apply_audio_options(self):
        self._reload_coordinator().apply_audio_options()

    def _set_boundary_context_for_model(self, model_id):
        self._reload_coordinator().set_boundary_context_for_model(model_id)

    def _configure_stt(self, *, boot: bool = False):
        self._reload_coordinator().configure_stt(boot=boot)

    # ── Recording flow ────────────────────────────────

    def _show_model_not_ready(self) -> None:
        if self._recognizer.is_loading:
            coord = self._reload_coordinator()
            coord.cold_boot_load_quiet = False
            coord.user_awaited_model_ready = True
            self._floating.show_model_loading("正在加载语音模型，请稍候...")
            self._tray.set_activity_tooltip("loading")
            return
        hint = self._friendly_error("模型未就绪")
        if self._visible_main_window() is None:
            self._floating.show_error(hint)
        else:
            self._tray.showMessage(
                "SayInk",
                hint,
                QSystemTrayIcon.MessageIcon.Warning,
                6000,
            )

    def _meeting_drain_stage(self) -> str:
        if self._output_pipeline().busy:
            return "写入转写结果"
        if self._safe_attr("_is_transcribing", False):
            return "识别语音"
        return "等待识别模型" if not self._recognizer.is_ready else "等待处理排队语音"

    def _pending_segment_count(self) -> int:
        in_flight = bool(self._safe_attr("_is_transcribing", False)) or self._output_pipeline().busy
        return len(self._safe_attr("_segment_queue") or ()) + (1 if in_flight else 0)

    def _discardable_segment_count(self) -> int:
        """Segments a settings change will actually drop.

        A live meeting keeps its queue. A sentence already in polish or paste
        is not cancelled by ``_clear_queued_audio``, so it must not be counted
        as something the confirmation dialog is about to discard.
        """
        if self._meeting_active():
            return 0
        pending = len(self._segment_queue)
        if self._prefetch_segment is not None:
            pending += 1
        # Sentences already recognized for the open hold (shown on the bar,
        # pasted on key-up) are just as much at stake as queued audio.
        if (self._safe_attr("_live_committed", "") or "").strip():
            pending += 1
        return pending

    def _recording_blocks_mic_test(self) -> bool:
        recorder = self._safe_attr("_recorder")
        if recorder is None:
            return False
        return bool(
            recorder.is_recording
            or recorder.is_continuous
            or self._meeting_active()
            or bool(getattr(self._meeting, "importing_media", False))
        )

    def _capture_or_processing_active(self) -> bool:
        """A capture is open or earlier speech is still being recognized / delivered."""
        return bool(self._capture_open() or self._pipeline_busy() or self._safe_attr("_segment_queue"))

    def _preserves_pending_on_settings_change(self) -> bool:
        """True only when ``on_settings_changed`` defers rather than clearing the queue."""
        if self._meeting_active():
            return True
        recorder = self._safe_attr("_recorder")
        if recorder is not None and (
            getattr(recorder, "is_continuous", False)
            or getattr(recorder, "is_recording", False)
        ):
            return True
        return bool(self._pipeline_busy() or self._safe_attr("_segment_queue"))

    def _drop_unrecognized_meeting_audio(self, reason: str = "模型不可用") -> int:
        """Tell the user when draining drops audio because no model can take it."""
        from sayink.audio_recovery import StoredAudio

        def _is_dictation_seg(seg: Any) -> bool:
            ctx = seg[1] if isinstance(seg, tuple) and len(seg) >= 2 else getattr(seg, "context", None)
            return ctx is not None and getattr(ctx, "trigger_mode", None) in (
                TRIGGER_MODE_CONTINUOUS,
                TRIGGER_MODE_HOTKEY,
            )

        kept: list[Any] = []
        dropped_count = 0
        if self._prefetch_segment is not None and not _is_dictation_seg(self._prefetch_segment):
            self._prefetch_segment = None
            self._recognizer.cancel_current()
            dropped_count += 1
        for seg in self._segment_queue:
            if _is_dictation_seg(seg):
                kept.append(seg)
            else:
                audio_obj = seg[0] if isinstance(seg, tuple) and len(seg) >= 1 else getattr(seg, "audio", None)
                if isinstance(audio_obj, StoredAudio):
                    audio_obj.delete()
                dropped_count += 1
        if dropped_count <= 0:
            return 0
        self._segment_queue[:] = kept
        log.warning("%s，丢弃 %d 段未识别的会议语音", reason, dropped_count)
        detail = (
            f"{reason}，会议末尾 {dropped_count} 段语音未能识别。"
            "若本场保存了会议录音，可在会议页回放核对。"
        )
        self._unrecognized_meeting_notice = detail
        meeting = self._meeting_or_none()
        if meeting is not None:
            if meeting.current_id and reason != "已跳过剩余未识别语音":
                meeting.store.set_capture_notice(meeting.current_id, detail)
            meeting.notice.emit("会议语音未识别", detail)
        tray = self._safe_attr("_tray")
        show = getattr(tray, "showMessage", None)
        if callable(show):
            show("SayInk", detail, QSystemTrayIcon.MessageIcon.Warning, 8000)
        return dropped_count

    def _on_meeting_idle_tick(self) -> None:
        if not self._meeting_active() or self._meeting.state is not MeetingState.LIVE:
            return
        elapsed = self._recorder.seconds_since_last_speech()
        if not isinstance(elapsed, (int, float)) or elapsed < 60:
            self._meeting_idle_warned = False
            return
        if elapsed < MEETING_IDLE_REMINDER_SEC or self._meeting_idle_warned:
            return
        self._meeting_idle_warned = True
        minutes = max(1, int(elapsed // 60))
        detail = f"已连续 {minutes} 分钟没有检测到发言。如果会议已经结束，可以点结束。"
        self._meeting.notice.emit("会议可能已结束", detail)
        self._tray.showMessage("SayInk", detail, QSystemTrayIcon.MessageIcon.Information, 8000)

    def _pipeline_busy(self) -> bool:
        return bool(
            self._safe_attr("_is_transcribing", False)
            or self._output_pipeline().busy
            or self._safe_attr("_prefetch_segment") is not None
            or self._safe_attr("_recovery_busy", False)
        )

    def _on_esc_pressed(self):
        if self._meeting_active():
            # Esc never ends a meeting: an hour of notes must not vanish on a
            # stray key. The bar's end button / tray menu do that.
            return
        if self._continuous_session_active():
            if self._config.get("audio.esc_stops_continuous", True):
                self._stop_continuous_user_session()
        # Hold-to-talk: the hotkey manager sends recording_cancel itself; a
        # second cancel from here would find the recorder stopped and hide
        # 「已取消」 at once.

    def _on_hotkey_listener_status(self, ok: bool, message: str):
        if ok:
            return
        self._tray.showMessage(
            "SayInk",
            message or "快捷键监听未能启动，请在设置中更换快捷键",
            QSystemTrayIcon.MessageIcon.Warning,
            8000,
        )
        self._floating.show_error(message or "快捷键监听未能启动")

    def _remember_load_duration(self) -> None:
        self._reload_coordinator().remember_load_duration()

    def _on_model_load_progress(self, phase: ModelLoadPhase, msg: str):
        if phase is ModelLoadPhase.LOADING and getattr(self._recognizer, "is_silent_loading", False) is True:
            return
        if phase is ModelLoadPhase.READY:
            self._remember_load_duration()
            self._floating.clear_model_loading_lock()
            self._sync_settings_runtime_status()
            return
        if phase is ModelLoadPhase.FAILED:
            coord = self._reload_coordinator()
            coord.cold_boot_load_quiet = False
            coord.user_awaited_model_ready = False
            self._is_transcribing = False
            self._floating.clear_model_loading_lock()
            self._tray.set_activity_tooltip(None)
            self._sync_settings_runtime_status(
                RuntimeStatus(RuntimeState.UNAVAILABLE, "模型载入失败")
            )
            if self._meeting_active():
                self._meeting_capture_pending = False
                if self._recorder.is_continuous or self._recorder.is_recording:
                    self._recorder.stop_continuous()
                if self._meeting.state is MeetingState.DRAINING and not self._recognizer.is_ready:
                    self._drop_unrecognized_meeting_audio("模型载入失败")
                    self._refresh_meeting_bar()
                elif self._meeting_user_paused:
                    self._meeting.pause("你已暂停采集 · 语音模型载入失败，请在设置 → 引擎检查模型后再继续")
                    self._floating.show_meeting_paused(self._meeting.paused_detail)
                    self._tray.set_activity_tooltip("meeting_paused")
                else:
                    self._meeting.pause("语音模型载入失败 · 请检查模型后在会议页继续或结束")
                    self._floating.show_meeting_paused(self._meeting.paused_detail)
                    self._tray.set_activity_tooltip("meeting_paused")
            else:
                self._floating.show_error(self._friendly_error(msg))
            # Outside a meeting, queued audio stays until a model loads.
            if not self._recognizer.is_loading:
                self._pump_segment_queue()
            return
        if self._recorder.is_continuous:
            if self._meeting_active() and self._meeting.state is MeetingState.LIVE:
                log.info("模型重新加载，会议采集暂停")
                self._recorder.stop_continuous()
                self._meeting.pause("语音模型载入中 · 载入完成后自动继续")
                self._meeting_capture_pending = True
                self._floating.show_meeting_paused(self._meeting.paused_detail)
            else:
                log.info("模型重新加载，暂停持续监听")
                self._stop_continuous_listening()
        coord = self._reload_coordinator()
        msg = coord.begin_tracked_model_load(msg)
        suppress_hud = (
            coord.cold_boot_load_quiet
            or getattr(self._safe_attr("_onboarding"), "_setup_dialog", None) is not None
            or (self._visible_main_window() is not None and not self._meeting_active())
        )
        if not suppress_hud:
            coord.user_awaited_model_ready = True
            self._floating.show_model_loading(msg)
        self._tray.set_activity_tooltip("loading")
        self._sync_settings_runtime_status()

    def _capture_source_name(self) -> str:
        source = getattr(self._recorder, "input_source", "")
        if source == INPUT_SOURCE_SYSTEM:
            return "电脑声音"
        if source == INPUT_SOURCE_MIXED:
            return "麦克风和电脑声音"
        return "麦克风"

    def _on_no_speech_warning(self):
        if self._meeting_active():
            return
        log.warning("持续监听长时间未检测到有效语音")
        if getattr(self._recorder, "input_source", "") == INPUT_SOURCE_SYSTEM:
            # A paused video is the usual reason; keep the wording gentle and skip tray popups.
            self._floating.show_warning(
                "暂未听到播放声音",
                "若已暂停播放可忽略；否则请检查电脑声音输出设备",
            )
            self._later(RESULT_TOAST_WITH_HINT_MS, self._refresh_continuous_ui_after_output)
            return
        source = self._capture_source_name()
        holding = bool(getattr(self._recorder, "is_recording", False)) and not self._is_continuous_mode()
        self._floating.show_warning(
            "似乎没采集到声音",
            "当前单次录音长时间未检测到声音" if holding else f"请检查{source}设备与系统隐私权限",
            keep_continuous=self._continuous_session_active(),
        )
        self._tray.showMessage(
            "SayInk",
            (
                f"当前单次录音长时间未检测到声音，请检查{source}。"
                if holding
                else f"持续转写中长时间未检测到语音，请检查{source}与设备设置。"
            ),
            QSystemTrayIcon.MessageIcon.Warning,
            6000,
        )

    def _meeting_blocks_hotkey(self) -> bool:
        """Dictation hotkeys are parked while a meeting owns the microphone."""
        if not self._meeting_active():
            return False
        # The bar title must match the meeting. A live capture is not paused;
        # only the dictation hotkey is parked. Refresh restores the real bar.
        if self._meeting.state is MeetingState.LIVE:
            self._floating.show_meeting(
                self._meeting.elapsed_text(),
                detail="转写快捷键在会议中不可用",
            )
        elif self._meeting.state is MeetingState.DRAINING:
            self._floating.show_meeting_paused(
                "转写快捷键在会议中不可用",
                title="会议结束中",
            )
        else:
            self._floating.show_meeting_paused("转写快捷键在会议中不可用")
        self._later(MEETING_BAR_REFRESH_MS, self._refresh_meeting_bar)
        return True

    def _refresh_meeting_bar(self) -> None:
        if not self._meeting_active():
            return
        if self._meeting.state is MeetingState.PAUSED:
            self._floating.show_meeting_paused(self._meeting.paused_detail)
        elif self._meeting.state is MeetingState.DRAINING:
            pending = self._pending_segment_count()
            self._floating.show_meeting_paused(
                f"正在整理文字稿（剩余 {pending} 段）" if pending else "正在整理文字稿",
                title="会议结束中",
            )
        else:
            self._floating.show_meeting(self._meeting.elapsed_text())

    def _on_recording_start(self):
        if self._recovery_busy:
            return
        if self._safe_attr("_exit_started", False):
            return
        if self._meeting_blocks_hotkey():
            return
        self._apply_pending_recognition_settings()
        if self._is_continuous_mode():
            return
        if not self._recognizer.is_ready:
            self._show_model_not_ready()
            return

        if (
            self._is_transcribing
            or self._segment_queue
            or self._safe_attr("_inflight_rewrite_target") is not None
        ):
            # A previous hold is still being recognized or waits in the queue
            # behind an output in flight. Starting a new hold now would merge
            # that utterance into this one, and Esc would discard it.
            log.warning("上一轮语音尚未识别完，忽略新的录音请求")
            self._show_busy_transcribing_refusal()
            return

        self._hold_request += 1
        request = self._hold_request
        if not self._ensure_history_output_ready():
            return
        if request != self._hold_request:
            log.info("确认框期间快捷键已松开，不开始录音")
            self._reset_recording_ui_after_abort()
            return
        log.info("开始录音（来源: %s）...", self._recorder.input_source_display)
        self._locked_trigger_mode = TRIGGER_MODE_HOTKEY
        self._hold_session_id = uuid4().hex
        self._hold_target = self._read_paste_target()
        self._hold_utterance = self._build_utterance(
            session_id=self._hold_session_id,
            trigger_mode=TRIGGER_MODE_HOTKEY,
            target=self._hold_target,
            snapshot=self._capture_target_snapshot(self._hold_target[0]),
        )
        self._current_transcription = ""
        self._hold_paste_sent = False
        self._hold_duration_ms = 0
        self._hold_failed_slices = 0
        self._output_pipeline().capture_lost_notice = ""
        self._set_cancellable_processing(False)
        # H-18: Start audio capture immediately before first-frame HUD paint so
        # initial syllables spoken right after hotkey press are never clipped.
        self._hold_opened_at = time.monotonic()
        if not self._start_hold_capture():
            return
        self._hold_in_progress = True
        self._clear_live_transcript()
        self._play_start_cue()
        self._tray.set_recording(True)
        self._tray.set_activity_tooltip("recording")
        self._floating.show_recording()
        self._arm_max_hold_timer(request)

    def _arm_max_hold_timer(self, request: int) -> None:
        timer = self.__dict__.get("_max_hold_timer")
        if timer is None:
            try:
                timer = QTimer(self)
            except RuntimeError:
                return
            timer.setSingleShot(True)
            timer.timeout.connect(lambda: self._enforce_max_hold(self._max_hold_request))
            self.__dict__["_max_hold_timer"] = timer
        self._max_hold_request = request
        timer.start(MAX_SINGLE_HOLD_MS)

    def _show_busy_transcribing_refusal(self) -> None:
        """Refused 2nd hold: never offer a 取消 that would silently kill sentence A."""
        try:
            self._floating.show_busy_transcribing(allow_cancel=False)
        except TypeError:
            self._floating.show_busy_transcribing()

    def _start_hold_capture(self) -> bool:
        """Open the device; False (with the recorder's own error left on screen) on failure."""
        errors_before = int(self._safe_attr("_recorder_error_seq", 0) or 0)
        self._recorder.start(continuous=False)
        failed = int(self._safe_attr("_recorder_error_seq", 0) or 0) != errors_before
        if not failed and isinstance(self._recorder, _RealAudioRecorder):
            failed = not self._recorder.is_recording
        if not failed:
            return True
        log.warning("录音设备未能打开，本次不开始录音")
        self._tray.set_recording(False)
        self._tray.set_activity_tooltip(None)
        return False

    def _enforce_max_hold(self, request: int) -> None:
        """Safety cap for a wedged hold whose key-up never arrives."""
        if request != self._hold_request or not getattr(self._recorder, "is_recording", False):
            return
        if getattr(self._recorder, "is_continuous", False) or self._meeting_active():
            return
        log.warning("单次录音超过 %d 秒仍未松开，自动结束", MAX_SINGLE_HOLD_MS // 1000)
        pause = getattr(self._hotkey_mgr, "pause", None)
        resume = getattr(self._hotkey_mgr, "resume", None)
        if callable(pause) and callable(resume):
            pause()  # clears the latched hold and emits recording_stop
            resume()
        if getattr(self._recorder, "is_recording", False):
            self._on_recording_stop()
        self._tray.showMessage(
            "SayInk",
            "单次录音已达 5 分钟上限，已自动结束并开始识别。",
            QSystemTrayIcon.MessageIcon.Warning,
            6000,
        )

    def _capture_target_snapshot(self, hwnd: int) -> object:
        if not hwnd:
            return None
        try:
            return capture_paste_target_snapshot(int(hwnd))
        except Exception:
            log.debug("采集目标输入框快照失败", exc_info=True)
            return None

    def _preset_id_for(self, target_app: str) -> str:
        try:
            rule = resolve_app_style_rule(target_app, self._config.get("llm.app_presets", []) or [])
        except Exception:
            return ""
        return str(getattr(rule, "preset_id", "") or "") if rule is not None else ""

    def _frozen_history_only(self, trigger_mode: str) -> bool | None:
        try:
            return bool(
                _ConfigRules.history_only_for_capture(
                    self._config, self._history_source(), trigger_mode=trigger_mode,
                )
            )
        except Exception:
            return None

    def _build_utterance(
        self,
        *,
        session_id: str,
        trigger_mode: str,
        target: tuple[int, str],
        snapshot: object,
        history_only: bool | None = None,
    ) -> UtteranceContext:
        """Freeze destination, focus policy and LLM-context eligibility at capture time."""
        hwnd, app_name = int(target[0] or 0), str(target[1] or "")
        preset_id = self._preset_id_for(app_name)
        return UtteranceContext(
            session_id=session_id,
            trigger_mode=trigger_mode,
            history_only=(
                history_only if history_only is not None else self._frozen_history_only(trigger_mode)
            ),
            target_hwnd=hwnd,
            target_app=app_name,
            baseline_snapshot=snapshot,
            strict_subfocus=trigger_mode == TRIGGER_MODE_HOTKEY,
            append_fallback=trigger_mode == TRIGGER_MODE_CONTINUOUS,
            preset_id=preset_id,
            allow_llm_context=preset_id != "raw",
        )

    def _play_start_cue(self, input_source: str | None = None) -> None:
        src = str(
            input_source
            or getattr(self._recorder, "_input_source", "")
            or self._config.get("audio.input_source", INPUT_SOURCE_MICROPHONE)
        )
        if src in (INPUT_SOURCE_SYSTEM, INPUT_SOURCE_MIXED) and getattr(self._sound, "enabled", True):
            suppress = getattr(self._recorder, "suppress_system_loopback_ms", None)
            if callable(suppress):
                suppress(240)
        self._sound.play_start()

    def _note_hold_abandoned_before_open(self) -> None:
        """A key-up or Esc before the device opens cancels the hold being confirmed."""
        if getattr(self._recorder, "is_recording", False):
            return
        self._hold_request += 1

    def _on_recording_stop(self):
        if self._meeting_active() or self._is_continuous_mode():
            return
        self._note_hold_abandoned_before_open()
        if not self._recorder.is_recording:
            self._release_unstarted_hold()
            return

        log.info("停止录音，开始识别...")
        self._sound.play_stop()
        self._tray.set_recording(False)
        self._tray.set_activity_tooltip("recognizing")
        # The key is up: the bar must stop saying 「松开结束，Esc 取消」.
        self._floating.end_capture()
        self._recorder.stop()
        # Esc now cancels the sentence still being recognized (matches the 取消 tooltip).
        self._set_cancellable_processing(True)
        self._later(0, self._apply_pending_recognition_settings)

    def _reset_recording_ui_after_abort(self):
        """录音未真正开始或已结束时，收回托盘/浮窗状态（防止短按后浮窗常驻）。"""
        self._tray.set_recording(False)
        self._tray.set_activity_tooltip(None)
        if not self._is_continuous_mode():
            self._floating.dismiss_if_idle()

    def _release_unstarted_hold(self) -> None:
        """The key went up on a hold the app refused or failed to start. The
        bar is showing why (模型载入中 / 请稍候 / an error) and dismisses that
        itself; the tray keeps describing work still in flight."""
        self._tray.set_recording(False)
        if not (self._pipeline_busy() or self._recognizer.is_loading):
            self._tray.set_activity_tooltip(None)

    def _on_recording_cancel(self):
        if self._meeting_active() or self._is_continuous_mode():
            return
        self._note_hold_abandoned_before_open()
        if not self._recorder.is_recording:
            # This hold never started (refused while the previous utterance
            # was still in the pipeline, or aborted early), so Esc has nothing
            # to cancel. The utterance already in flight was not asked to go.
            log.info("Esc：当前没有进行中的录音，忽略取消")
            self._release_unstarted_hold()
            return
        self._hold_paste_sent = True
        self._hold_in_progress = False
        self._hold_duration_ms = 0
        self._set_cancellable_processing(False)
        # A hold cannot start while an earlier utterance is still queued
        # (_on_recording_start refuses), so everything here is this hold's:
        # the queue, the slice being recognised right now, and its record.
        self._clear_queued_audio()
        cancel_current = getattr(self._recognizer, "cancel_current", None)
        if callable(cancel_current) and cancel_current():
            log.info("Esc：放弃正在识别的切片")
        self._is_transcribing = False
        # Only this hold's row. A sentence already in polish lives in
        # `output_pending_record` and keeps its original window.
        self._active_rewrite = None
        self._output_pipeline().pending_record = None
        self._pending_turn_context = None
        self._pending_turn_audio = None
        self._clear_live_transcript()
        self._reset_recording_ui_after_abort()
        self._recorder.cancel()
        self._floating.show_cancelled()
        self._later(0, self._apply_pending_recognition_settings)

    def _window_input_backend(self):
        m = self._safe_attr("_modules")
        if m is not None and m.window_input is not None:
            return m.window_input
        backend = self.__dict__.get("_win_input_backend")
        if backend is None:
            backend = (
                Win32WindowInputBackend()
                if sys.platform == "win32"
                else HeadlessWindowInputBackend()
            )
            self.__dict__["_win_input_backend"] = backend
        return backend

    def _fallback_last_history_text(self) -> str:
        """Cold-start 「重贴上一句」: only the last non-deleted segment, as the user last saw it."""
        if not bool(self._config.get("history.enabled", True)):
            return ""
        if getattr(self._history, "disabled", False):
            return ""
        list_sessions = getattr(self._history, "list_sessions", None)
        get_segs = getattr(self._history, "get_session_segments", None)
        if not (callable(list_sessions) and callable(get_segs)):
            return ""
        try:
            sessions = list_sessions(limit=1, offset=0)
            if not sessions:
                return ""
            segs = sorted(get_segs(sessions[0].session_id), key=lambda s: int(getattr(s, "seq", 0) or 0))
            for seg in reversed(segs):
                text = self._segment_display_text(seg)
                if text:
                    return text
            return ""
        except Exception:
            return ""

    @staticmethod
    def _segment_display_text(seg: Any) -> str:
        corrected = str(getattr(seg, "corrected_text", "") or "").strip()
        if corrected:
            return corrected
        polished = str(getattr(seg, "polished_text", "") or "")
        if polished == "\u200b":
            return ""  # the user deleted this segment in history
        polished = polished.replace("\u200b", "").strip()
        if polished:
            return polished
        return str(getattr(seg, "raw_text", "") or "").replace("\u200b", "").strip()

    def _rewrite_recovery_hint(self) -> str:
        raw_hk = str(self._config.get("audio.paste_last_hotkey", "") or "").strip()
        if raw_hk:
            return f"结果已暂存为「上一句」，可按 {format_hotkey(raw_hk)} 重贴"
        return "结果已暂存为「上一句」，可在设置绑定重贴快捷键后重贴"

    def paste_last_transcript(self) -> bool:
        """Paste the most recent non-meeting transcript into the current foreground window."""
        if self._safe_attr("_exit_started", False) or self._meeting_blocks_hotkey():
            return False
        if self._pipeline_busy() or getattr(self._recorder, "is_recording", False):
            self._floating.show_info("当前正在处理语音", "请稍后再重贴上一句")
            return False
        text = (self._output_pipeline().last_output_text or "").strip()
        if not text:
            text = self._fallback_last_history_text()
        if not text:
            self._floating.show_info("暂无上一句可重贴", "请先完成一次语音转写")
            return False
        target_hwnd, target_app = self._read_paste_target()
        pipe = self._output_pipeline()
        pipe.raw_text = ""
        pipe.stage = OutputStage.PASTE
        pipe.stage_text = text
        pipe.stage_record = None
        pipe.mark_busy()
        paste_token = pipe.token
        done_called = False

        def _on_done(result: PasteResult | str) -> None:
            nonlocal done_called
            if done_called or self._safe_attr("_exit_started", False):
                return
            done_called = True
            if paste_token <= pipe.invalidated_token or paste_token != pipe.token:
                return
            pipe.busy = False
            pipe.stage = OutputStage.IDLE
            pipe.stage_text = ""
            status, app_label, _detail = pipe._unpack_paste_result(result)
            dest = app_label or target_app
            if status in ("sent", "pasted"):
                self._floating.show_success(
                    "已重贴上一句",
                    f"发送到 {dest}" if dest else "",
                )
            elif status in ("clipboard", "copied"):
                self._floating.show_info("已复制上一句", "可按 Ctrl+V 粘贴")
            elif status == "unverified":
                self._floating.show_info(
                    "已发送上一句 · 未确认",
                    f"焦点已切换，请检查 {dest}" if dest else "焦点已切换，请确认目标窗口已接收",
                )
            elif status == "skipped":
                pipe.last_output_text = text
                pipe.last_output_at = time.monotonic()
                self._floating.show_warning(
                    "剪贴板已变化，已取消重贴",
                    "上一句仍已保留，可稍后再按重贴快捷键",
                )
            else:
                pipe.last_output_text = text
                pipe.last_output_at = time.monotonic()
                self._floating.show_error("重贴上一句失败：无法写入剪贴板\n上一句仍已保留，可稍后重试")
            self._later(SEGMENT_PUMP_DELAY_MS, self._pump_segment_queue)

        self._paster.paste_async(
            text,
            _on_done,
            target_hwnd=target_hwnd,
            target_app=target_app,
        )
        return True

    def start_select_and_rewrite(self) -> bool:
        """Capture selected text via UIA (never simulating Ctrl+C in terminals) and begin voice instruction capture."""
        if self._recovery_busy or self._safe_attr("_exit_started", False):
            return False
        if self._meeting_blocks_hotkey():
            return False
        self._apply_pending_recognition_settings()
        if not self._recognizer.is_ready:
            self._show_model_not_ready()
            return False
        if self._pipeline_busy() or getattr(self._recorder, "is_recording", False) or self._segment_queue:
            if self._continuous_session_active() or getattr(self._recorder, "is_continuous", False):
                self._floating.show_info("持续转写进行中", "请先结束监听后再使用选中改写")
            else:
                self._floating.show_busy_transcribing()
            return False

        backend = self._window_input_backend()
        hwnd, app_name = backend.foreground_target()
        selected = (backend.read_selected_text(app_name) or "").strip()
        if not selected:
            if is_terminal_process(app_name):
                self._floating.show_warning(
                    "终端内未读取到无障碍选区",
                    "为防止误发 Ctrl+C 中断程序，终端内不模拟复制键",
                )
            else:
                self._floating.show_warning(
                    "未读取到选中文本",
                    "请先在支持无障碍选区的编辑器中选中文字",
                )
            return False

        api_url = str(self._config.get("llm.api_url", "") or "").strip()
        api_key = str(self._config.get("llm.api_key", "") or "")
        model_name = str(self._config.get("llm.model_name", "") or "").strip()
        if not polish_settings_complete(api_url, api_key, model_name):
            self._floating.show_warning(
                "AI 服务尚未配置完整",
                "请先在「AI 服务」填写接口地址与模型名称",
            )
            return False

        self._active_rewrite = _RewriteContext(
            target_hwnd=int(hwnd or 0),
            target_app=str(app_name or ""),
            selected_text=selected,
            api_url=api_url,
            api_key=api_key,
            model_name=model_name,
        )
        self._locked_trigger_mode = TRIGGER_MODE_HOTKEY
        self._hold_session_id = uuid4().hex
        self._hold_target = (int(hwnd or 0), str(app_name or ""))
        self._current_transcription = ""
        self._hold_paste_sent = False
        self._hold_duration_ms = 0
        self._hold_failed_slices = 0
        self._hold_opened_at = time.monotonic()
        if not self._start_hold_capture():
            self._active_rewrite = None
            return False
        self._hold_in_progress = True
        self._clear_live_transcript()
        self._play_start_cue()
        self._tray.set_recording(True)
        self._tray.set_activity_tooltip("recording")
        try:
            self._floating.show_recording(
                title="指令录音中",
                hint="说出改写指令（如：翻译成英文、精简为三点）· 松开执行",
            )
        except TypeError:
            self._floating.show_recording()
        return True

    def stop_select_and_rewrite(self) -> None:
        if self._meeting_active():
            return
        if not self._recorder.is_recording:
            self._active_rewrite = None
            self._release_unstarted_hold()
            return
        self._sound.play_stop()
        self._tray.set_recording(False)
        self._tray.set_activity_tooltip("recognizing")
        self._floating.end_capture()
        self._recorder.stop()
        self._later(0, self._apply_pending_recognition_settings)

    def cancel_select_and_rewrite(self) -> None:
        was_inflight = self._safe_attr("_inflight_rewrite_target") is not None
        self._active_rewrite = None
        self._inflight_rewrite_target = None
        self._inflight_rewrite_token = 0
        cancel_rw = getattr(self._polisher, "cancel_rewrite", None)
        if callable(cancel_rw):
            cancel_rw()
        if was_inflight:
            pipe = self._output_pipeline()
            pipe.busy = False
            pipe.invalidated_token = pipe.token
            pipe.token += 1
            pipe.stage = OutputStage.IDLE
            pipe.stage_text = ""
            self._tray.set_activity_tooltip(None)
            self._floating.show_cancelled()
            self._later(SEGMENT_PUMP_DELAY_MS, self._pump_segment_queue)
            return
        self._on_recording_cancel()

    def _confirm_rewrite_remote_origin(self, origin: str) -> bool:
        m = self._safe_attr("_modules")
        if m is not None and m.confirm_rewrite_remote_fn is not None:
            return bool(m.confirm_rewrite_remote_fn(origin))
        return confirm(
            self._visible_main_window(),
            "确认发送到远程 AI 服务",
            f"即将把当前选中的文本与语音改写指令发送至远程接口（{origin}）。\n"
            "确认后该地址将记住，后续改写不再重复询问。",
            accept="确认发送",
        )

    def _dispatch_rewrite_instruction(self, ctx: _RewriteContext, instruction: str) -> None:
        pipe = self._output_pipeline()
        pipe.pending_record = None
        pipe.output_pending_record = None
        suffixes = str(self._config.get("llm.proxy_bypass_suffixes", "") or "")
        origin = canonical_remote_origin(ctx.api_url, suffixes)
        if origin:
            confirmed = [
                str(item).strip().lower()
                for item in (self._config.get("llm.rewrite_confirmed_origins", []) or [])
            ]
            if origin.lower() not in confirmed:
                if not self._confirm_rewrite_remote_origin(origin):
                    self._floating.show_info("已取消选中改写", "未向远程服务发送选区内容")
                    self._later(SEGMENT_PUMP_DELAY_MS, self._pump_segment_queue)
                    return
                confirmed.append(origin.lower())
                self._config.set("llm.rewrite_confirmed_origins", confirmed)
                save_now = getattr(self._config, "save_immediate", None)
                if callable(save_now):
                    save_now()

        self._inflight_rewrite_target = (ctx.target_hwnd, ctx.target_app)
        self._inflight_rewrite_selection = ctx.selected_text
        pipe.raw_text = ""
        pipe.stage = OutputStage.POLISH
        pipe.stage_text = ""
        pipe.stage_record = None
        pipe.mark_busy()
        self._inflight_rewrite_token = pipe.token
        self._tray.set_activity_tooltip("polishing")
        try:
            self._floating.show_polishing(instruction, action="改写")
        except TypeError:
            self._floating.show_polishing(instruction)
        self._polisher.rewrite(
            ctx.selected_text,
            instruction,
            ctx.api_url,
            ctx.api_key,
            ctx.model_name,
            proxy_mode=str(self._config.get("llm.proxy_mode", "system") or "system"),
            proxy_bypass_suffixes=suffixes,
        )

    def _on_rewrite_complete(self, rewritten_text: str) -> None:
        target = self._inflight_rewrite_target
        rw_token = int(self._safe_attr("_inflight_rewrite_token", 0) or 0)
        self._inflight_rewrite_target = None
        self._inflight_rewrite_token = 0
        pipe = self._output_pipeline()
        if target is None or (
            rw_token and (rw_token <= pipe.invalidated_token or rw_token != pipe.token)
        ):
            return
        selection = str(self._safe_attr("_inflight_rewrite_selection", "") or "")
        self._inflight_rewrite_selection = ""
        guarded, refusal = validate_rewrite_output(rewritten_text or "", selection)
        if not normalize_asr_output(rewritten_text or "").strip():
            refusal = None
        cleaned = "" if refusal else normalize_asr_output(guarded or "").strip()
        if not cleaned:
            pipe.busy = False
            pipe.stage = OutputStage.IDLE
            pipe.stage_text = ""
            self._tray.set_activity_tooltip(None)
            if refusal:
                log.warning("选中改写结果被拦截：%s", refusal)
                self._floating.show_error(f"AI 未完成改写（{refusal}），原选区未改动")
            else:
                self._floating.show_error("改写结果为空，原选区未改动")
            self._later(SEGMENT_PUMP_DELAY_MS, self._pump_segment_queue)
            return
        hwnd, app_name = target
        current_selection = ""
        try:
            current_selection = str(self._window_input_backend().read_selected_text(app_name) or "").strip()
        except Exception:
            current_selection = ""
        if not selection or current_selection != selection.strip():
            pipe.busy = False
            pipe.stage = OutputStage.IDLE
            pipe.stage_text = ""
            self._tray.set_activity_tooltip(None)
            try:
                pyperclip.copy(cleaned)
            except Exception:
                log.debug("改写结果写入剪贴板失败", exc_info=True)
            self._floating.show_info(
                "选区已变化，未自动替换",
                "改写结果已复制，确认选区后可手动粘贴",
            )
            self._later(SEGMENT_PUMP_DELAY_MS, self._pump_segment_queue)
            return
        pipe.raw_text = ""
        pipe.stage = OutputStage.PASTE
        pipe.stage_text = cleaned
        pipe.stage_record = None
        pipe.mark_busy()
        paste_token = pipe.token
        done_called = False

        def _on_done(result: PasteResult | str) -> None:
            nonlocal done_called
            if done_called or self._safe_attr("_exit_started", False):
                return
            done_called = True
            if paste_token <= pipe.invalidated_token or paste_token != pipe.token:
                return
            pipe.busy = False
            pipe.stage = OutputStage.IDLE
            pipe.stage_text = ""
            self._tray.set_activity_tooltip(None)
            status, app_label, _detail = pipe._unpack_paste_result(result)
            dest = app_label or app_name
            if status in ("sent", "pasted"):
                self._floating.show_success("已改写并替换", f"发送到 {dest}" if dest else "")
            elif status in ("clipboard", "copied"):
                self._floating.show_info("改写结果已复制", "焦点已变化或受限，可按 Ctrl+V 粘贴")
            elif status == "unverified":
                self._floating.show_info(
                    "改写结果已发送 · 未确认",
                    f"焦点已切换，请检查 {dest}" if dest else "焦点已切换，请确认选区是否已替换",
                )
            elif status == "skipped":
                pipe.last_output_text = cleaned
                pipe.last_output_at = time.monotonic()
                self._floating.show_warning(
                    "剪贴板已变化，未自动替换选区",
                    self._rewrite_recovery_hint(),
                )
            else:
                pipe.last_output_text = cleaned
                pipe.last_output_at = time.monotonic()
                self._floating.show_error(
                    f"改写结果未能写入剪贴板，原选区未改动\n{self._rewrite_recovery_hint()}"
                )
            self._later(SEGMENT_PUMP_DELAY_MS, self._pump_segment_queue)

        self._paster.paste_async(
            cleaned,
            _on_done,
            target_hwnd=hwnd,
            target_app=app_name,
        )

    def _on_rewrite_error(self, error_msg: str) -> None:
        target = self._inflight_rewrite_target
        rw_token = int(self._safe_attr("_inflight_rewrite_token", 0) or 0)
        self._inflight_rewrite_target = None
        self._inflight_rewrite_token = 0
        pipe = self._output_pipeline()
        if target is None or (
            rw_token and (rw_token <= pipe.invalidated_token or rw_token != pipe.token)
        ):
            return
        pipe.busy = False
        pipe.stage = OutputStage.IDLE
        pipe.stage_text = ""
        self._tray.set_activity_tooltip(None)
        self._sound.play_error()
        self._floating.show_error(error_msg or "选中改写失败，原选区未改动")
        self._later(SEGMENT_PUMP_DELAY_MS, self._pump_segment_queue)

    def _on_continuous_hotkey_start(self):
        if self._recovery_busy:
            return
        if self._meeting_blocks_hotkey():
            return
        self._apply_pending_recognition_settings()
        if not self._is_continuous_mode():
            return
        if not self._recognizer.is_ready:
            log.warning("持续转写：模型未就绪，无法开始监听")
            self._show_model_not_ready()
            return
        if self._recorder.is_continuous or self._safe_attr("_continuous_start_pending", False):
            log.debug("持续转写：已在监听中，忽略重复快捷键")
            return
        log.info("快捷键触发：开始持续转写")
        self._hold_paste_sent = False
        # A stopped session still draining keeps its own end-of-session speaker
        # reclustering instead of being overwritten by the new session.
        old_sid = self._safe_attr("_current_session_id")
        old_speakers = self._safe_attr("_speakers")
        if (
            old_sid
            and old_speakers is not None
            and old_sid != self._safe_attr("_reclustered_session_id")
            and self._session_has_pending_segments(old_sid)
        ):
            self._draining_dictation_sessions[old_sid] = old_speakers
        self._continuous_user_stopped = False
        self._output_pipeline().keep_unsaved_continuous_text = False
        self._current_session_id = None
        self._current_seq = 0
        # Segments still queued from the previous session keep its speaker numbering.
        self._speakers = self._new_speaker_session()
        self._clear_live_transcript()
        self._publish_open_history_session()
        self._locked_trigger_mode = TRIGGER_MODE_CONTINUOUS
        self._start_continuous_listening()

    def _on_hotkey_tap_too_short(self):
        if self._meeting_active():
            return
        if self._continuous_session_active():
            log.debug("已在持续监听中，忽略快捷键短按提示")
            return

        hotkey = self._continuous_hotkey_label()
        hold_ms = (
            MIN_HOLD_CONTINUOUS_MS
            if self._is_continuous_mode()
            else MIN_HOLD_MS
        )
        hint = f"请按住 {hotkey} 约 {hold_ms / 1000:.2f} 秒以上"
        hotkey_raw = self._config.get("hotkey", "").lower()
        if "ctrl+space" in hotkey_raw.replace(" ", ""):
            hint += "。若与输入法冲突，可在设置中改为 Alt+X 或 Ctrl+Shift+Z"
        log.info("快捷键按过短: %s", hint)

        now = time.monotonic()
        cooldown = 0.0 if not self._hotkey_conflict_warned else SHORT_TAP_TRAY_COOLDOWN_S
        if now - self._short_tap_tray_last_at >= cooldown:
            self._hotkey_conflict_warned = True
            self._short_tap_tray_last_at = now
            self._tray.showMessage(
                "SayInk", hint, QSystemTrayIcon.MessageIcon.Information, 4000
            )
        else:
            # During cooldown, still give a light tray cue so short taps don't feel dead.
            self._tray.flash_attention()

        if not self._is_continuous_mode():
            self._floating.show_error("录音过短\n" + hint.split("。")[0])

    def _stop_continuous_user_session(self):
        """End the whole continuous listen session; in-flight transcription still completes."""
        if self._meeting_active():
            self._end_meeting()
            return
        was_start_pending = bool(self._safe_attr("_continuous_start_pending", False))
        self._continuous_start_pending = False
        if not self._is_continuous_mode() or (not self._recorder.is_continuous and not was_start_pending):
            if not self._pending_segment_count():
                self._floating.dismiss_if_idle()
            return
        self._continuous_user_stopped = True
        log.info("用户停止持续转写会话（进行中的识别会继续完成）")
        if self._recorder.is_continuous or self._recorder.is_recording:
            self._recorder.stop_continuous()
        self._sync_continuous_listening_ui(False)
        self._reset_paster_fallback()
        # Keep _current_session_id/_current_seq for late/queued segments (ADR-0001/0009).
        # Cleared on the next user start in _on_continuous_hotkey_start.
        self._enqueue_history_cleanup()
        self._tray.set_activity_tooltip(None)
        pending = self._pending_segment_count()
        detail = f"正在处理剩余内容（{pending} 段）" if pending else ""
        failed = int(self._safe_attr("_continuous_failed_segments", 0) or 0)
        if failed:
            detail = f"{detail} · 本次有 {failed} 段未识别" if detail else f"本次有 {failed} 段未识别"
        self._floating.show_continuous_stopped(detail)
        self._publish_open_history_session()
        if not pending:
            self._stream_bar_committed = ""
            self._live_inflight = ""
            self._maybe_finish_dictation_speakers()
            self._apply_pending_recognition_settings()
            # Re-checks state: a session restarted within the delay keeps its bar.
            self._later(BAR_REFRESH_AFTER_STOP_MS, self._refresh_continuous_ui_after_output)

    def _reset_paster_fallback(self) -> None:
        reset = getattr(self._safe_attr("_paster"), "reset_fallback_accumulator", None)
        if callable(reset):
            reset()

    def _on_floating_cancel_requested(self) -> None:
        """H-42: Cancel active single-shot dictation or discard the current continuous sentence."""
        if self._meeting_active():
            return
        if self._continuous_session_active():
            # 「放弃本句」 is strictly the sentence still being spoken: earlier
            # sentences already in recognition or on the bar are kept.
            open_q = self._safe_attr("_open_utterance_history_only")
            if open_q:
                open_q.pop()
            discard = getattr(self._recorder, "discard_current_utterance", None)
            if callable(discard):
                discard()
            else:
                seg = getattr(self._recorder, "_segmenter", None)
                if seg is not None and callable(getattr(seg, "reset", None)):
                    seg.reset()
                split = getattr(self._recorder, "_split_segmenters", None)
                if isinstance(split, dict):
                    for sub_seg in split.values():
                        if callable(getattr(sub_seg, "reset", None)):
                            sub_seg.reset()
            self._floating.show_info("已放弃本句", "继续监听下一句")
            self._later(RESULT_TOAST_MS, self._refresh_continuous_ui_after_output)
            return
        if self._recorder.is_recording:
            self._on_recording_cancel()
            return
        if self._is_transcribing or self._segment_queue:
            # Cancel only the latest hold still in recognition; a previous
            # sentence already in polish keeps going to its own window.
            self._cancel_latest_hold_recognition()
            return
        pipe = self._output_pipeline()
        if pipe.busy and pipe.stage is OutputStage.POLISH:
            self._cancel_inflight_polish()

    def _cancel_inflight_polish(self) -> None:
        """Drop the polish that has not been sent. Esc and the bar button share this."""
        pipe = self._output_pipeline()
        self._hold_paste_sent = True
        self._active_rewrite = None
        self._inflight_rewrite_target = None
        self._inflight_rewrite_token = 0
        cancel_rw = getattr(self._polisher, "cancel_rewrite", None)
        if callable(cancel_rw):
            cancel_rw()
        self._polisher.cancel()
        pipe.busy = False
        pipe.invalidated_token = pipe.token
        pipe.token += 1
        pipe.stage = OutputStage.IDLE
        pipe.output_pending_record = None
        self._set_cancellable_processing(False)
        self._clear_live_transcript()
        self._reset_recording_ui_after_abort()
        self._floating.show_cancelled()
        self._later(0, self._apply_pending_recognition_settings)

    def _cancel_latest_hold_recognition(self) -> None:
        """Drop the released hold still being recognized (queue + in-flight slice + its row)."""
        self._hold_paste_sent = True
        self._hold_in_progress = False
        self._active_rewrite = None
        self._clear_queued_audio()
        cancel_current = getattr(self._recognizer, "cancel_current", None)
        if callable(cancel_current):
            cancel_current()
        self._is_transcribing = False
        self._transcribing_segment = None
        self._output_pipeline().pending_record = None
        self._pending_turn_context = None
        self._pending_turn_audio = None
        self._set_cancellable_processing(False)
        self._clear_live_transcript()
        self._reset_recording_ui_after_abort()
        self._floating.show_cancelled()
        self._later(0, self._apply_pending_recognition_settings)
        self._later(SEGMENT_PUMP_DELAY_MS, self._pump_segment_queue)

    def _on_recorder_error(self, error_msg: str):
        if self._safe_attr("_exit_started", False):
            return
        self._recorder_error_seq = int(self._safe_attr("_recorder_error_seq", 0) or 0) + 1
        if self._meeting_active():
            # The meeting stays open. A dictation-style error toast would hide
            # the meeting bar a few seconds later.
            if self._meeting.state is MeetingState.DRAINING:
                log.warning("会议结束过程中采集报错: %s", error_msg)
                return
            if self._recorder.is_continuous or self._recorder.is_recording:
                self._recorder.stop_continuous()
            if self._meeting_user_paused:
                return
            self._meeting_capture_pending = False
            self._capture_open_error = self._meeting_capture_pause_detail(error_msg)
            self._meeting.pause(self._capture_open_error)
            self._sound.play_error()
            self._floating.show_meeting_paused(self._meeting.paused_detail)
            return
        continuous_drop = bool(self._recorder.is_continuous)
        pending_speech = self._buffered_speech_pending()
        if pending_speech:
            self._output_pipeline().capture_lost_notice = CAPTURE_LOST_NOTICE
        if continuous_drop:
            self._continuous_user_stopped = True
            if self._recorder.is_continuous or self._recorder.is_recording:
                self._recorder.stop_continuous()
            self._sync_continuous_listening_ui(False)
            self._enqueue_history_cleanup()
            if not self._pending_segment_count():
                self._maybe_finish_dictation_speakers()
        elif (self._live_committed or "").strip() and not self._is_transcribing and not self._segment_queue:
            self._emit_hold_output_if_ready(continuous=False)
        elif not self._is_transcribing and not self._segment_queue:
            self._hold_in_progress = False
            self._set_cancellable_processing(False)
        self._sync_continuous_listening_ui(False)
        self._tray.set_recording(False)
        self._tray.set_activity_tooltip(None)
        self._sound.play_error()
        if not pending_speech:
            self._floating.show_error(self._friendly_error(error_msg))
            self._arm_toast_guard(5000)

    def _buffered_speech_pending(self) -> bool:
        if self._safe_attr("_hold_paste_sent", False) and not self._continuous_session_active():
            return bool(self._safe_attr("_segment_queue")) or bool(self._safe_attr("_is_transcribing", False))
        return bool(
            self._safe_attr("_segment_queue")
            or self._safe_attr("_is_transcribing", False)
            or (self._safe_attr("_live_committed", "") or "").strip()
        )

    def _on_recorder_warning(self, warning_msg: str):
        if self._safe_attr("_exit_started", False):
            return
        log.warning("%s", warning_msg)
        if "输入溢出" in str(warning_msg or "") and self._meeting_active():
            meeting = self._safe_attr("_meeting")
            record_fn = getattr(meeting, "record_asr_failure", None)
            if callable(record_fn):
                try:
                    record_fn(reason="audio_overflow", notify=False)
                except TypeError:
                    record_fn(reason="audio_overflow")
        self._floating.show_warning("音频采集受限", warning_msg)
        self._tray.showMessage(
            "SayInk",
            warning_msg,
            QSystemTrayIcon.MessageIcon.Warning,
            10000,
        )
        self._pause_if_backlog_too_long()

    def _on_recorder_lane_levels(self, mic_level: float, sys_level: float) -> None:
        if self._safe_attr("_exit_started", False) or not self._meeting_active():
            return
        if float(sys_level) >= 0.002:
            self._pending_system_silent_warning = ""
        main = self._safe_attr("_main")
        panel = getattr(main, "meeting_panel", None) if main is not None else None
        setter = getattr(panel, "set_lane_levels", None)
        if callable(setter):
            setter(float(mic_level), float(sys_level))

    def _on_recorder_system_silent_warning(self, message: str) -> None:
        if self._safe_attr("_exit_started", False):
            return
        text = str(message or "").strip()
        if not text:
            return
        log.info("电脑声静音提醒: %s", text)
        if self._meeting_active():
            self._pending_system_silent_warning = text
            main = self._safe_attr("_main")
            panel = getattr(main, "meeting_panel", None) if main is not None else None
            shower = getattr(panel, "show_system_silent_warning", None)
            if callable(shower):
                shower(text)
            if main is None or not main.isVisible():
                self._floating.show_info("未检测到远端声音", text)
                self._later(BAR_REFRESH_AFTER_STOP_MS, self._refresh_meeting_bar)
        else:
            self._floating.show_info("未检测到播放声音", text)

    def _start_continuous_listening(self):
        if self._recovery_busy:
            return
        if self._safe_attr("_exit_started", False):
            return
        if not self._is_continuous_mode():
            return
        if not self._recognizer.is_ready:
            return
        if self._recorder.is_continuous or self._safe_attr("_continuous_start_pending", False):
            return
        if not self._ensure_history_output_ready():
            return
        self._locked_trigger_mode = TRIGGER_MODE_CONTINUOUS
        self._continuous_start_pending = True
        open_q = self._safe_attr("_open_utterance_history_only")
        if open_q is not None:
            open_q.clear()
        self._continuous_failed_segments = 0
        pipe = self._output_pipeline()
        pipe.continuous_destination_override = None
        pipe.capture_lost_notice = ""
        self._reset_paster_fallback()
        log.info("开启持续转写（来源: %s）", self._recorder.input_source_display)
        start_source = self._config.get("audio.input_source", INPUT_SOURCE_MICROPHONE)
        # Neutral until the device is actually open: no start cue, no 「正在听」 yet.
        try:
            self._floating.show_recording(title="准备监听…", hint="正在打开音频设备")
        except TypeError:
            self._floating.show_recording()

        def _begin():
            was_pending = bool(self._safe_attr("_continuous_start_pending", False))
            self._continuous_start_pending = False
            if (
                not was_pending
                or self._safe_attr("_exit_started", False)
                or self._meeting_active()
                or self._continuous_user_stopped
            ):
                log.info("持续监听延迟启动前会话已停止或切入会议，放弃打开设备")
                return
            if not self._recognizer.is_ready or self._recognizer.is_loading:
                log.warning("延迟开启持续监听时模型仍未就绪，已取消")
                self._tray.set_activity_tooltip(None)
                self._show_model_not_ready()
                return
            errors_before = int(self._safe_attr("_recorder_error_seq", 0) or 0)
            self._recorder.start_continuous()
            if not self._recorder.is_continuous:
                log.warning("持续监听启动失败")
                self._tray.set_activity_tooltip(None)
                if int(self._safe_attr("_recorder_error_seq", 0) or 0) == errors_before:
                    # The recorder said nothing; otherwise its specific reason stays on screen.
                    self._floating.show_error("无法开启持续监听\n请检查音频设备设置")
                return
            self._play_start_cue(start_source)
            self._sync_continuous_listening_ui(True)
            self._tray.set_activity_tooltip("listening")
            self._floating.show_listening(self._listening_target(""))
            if (
                self._config.get("audio.input_source") == "system"
                and self._recorder.is_continuous
            ):
                self._tray.showMessage(
                    "SayInk",
                    "正在采集系统播放声。请确认视频/会议声音走 Windows 默认扬声器（与环回设备一致）。",
                    QSystemTrayIcon.MessageIcon.Information,
                    5000,
                )

        self._later(CONTINUOUS_START_DELAY_MS, _begin)

    def _stop_continuous_listening(self):
        self._continuous_start_pending = False
        if self._recorder.is_continuous or self._recorder.is_recording:
            self._recorder.stop_continuous()
        self._sync_continuous_listening_ui(False)
        self._tray.set_activity_tooltip(None)
        self._floating.dismiss_if_idle()

    def _hold_audio_until_ready(
        self,
        audio: np.ndarray,
        route: str = "",
        *,
        front: bool,
        context: _SegmentContext | None = None,
    ) -> None:
        """Keep captured audio until the model can transcribe it."""
        self._enqueue_audio(audio, route, front=front, context=context)
        if self._recognizer.is_loading:
            log.debug("模型加载中，语音段已排队（队列 %d）", len(self._segment_queue))
            coord = self._reload_coordinator()
            coord.cold_boot_load_quiet = False
            coord.user_awaited_model_ready = True
            self._floating.show_model_loading(
                "模型载入中，已录制的语音将排队等待识别…"
            )
            return
        log.warning("模型未就绪，语音段已保留（队列 %d）", len(self._segment_queue))
        self._show_model_not_ready()

    def _segment_route_from_recorder(self) -> str:
        consume = getattr(self._recorder, "consume_segment_route", None)
        if not callable(consume):
            return ""
        route = consume()
        return route if isinstance(route, str) else ""

    def _enqueue_audio(
        self,
        audio: np.ndarray,
        route: str = "",
        *,
        front: bool = False,
        context: _SegmentContext | None = None,
    ) -> None:
        if self._safe_attr("_exit_started", False):
            return
        segment = _QueuedSegment(audio=audio, route=route, context=context)
        # Only opt-in recording sessions may spill audio onto disk. Existing
        # queued items keep their own identity and original sample count.
        if (getattr(self._recorder, "recovery_available", False) is True
                and self._queued_audio_seconds() >= 120):
            from sayink.audio_recovery import store_pending
            from pathlib import Path
            try:
                pending_dir = getattr(self._recorder, "recovery_pending_dir", None)
                if not isinstance(pending_dir, Path):
                    pending_dir = self._config.config_dir / "audio-recovery" / "pending"
                segment.audio = store_pending(pending_dir, audio)
            except OSError as exc:
                log.warning("排队录音无法写入磁盘: %s", exc)
                self._tray.showMessage("SayInk", str(exc), QSystemTrayIcon.MessageIcon.Warning, 8000)
        if front:
            self._segment_queue.insert(0, segment)
            return
        self._segment_queue.append(segment)
        self._pause_if_backlog_too_long()

    def _pop_queued_audio(self) -> tuple[np.ndarray, str, _SegmentContext | None]:
        from sayink.audio_recovery import StoredAudio
        segment = self._segment_queue[0]
        audio = segment.load_audio()
        self._segment_queue.pop(0)
        if isinstance(segment.audio, StoredAudio):
            segment.audio.delete()
        return audio, segment.route, segment.context

    def _clear_queued_audio(self) -> None:
        from sayink.audio_recovery import StoredAudio
        if self._prefetch_segment is not None:
            self._prefetch_segment = None
            self._recognizer.cancel_current()
        for segment in self._segment_queue:
            if isinstance(segment.audio, StoredAudio):
                segment.audio.delete()
        self._segment_queue.clear()

    def _queued_audio(self) -> list[np.ndarray]:
        """Audio arrays waiting in the queue, oldest first (tests and logging)."""
        return [segment.load_audio() for segment in self._segment_queue]

    def _queued_audio_seconds(self) -> float:
        return sum(int(segment.audio.size) for segment in self._segment_queue) / TARGET_SAMPLE_RATE

    def _pause_if_backlog_too_long(self) -> None:
        if (getattr(self._recorder, "recovery_available", False) is True
                and sum(item.audio.size for item in self._segment_queue
                        if isinstance(item.audio, np.ndarray)) <= 135 * TARGET_SAMPLE_RATE):
            return
        if self._meeting_active() and self._meeting_user_paused:
            return
        if not self._continuous_session_active():
            return
        if self._queued_audio_seconds() <= MAX_BACKLOG_AUDIO_SECONDS:
            return
        log.warning(
            "识别积压 %d 段（约 %.0f 秒），暂停持续监听",
            len(self._segment_queue), self._queued_audio_seconds(),
        )
        if self._meeting_active():
            # Capture pauses, the meeting does not end; it resumes once the
            # backlog has drained (see _pump_segment_queue).
            self._recorder.stop_continuous()
            self._meeting.pause("识别跟不上，已暂停采集 · 处理完会自动继续")
            self._meeting_capture_pending = True
            self._floating.show_meeting_paused(self._meeting.paused_detail)
            self._tray.showMessage(
                "SayInk",
                "识别跟不上说话速度，会议采集已暂停；已录下的内容会继续处理，处理完自动继续。",
                QSystemTrayIcon.MessageIcon.Warning,
                8000,
            )
            return
        self._stop_continuous_user_session()
        pending = self._pending_segment_count()
        self._floating.show_continuous_stopped(
            f"识别跟不上，已暂停监听 · 剩余 {pending} 段处理中"
        )
        self._tray.showMessage(
            "SayInk",
            "识别或润色跟不上说话速度，已暂停监听。已录下的内容会继续处理，"
            "处理完后可再次按快捷键开始。",
            QSystemTrayIcon.MessageIcon.Warning,
            8000,
        )

    def _capture_segment_context(self) -> _SegmentContext | None:
        if not self._is_continuous_mode():
            session_id = self._safe_attr("_hold_session_id") or uuid4().hex
            target = (int(self._hold_target[0] or 0), str(self._hold_target[1] or ""))
            utterance = self._safe_attr("_hold_utterance")
            if not isinstance(utterance, UtteranceContext) or utterance.session_id != session_id:
                utterance = self._build_utterance(
                    session_id=session_id,
                    trigger_mode=TRIGGER_MODE_HOTKEY,
                    target=target,
                    snapshot=None,
                )
            return _SegmentContext(
                session_id=session_id,
                seq=0,
                source=self._history_source(),
                speakers=self._speakers,
                trigger_mode=TRIGGER_MODE_HOTKEY,
                model=self._dictation_model_id(),
                target_hwnd=target[0],
                target_app=target[1],
                utterance=utterance,
            )
        if self._current_session_id is None:
            self._current_session_id = uuid4().hex
        context = _SegmentContext(
            session_id=self._current_session_id,
            seq=self._current_seq,
            source=self._history_source(),
            speakers=self._speakers,
        )
        hwnd, app_name, snapshot = self._segment_target_details_from_recorder()
        context.target_hwnd, context.target_app = hwnd, app_name
        if self._meeting_active() and self._meeting.current_id == self._current_session_id:
            context.trigger_mode = TRIGGER_MODE_MEETING
            context.model = self._meeting.capabilities.model_id
            # SpeakerEmbedder instances are callables (audio → vector).
            context.embed = self._meeting.embedder
        else:
            context.embed = self._speaker_embedder()
            context.model = self._dictation_model_id()
            open_q = self._safe_attr("_open_utterance_history_only")
            seg_history_only = open_q.popleft() if open_q else None
            context.utterance = self._build_utterance(
                session_id=self._current_session_id,
                trigger_mode=TRIGGER_MODE_CONTINUOUS,
                target=(hwnd, app_name),
                snapshot=snapshot,
                history_only=seg_history_only,
            )
        self._current_seq += 1
        self._publish_open_history_session()
        return context

    def _segment_target_details_from_recorder(self) -> tuple[int, str, object]:
        """Per-segment ``(hwnd, app, PasteTargetSnapshot)`` captured when its speech opened."""
        details = getattr(self._recorder, "pop_open_target_details", None)
        if callable(details):
            value = details()
            if isinstance(value, tuple) and len(value) == 3:
                return int(value[0] or 0), str(value[1] or ""), value[2]
        hwnd, app_name = self._segment_target_from_recorder()
        return hwnd, app_name, None

    def _ensure_history_output_ready(self) -> bool:
        return self._output_pipeline().ensure_history_output_ready()

    def _ask_history_output_conflict(self, *, listening: bool = False) -> str:
        if self._safe_attr("_conflict_dialog_open", False):
            return "cancel"
        # Stop capturing before the modal opens: nothing spoken to the dialog
        # may be recorded, and the stopped tail is flushed into the queue.
        paused_capture = bool(listening and getattr(self._recorder, "is_continuous", False))
        if paused_capture:
            self._recorder.stop_continuous()
            self._sync_continuous_listening_ui(False)
        choice = self._run_history_output_conflict_dialog(listening=listening)
        if paused_capture:
            if choice == "cancel":
                self._continuous_user_stopped = True
            elif not self._safe_attr("_exit_started", False):
                self._later(0, self._resume_continuous_after_conflict)
        return choice

    def _resume_continuous_after_conflict(self) -> None:
        if self._safe_attr("_exit_started", False) or self._meeting_active():
            return
        if self._recorder.is_continuous or self._continuous_user_stopped:
            return
        self._start_continuous_listening()

    def _run_history_output_conflict_dialog(self, *, listening: bool = False) -> str:
        from PyQt6.QtWidgets import QWidget

        self._conflict_dialog_open = True
        hotkey_mgr = self._safe_attr("_hotkey_mgr")
        pause = getattr(hotkey_mgr, "pause", None)
        resume = getattr(hotkey_mgr, "resume", None)
        if callable(pause):
            pause()
        try:
            main = self._safe_attr("_main")
            parent = main if isinstance(main, QWidget) and main.isVisible() else None
            box = QMessageBox(parent)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("结果没有去处")
            if listening:
                box.setText("正在录音，但历史已关闭，这句话只会进历史，所以现在没有去处。")
                box.setInformativeText(
                    "监听已暂停。可以开启历史，或只把当前模式改为输入光标（之后继续监听）。"
                    "取消会把本次已识别出的全部文字按顺序复制出来并停止。"
                )
            else:
                box.setText("历史已关闭，当前结果只会进历史，所以不会开始录音。")
                box.setInformativeText("可以开启历史，或只把当前模式改为输入光标。")
            enable = box.addButton("开启历史", QMessageBox.ButtonRole.AcceptRole)
            paste = box.addButton("改为输入光标", QMessageBox.ButtonRole.ActionRole)
            cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            enable.setAccessibleName("开启历史")
            paste.setAccessibleName("改为输入光标")
            cancel.setAccessibleName("取消")
            box.setDefaultButton(enable)
            try:
                box.exec()
                clicked = box.clickedButton()
                if clicked is enable:
                    return "history"
                if clicked is paste:
                    return "paste"
                return "cancel"
            finally:
                retire_modal_dialog(box)
        finally:
            self._conflict_dialog_open = False
            if callable(resume) and not self._safe_attr("_exit_started", False):
                settings = self._settings_widget()
                capturing = (
                    bool(getattr(settings, "is_capturing_hotkey", lambda: False)())
                    if settings is not None
                    else False
                )
                if not capturing:
                    resume()

    def _read_paste_target(self) -> tuple[int, str]:
        """Foreground window at the moment a single-shot hold is accepted.

        The per-utterance ``PasteTargetSnapshot`` is captured separately; this
        never writes the process-global remembered snapshot.
        """
        from sayink.text_paster import (
            TextPaster,
            get_foreground_process_name,
            get_foreground_window_info,
        )

        info = get_foreground_window_info()
        hwnd = int(info[0] or 0)
        name = ""
        if hwnd:
            try:
                name = get_foreground_process_name(remember_target=False)
            except TypeError:
                name = get_foreground_process_name()
        # H-12: Only zero SayInk's own windows here. Elevated target HWNDs stay
        # preserved so TextPaster can report detail="elevated" with actionable feedback.
        if hwnd and TextPaster.is_own_window(info):
            hwnd = 0
        return hwnd, name

    def _segment_target_from_recorder(self) -> tuple[int, str]:
        consume = getattr(self._recorder, "consume_segment_target", None)
        if not callable(consume):
            return 0, ""
        value = consume()
        if isinstance(value, tuple) and len(value) == 2:
            return int(value[0] or 0), str(value[1] or "")
        return 0, ""

    def _listening_target(self, name: str) -> str:
        """What the bar names after 「正在听」; never a window that gets no paste."""
        if _ConfigRules.history_only_for_capture(
            self._config, self._history_source(), trigger_mode=TRIGGER_MODE_CONTINUOUS,
        ):
            return "仅保存到历史"
        return name

    def _on_utterance_opened(self, hwnd: int, name: str) -> None:
        if self._meeting_active() or not self._is_continuous_mode():
            return
        hist_only = self._frozen_history_only(TRIGGER_MODE_CONTINUOUS)
        open_q = self._safe_attr("_open_utterance_history_only")
        if open_q is not None and hist_only is not None:
            open_q.append(hist_only)
        show = getattr(self._floating, "show_listening", None)
        if callable(show):
            show(target_app="仅保存到历史" if hist_only else str(name or ""))

    # ── Speaker numbering (shared with meetings) ──────

    def _speaker_embedder(self) -> SpeakerEmbedder:
        """CAM++ when downloaded and enabled by mode/source policy, else the mel
        summary; built once and dropped when the policy or aux models change."""
        shared = RecognitionSettings.from_config(self._config)
        policy_key = shared.speaker_key
        embedder = self._embedder
        if embedder is None or self._safe_attr("_embedder_policy_key") != policy_key:
            enabled = shared.speaker_model_enabled
            activity_enabled = shared.speaker_activity_enabled
            speaker_path = self._aux_model_path(AUX_MODEL_SPEAKER) if enabled else None
            activity_path = self._aux_model_path(AUX_MODEL_SPEAKER_ACTIVITY) if activity_enabled else None
            embedder = make_embedder(
                speaker_path,
                enabled=enabled,
                activity_enabled=activity_enabled,
                activity_path=activity_path,
            )
            self._embedder = embedder
            self._embedder_policy_key = policy_key
            self._reload_coordinator().applied_speaker_aux = (speaker_path, activity_path)
        return embedder

    def _new_speaker_session(self) -> MeetingSpeakerSession:
        return MeetingSpeakerSession.for_embedder(self._speaker_embedder())

    def _session_has_pending_segments(self, session_id: str) -> bool:
        if not session_id:
            return False
        for seg in self._safe_attr("_segment_queue") or ():
            if seg.context is not None and seg.context.session_id == session_id:
                return True
        pipe = self.__dict__.get("_output_pipe")
        if pipe is not None:
            for rec in (pipe.pending_record, pipe.output_pending_record, pipe.stage_record):
                if rec is not None and getattr(rec, "session_id", "") == session_id:
                    return True
        return False

    def _finish_dictation_speakers_for(
        self,
        session_id: str | None,
        speakers: SpeakerSession | None,
    ) -> None:
        if not session_id or speakers is None or session_id == self._reclustered_session_id:
            return
        if self._meeting_active() and self._meeting.current_id == session_id:
            return
        self._reclustered_session_id = session_id
        turns = [t for t in (getattr(speakers, "turns", None) or []) if getattr(t, "key", -1) >= 0]
        if turns:
            assignments = bounded_final_assignments(
                speakers, self._speaker_embedder().cluster_threshold
            )
            changed = {seq: sid for seq, sid in assignments.items() if seq >= 0}
            if changed:
                log.info("持续转写 %s 说话人重新归属 %d 段", session_id[:8], len(changed))
                self._history.relabel_session_segments(session_id, changed)
            return
        if speakers.speaker_count < 2:
            return
        mapping = recluster(speakers.history, threshold=self._speaker_embedder().recluster_threshold)
        if mapping and any(old != new for old, new in mapping.items()):
            log.info("持续转写 %s 说话人重聚类: %s", session_id[:8], mapping)
            self._history.relabel_session_speakers(session_id, mapping)

    def _finish_dictation_speakers(self) -> None:
        """A continuous session has fully drained: re-cluster its speakers the
        way a meeting does and renumber the rows already in history."""
        self._finish_dictation_speakers_for(self._current_session_id, self._speakers)

    def _maybe_finish_dictation_speakers(self) -> None:
        self._publish_open_history_session()
        draining = self._safe_attr("_draining_dictation_sessions")
        if draining:
            for sid, spk in list(draining.items()):
                if not self._session_has_pending_segments(sid):
                    draining.pop(sid, None)
                    self._finish_dictation_speakers_for(sid, spk)
        if not self._continuous_user_stopped or self._recorder.is_continuous:
            return
        if self._pending_segment_count() > 0 or self._is_transcribing:
            return
        self._stream_bar_committed = ""
        self._live_inflight = ""
        self._finish_dictation_speakers()

    def _segment_route_reliable_from_recorder(self) -> bool:
        consume = getattr(self._recorder, "consume_segment_route_reliable", None)
        if not callable(consume):
            return False
        return bool(consume())

    def _segment_captured_at_from_recorder(self) -> int:
        consume = getattr(self._recorder, "consume_segment_captured_at", None)
        if not callable(consume):
            return 0
        value = consume()
        return int(value) if isinstance(value, (int, float)) else 0

    def _on_segment_ready(self, audio: np.ndarray):
        route = self._segment_route_from_recorder()
        route_reliable = self._segment_route_reliable_from_recorder()
        captured_at = self._segment_captured_at_from_recorder()
        # SpeechSegmenter has already rejected independent short noises. A
        # legitimate continuation after its time limit may be shorter than
        # 100 ms; imposing another duration gate here would drop that tail.
        if audio.size == 0:
            if not self._is_continuous_mode():
                # The recorder counts this flush as delivered and sends no
                # recording_finished; finish the hold once stop() has returned.
                self._later(0, self._finish_hold_after_dropped_segment)
            return
        context = self._capture_segment_context()
        if context is not None:
            context.captured_at = captured_at
            context.route_reliable = route_reliable
        if not self._recognizer.is_ready:
            self._hold_audio_until_ready(audio, route, front=False, context=context)
            return
        if self._pipeline_busy() or self._segment_queue:
            self._enqueue_audio(audio, route, context=context)
            log.debug("转写排队，队列长度 %d", len(self._segment_queue))
            self._schedule_queue_pump()
            return
        self._begin_transcription(audio, route=route, context=context)

    def _finish_hold_after_dropped_segment(self) -> None:
        """A hold whose last flushed slice was too short to recognise still
        has to paste what the earlier slices produced (or say it heard nothing)."""
        if self._is_continuous_mode() or self._hold_paste_sent or self._recorder.is_recording:
            return
        if self._emit_hold_output_if_ready():
            return
        if self._is_transcribing or self._segment_queue:
            return  # an earlier slice is still being recognised; its result finishes the hold
        if not self._live_committed.strip():
            self._hold_in_progress = False
            self._reset_recording_ui_after_abort()
            self._floating.show_error(self._friendly_error("未识别"))

    def _schedule_queue_pump(self) -> None:
        # Output may still be busy: the pump can use that time to prefetch.
        # Never schedule another native decode while one already owns ASR.
        if not self._is_transcribing and self._prefetch_segment is None:
            self._later(SEGMENT_PUMP_DELAY_MS, self._pump_segment_queue)

    # ── Recognition ───────────────────────────────────

    def _on_recording_finished(self, full_audio: np.ndarray):
        if self._safe_attr("_exit_started", False):
            return
        if full_audio.size < MIN_AUDIO_SAMPLES:
            if self._emit_hold_output_if_ready():
                return
            if (
                not self._is_continuous_mode()
                and (self._is_transcribing or self._segment_queue or self._live_committed.strip())
            ):
                return
            held_sec = time.monotonic() - self._hold_opened_at if self._hold_opened_at else 0.0
            self._hold_opened_at = 0.0
            self._hold_in_progress = False
            self._reset_recording_ui_after_abort()
            capture = getattr(self._recorder, "last_hold_capture", None)
            if isinstance(capture, HoldCaptureStats):
                if capture.first_block_ms is None:
                    reason = "未采到音频"
                elif capture.captured_ms < MIN_AUDIO_SAMPLES * 1000 // TARGET_SAMPLE_RATE:
                    reason = "录音过短"
                else:
                    reason = "未识别"
            else:
                reason = "未识别" if held_sec >= HOLD_NO_SPEECH_SEC else "录音过短"
            self._active_rewrite = None
            log.warning("单次转写未输出: %s", "未检测到语音" if reason == "未识别" else reason)
            if not self._output_pipeline().busy:
                self._floating.show_error(self._friendly_error(reason))
            return
        context = self._capture_segment_context()
        if self._pipeline_busy() or self._segment_queue:
            self._enqueue_audio(full_audio, context=context)
            self._schedule_queue_pump()
            return
        self._begin_transcription(full_audio, context=context)

    def _continuous_diarization_unused(self, context: _SegmentContext | None) -> bool:
        """True only when continuous dictation neither stores nor displays speaker IDs."""
        if context is None or context.trigger_mode != TRIGGER_MODE_CONTINUOUS:
            return False
        if bool(self._config.get("history.enabled", True)):
            return False
        return not _ConfigRules.history_only_for_capture(
            self._config, context.source, trigger_mode=TRIGGER_MODE_CONTINUOUS,
        )

    def _turn_detector_route(self, context: _SegmentContext, route: str) -> str:
        if context.source == "mixed" and not context.route_reliable:
            return "mixed"
        return f"{context.source}:{route}"

    def _begin_transcription(
        self,
        audio: np.ndarray,
        route: str = "",
        context: _SegmentContext | None = None,
        recognized_turns: list | None = None,
    ):
        if not self._recognizer.is_ready:
            self._hold_audio_until_ready(audio, route, front=True, context=context)
            # Turn analysis may already have set this. Leaving it set blocks
            # `_on_stt_ready` from ever draining the queue.
            self._is_transcribing = False
            return
        if context is None:
            context = self._capture_segment_context()
        pending_rec = self._build_pending_history_record(audio, context)
        self._output_pipeline().pending_record = pending_rec
        skip_diarization = self._continuous_diarization_unused(context)
        analyze_turns = (
            not skip_diarization
            and context is not None
            and context.trigger_mode in (TRIGGER_MODE_CONTINUOUS, TRIGGER_MODE_MEETING)
            and context.recognized_text is None
            and getattr(context.embed, "supports_turn_detection", False) is True
        )
        self._pending_turn_context = context if analyze_turns else None
        self._pending_turn_audio = audio if analyze_turns else None
        labeled = (
            (0, route, "")
            if (analyze_turns or skip_diarization)
            else self._label_speaker(audio, route, context)
        )
        if len(labeled) == 2:
            speaker_id, speaker_route = labeled
            speaker_review = ""
        else:
            speaker_id, speaker_route, speaker_review = labeled
        pending_rec.speaker_id = speaker_id
        pending_rec.speaker_route = speaker_route
        pending_rec.speaker_review = speaker_review
        if not self._is_continuous_mode():
            self._hold_duration_ms += pending_rec.duration_ms
        self._is_transcribing = True
        self._transcribing_segment = _QueuedSegment(audio=audio, route=route, context=context)
        self._segment_started_at = time.monotonic()
        if context is not None and context.trigger_mode == TRIGGER_MODE_MEETING:
            log.info("会议段 %s 开始%s，排队 %d 项", context.seq,
                     "整理识别结果" if context.recognized_text is not None else "识别语音", len(self._segment_queue))
        self._tray.set_activity_tooltip("recognizing")
        if self._continuous_user_stopped:
            self._floating.show_continuous_stopped("正在处理剩余内容 · 正在识别")
        elif not self._toast_guard_active():
            self._floating.show_recognizing()
        if recognized_turns is not None:
            self._on_speaker_turn_result(recognized_turns)
        elif context is not None and context.recognized_text is not None:
            self._on_final_result(context.recognized_text)
        elif analyze_turns:
            analyzer = SpeakerTurnDetector(
                context.embed,
                context=getattr(context.speakers, "turn_context", None),
                start_ms=context.captured_at,
                route=self._turn_detector_route(context, route),
            )
            if should_apply_overlap_review(context.trigger_mode):
                analyzer = meeting_overlap_analyzer(
                    analyzer, getattr(context.embed, "activity_guard", None),
                )
            self._recognizer.transcribe_final(audio, retry_empty=True, turn_analyzer=analyzer)
        else:
            # All three modes use the same bounded empty-result retry. Hold
            # output still waits for release and all captured pieces to finish.
            self._recognizer.transcribe_final(audio, retry_empty=True)

    def _on_speaker_turn_result(self, turns) -> None:
        """Insert recognized turns ahead of later captures, preserving their order.

        Only unsaved queue contexts move. Already persisted transcript sequences
        and manual edits remain stable. Normal output handles each turn once.
        """
        context = self._pending_turn_context
        audio = self._pending_turn_audio
        if self._safe_attr("_exit_started", False) or context is None or audio is None or not turns:
            if not self._safe_attr("_exit_started", False):
                self._is_transcribing = False
                self._pump_segment_queue()
            return
        if context.trigger_mode == TRIGGER_MODE_MEETING:
            if not self._meeting_active() or self._meeting.current_id != context.session_id:
                self._is_transcribing = False
                self._pump_segment_queue()
                return
        elif context.trigger_mode != TRIGGER_MODE_CONTINUOUS:
            return
        if context.trigger_mode == TRIGGER_MODE_MEETING:
            log.info("会议段 %s 分段和识别完成，用时 %.0fms，输出 %d 段", context.seq,
                     (time.monotonic() - self._safe_attr("_segment_started_at", time.monotonic())) * 1000, len(turns))
        # Continuous dictation can already have restarted while this older
        # capture finishes. Its frozen context retains the original session
        # and matcher; only its own unsaved queue entries are renumbered.
        self._pending_turn_context = None
        self._pending_turn_audio = None
        extra = len(turns) - 1
        if extra:
            for queued in self._segment_queue:
                if (queued.context is not None and queued.context.session_id == context.session_id
                        and queued.context.seq > context.seq):
                    queued.context.seq += extra
            if self._current_session_id == context.session_id:
                self._current_seq += extra
        prepared = []
        pending_rec = self._output_pipeline().pending_record
        default_route = pending_rec.speaker_route if pending_rec is not None else ""
        infer_turn_route = len(turns) > 1 and context.source == "mixed" and not context.route_reliable
        slice_dominant_route = (
            getattr(_vad_mod, "slice_dominant_route", None) if infer_turn_route else None
        )
        if infer_turn_route:
            # A dominant lane for the whole chunk does not identify each
            # individual turn; resolve each sub-slice from per-block lane
            # energy when available, else leave route empty.
            default_route = ""
        for index, turn in enumerate(turns):
            turn_route = default_route
            if callable(slice_dominant_route):
                try:
                    candidate_route = slice_dominant_route(audio, int(turn.start), int(turn.stop))
                except Exception:
                    candidate_route = ""
                if candidate_route in ("mic", "system"):
                    turn_route = candidate_route
            turn_context = replace(
                context, seq=context.seq + index,
                captured_at=context.captured_at + turn.start * 1000 // TARGET_SAMPLE_RATE if context.captured_at else 0,
                recognized_text=turn.text, speaker_vector=turn.embedding,
                speaker_learnable=turn.learnable,
                speaker_review=str(getattr(turn, "review", "") or ""),
            )
            prepared.append(_QueuedSegment(audio[turn.start:turn.stop], turn_route, turn_context))
        self._segment_queue[0:0] = prepared[1:]
        first = prepared[0]
        self._begin_transcription(first.audio, route=first.route, context=first.context)

    def _history_source(self) -> str:
        return {
            INPUT_SOURCE_MICROPHONE: "mic",
            INPUT_SOURCE_SYSTEM: "system",
            INPUT_SOURCE_MIXED: "mixed",
        }.get(getattr(self._recorder, "input_source", INPUT_SOURCE_MICROPHONE), "mic")

    def _build_pending_history_record(
        self,
        audio: np.ndarray,
        context: _SegmentContext | None = None,
    ) -> _PendingHistoryRecord:
        captured_at = 0
        if context is not None:
            trigger_mode = context.trigger_mode or TRIGGER_MODE_CONTINUOUS
            session_id, seq, source = context.session_id, context.seq, context.source
            captured_at = context.captured_at
        else:
            trigger_mode = TRIGGER_MODE_HOTKEY
            session_id, seq, source = uuid4().hex, 0, self._history_source()

        model = (context.model if context is not None else "") or self._dictation_model_id()
        if context is not None:
            target_hwnd = int(context.target_hwnd or 0)
            target_app = context.target_app or ""
        elif not self._is_continuous_mode():
            target_hwnd, target_app = self._hold_target
        else:
            target_hwnd, target_app = 0, ""
        return _PendingHistoryRecord(
            session_id=session_id,
            seq=seq,
            raw_text="",
            polished_text="",
            source=source,
            duration_ms=int(len(audio) / TARGET_SAMPLE_RATE * 1000),
            trigger_mode=trigger_mode,
            model=model,
            captured_at=captured_at,
            target_hwnd=int(target_hwnd or 0),
            target_app=str(target_app or ""),
            utterance=getattr(context, "utterance", None) if context is not None else None,
        )

    def _clear_live_transcript(self) -> None:
        self._live_committed = ""
        self._live_raw_committed = ""
        self._stream_bar_committed = ""
        self._live_inflight = ""
        self._floating.clear_live_transcript()

    def _show_live_transcript(self) -> None:
        committed = (
            self._safe_attr("_stream_bar_committed", "")
            if self._is_continuous_mode()
            else self._safe_attr("_live_committed", "")
        )
        parts = [committed, self._safe_attr("_live_inflight", "")]
        text = join_segment_texts(parts)
        if text:
            self._floating.show_live_transcript(text)

    def _on_partial_result(self, text: str) -> None:
        if self._safe_attr("_exit_started", False):
            return
        piece = (text or "").strip()
        if not piece:
            return
        self._live_inflight = piece
        self._show_live_transcript()

    def _commit_live_transcript(
        self, text: str, *, raw_text: str | None = None, continuous: bool | None = None
    ) -> None:
        piece = (text or "").strip()
        if not piece:
            return
        if continuous is None:
            continuous = self._is_continuous_mode()
        if continuous:
            prev = self._safe_attr("_stream_bar_committed", "")
            joined = join_segment_texts([prev, piece]) if prev else piece
            if len(joined) > STREAM_BAR_MAX_CHARS:
                joined = joined[-STREAM_BAR_MAX_CHARS:].lstrip()
            self._stream_bar_committed = joined
        else:
            if self._live_committed:
                self._live_committed = join_segment_texts([self._live_committed, piece])
            else:
                self._live_committed = piece
            self._live_raw_committed = join_segment_texts([
                self._live_raw_committed, piece if raw_text is None else raw_text,
            ])
        self._live_inflight = ""
        self._show_live_transcript()

    def _defer_hold_output(self, continuous: bool | None = None) -> bool:
        """Hold-to-talk keeps slices on the bar and pastes once the key is up."""
        if continuous is None:
            continuous = self._is_continuous_mode()
        if continuous or self._hold_paste_sent:
            return False
        return bool(self._recorder.is_recording or self._segment_queue)

    def _emit_hold_output_if_ready(self, continuous: bool | None = None) -> bool:
        """Paste the whole hold utterance once nothing is left to recognize."""
        if continuous is None:
            continuous = self._is_continuous_mode()
        if continuous or self._hold_paste_sent:
            return False
        if self._recorder.is_recording or self._is_transcribing or self._segment_queue:
            return False
        text = (self._live_committed or "").strip()
        if not text:
            return False
        self._hold_paste_sent = True
        self._hold_in_progress = False
        self._set_cancellable_processing(False)
        pipe = self._output_pipeline()
        pipe.dropped_slices = self._hold_failed_slices
        self._current_transcription = text
        if pipe.pending_record is not None:
            pipe.pending_record.raw_text = self._live_raw_committed or text
            if self._hold_duration_ms:
                pipe.pending_record.duration_ms = self._hold_duration_ms
        self._deliver_recognized_text(text)
        return True

    def _record_for_output(self):
        return self._output_pipeline().record_for_output()

    def _glossary_for_pending_segment(self) -> list:
        """The meeting's own terms for a meeting row, else the applied dictation glossary."""
        record = self._record_for_output()
        meeting = self._meeting_or_none()
        if (
            record is not None
            and record.trigger_mode == TRIGGER_MODE_MEETING
            and meeting is not None
            and meeting.current is not None
        ):
            return meeting.current.glossary
        return self.applied_recognition_settings.glossary

    def _captured_continuous(self) -> bool:
        """Mode of the utterance being recognized, frozen at capture (never live config)."""
        pending = self._output_pipeline().pending_record
        mode = getattr(pending, "trigger_mode", None) if pending is not None else None
        if mode in (TRIGGER_MODE_HOTKEY, TRIGGER_MODE_CONTINUOUS, TRIGGER_MODE_MEETING):
            return mode != TRIGGER_MODE_HOTKEY
        return self._is_continuous_mode()

    def _on_final_result(self, text: str):
        if self._safe_attr("_exit_started", False):
            return
        glossary = self._glossary_for_pending_segment()
        raw_text = normalize_asr_output(text)
        text = apply_glossary_variants(
            restore_glossary_case(raw_text, glossary), glossary,
        )
        continuous = self._captured_continuous()
        if self._hold_paste_sent and not continuous:
            self._is_transcribing = False
            self._transcribing_segment = None
            self._pump_segment_queue()
            return
        if text.strip():
            log.debug("识别结果长度: %d 字符", len(text))
            self._current_transcription = text
            self._commit_live_transcript(text, raw_text=raw_text, continuous=continuous)
            pending_rec = self._output_pipeline().pending_record
            if pending_rec is not None:
                pending_rec.raw_text = raw_text
        else:
            log.warning("未识别到语音内容")
            if not continuous:
                self._hold_failed_slices += 1

        self._is_transcribing = False
        finished_segment = self._transcribing_segment
        if finished_segment and self._meeting_active():
            seq = getattr(getattr(finished_segment, "context", None), "seq", "-")
            log.info("会议段 %s 处理完成，耗时 %.0fms，排队 %d 项", seq,
                     (time.monotonic() - self._safe_attr("_segment_started_at", time.monotonic())) * 1000,
                     len(self._segment_queue))
        self._transcribing_segment = None
        if self._defer_hold_output(continuous):
            if self._recognizer.is_loading:
                self._floating.show_model_loading("模型载入中，请稍候…")
                self._tray.set_activity_tooltip("loading")
            elif self._recorder.is_recording:
                self._tray.set_activity_tooltip("recording")
                self._floating.show_recording()
            self._pump_segment_queue()
            return

        if not continuous:
            if self._emit_hold_output_if_ready(continuous):
                return
            if not text.strip():
                self._finish_empty_recognition()
            return

        if not text.strip():
            self._finish_empty_recognition()
            self._maybe_hint_unrecognized_speech(finished_segment)
            return
        self._deliver_recognized_text(text)

    def _toast_guard_active(self) -> bool:
        return time.monotonic() < float(self._safe_attr("_toast_guard_until", 0.0) or 0.0)

    def _arm_toast_guard(self, ms: int = RESULT_TOAST_WITH_HINT_MS) -> None:
        """Keep a continuous-mode notice readable: the queue pump must not repaint 「正在听」 over it."""
        self._toast_guard_until = time.monotonic() + ms / 1000.0
        self._later(ms + 50, self._refresh_after_toast_guard)

    def _refresh_after_toast_guard(self) -> None:
        if self._toast_guard_active() or self._pipeline_busy():
            return
        if self._continuous_session_active():
            self._floating.show_listening()

    def _maybe_hint_unrecognized_speech(self, segment: _QueuedSegment | None) -> None:
        """Quiet hint when sustained clear speech came back empty (coughs/keys stay silent)."""
        if segment is None or not self._continuous_session_active():
            return
        context = segment.context
        if context is None or context.trigger_mode != TRIGGER_MODE_CONTINUOUS:
            return
        try:
            audio = segment.load_audio()
        except OSError:
            return
        if audio.size < int(UNRECOGNIZED_SPEECH_MIN_SEC * TARGET_SAMPLE_RATE):
            return
        try:
            clear = bool(voice_sample_is_clear(audio))
        except Exception:
            return
        if not clear:
            return
        log.info("一段约 %.1f 秒的清晰语音未识别出文字", audio.size / TARGET_SAMPLE_RATE)
        self._floating.show_info("刚才的声音未识别出文字", "可以再说一遍")
        self._arm_toast_guard()

    def _finish_empty_recognition(self) -> None:
        self._active_rewrite = None
        if not self._recorder.is_recording and not self._segment_queue:
            self._set_cancellable_processing(False)
        if self._recognizer.is_loading:
            self._floating.show_model_loading("模型载入中，请稍候…")
            self._tray.set_activity_tooltip("loading")
            self._pump_segment_queue()
            return
        self._tray.set_activity_tooltip(
            "listening" if self._continuous_session_active() else None
        )
        if self._continuous_session_active():
            if not self._toast_guard_active():
                self._floating.show_listening()
        elif self._is_continuous_mode():
            self._refresh_continuous_ui_after_output()
        elif self._recorder.is_recording:
            self._floating.show_recording()
        else:
            self._hold_in_progress = False
            self._floating.show_error(self._friendly_error("未识别"))
        self._pump_segment_queue()

    def _later(self, msec: int, slot) -> None:
        """One-shot timer owned by this app.

        ``QTimer.singleShot`` is parented to the process, so it still fired
        after the window was gone and could copy text into a later task.
        A child timer stops on exit with the other ``QTimer``s.
        """
        if QTimer.singleShot != _QT_SINGLE_SHOT:
            QTimer.singleShot(msec, slot)
            return
        try:
            timer = QTimer(self)
        except RuntimeError:
            _QT_SINGLE_SHOT(msec, slot)
            return
        timer.setSingleShot(True)

        def fire() -> None:
            timer.deleteLater()
            slot()

        timer.timeout.connect(fire)
        timer.start(msec)

    def _deliver_recognized_text(self, text: str) -> None:
        rewrite_ctx = self._safe_attr("_active_rewrite")
        if rewrite_ctx is not None:
            self._active_rewrite = None
            self._dispatch_rewrite_instruction(rewrite_ctx, text)
            return
        self._output_pipeline().deliver_recognized_text(text)
        pipe = self._output_pipeline()
        if (
            pipe.busy
            and pipe.stage is OutputStage.POLISH
            and not self._recorder.is_recording
            and not self._continuous_session_active()
            and not self._meeting_active()
        ):
            self._set_cancellable_processing(True)

    def _on_recognizer_error(self, error_msg: str):
        self._pending_turn_context = None
        self._pending_turn_audio = None
        continuous = self._captured_continuous()
        failed_segment = self._transcribing_segment
        self._transcribing_segment = None
        self._is_transcribing = False
        if self._recognizer.is_loading:
            return
        if self._meeting_active():
            log.warning("会议识别失败: %s", error_msg)
            if not self._recognizer.is_ready and not self._recognizer.is_loading:
                if self._meeting.state is MeetingState.DRAINING:
                    self._drop_unrecognized_meeting_audio("会议识别失败")
                elif not self._meeting_user_paused:
                    self._meeting_capture_pending = False
                    if self._recorder.is_continuous or self._recorder.is_recording:
                        self._recorder.stop_continuous()
                    self._meeting.pause(f"识别中断：{self._friendly_error(error_msg)}")
                    self._sound.play_error()
                    self._floating.show_meeting_paused(self._meeting.paused_detail)
            else:
                self._record_meeting_asr_failure(failed_segment, error_msg)
            self._pump_segment_queue()
            return
        if not continuous:
            if not self._hold_paste_sent:
                self._hold_failed_slices += 1
            if self._emit_hold_output_if_ready(continuous):
                return
            if self._defer_hold_output(continuous):
                if self._recorder.is_recording:
                    self._tray.set_activity_tooltip("recording")
                    self._floating.show_recording()
                self._pump_segment_queue()
                return
        self._floating.clear_model_loading_lock()
        self._tray.set_activity_tooltip("listening" if self._continuous_session_active() else None)
        self._sound.play_error()
        if continuous and self._continuous_session_active():
            # Keep listening and keep the toast readable: the synchronous pump
            # below used to repaint 「正在听」 over it in the same call stack.
            self._continuous_failed_segments = int(self._safe_attr("_continuous_failed_segments", 0) or 0) + 1
            try:
                self._floating.show_error("上一段未识别，请重说", keep_continuous=True)
            except TypeError:
                self._floating.show_error("上一段未识别，请重说")
            self._arm_toast_guard()
        else:
            self._hold_in_progress = False
            self._set_cancellable_processing(False)
            self._floating.show_error(self._friendly_error(error_msg))
        self._pump_segment_queue()

    def _record_meeting_asr_failure(self, segment: _QueuedSegment | None, error_msg: str) -> None:
        """A meeting slice failed to decode: mark the gap and say so instead of dropping it silently."""
        context = segment.context if segment is not None else None
        captured_at = int(getattr(context, "captured_at", 0) or 0)
        duration_ms = int(segment.audio.size * 1000 / TARGET_SAMPLE_RATE) if segment is not None else 0
        record_fn = getattr(self._meeting, "record_asr_failure", None)
        if callable(record_fn):
            try:
                record_fn(captured_at, duration_ms, str(error_msg or "")[:120])
            except Exception:
                log.exception("记录会议识别失败片段出错")
        self._floating.show_info("一段会议语音识别失败", "已在文字稿中标记缺口，会议继续记录")
        self._later(BAR_REFRESH_AFTER_STOP_MS, self._refresh_meeting_bar)

    def _pump_segment_queue(self):
        if self._prefetch_segment is not None:
            return
        if self._output_pipeline().busy and not self._is_transcribing:
            self._prefetch_next_segment()
            return
        if self._pipeline_busy() or not self._segment_queue:
            if not self._pipeline_busy():
                # Empty or failed final turns have no paste callback. They
                # still complete a stopped session before settings change.
                self._maybe_finish_dictation_speakers()
                self._apply_pending_recognition_settings()
                self._resume_meeting_capture_if_pending()
            if (
                self._continuous_session_active()
                and not self._pipeline_busy()
                and not self._toast_guard_active()
            ):
                self._floating.show_listening()
            return
        if not self._recognizer.is_ready:
            return
        prepared_turns = self._segment_queue[0].recognized_turns
        try:
            next_audio, next_route, next_context = self._pop_queued_audio()
        except OSError as exc:
            # Preserve the corrupt file for inspection and the raw journal for
            # manual recovery. A failed disk read must not wedge every later
            # segment behind it or keep recording an ever-growing backlog.
            self._failed_cached_audio.append(self._segment_queue.pop(0))
            if self._recorder.is_recording:
                if self._recorder.is_continuous:
                    if not self._meeting_active():
                        self._continuous_user_stopped = True
                    self._recorder.stop_continuous()
                else:
                    self._recorder.stop()
            if self._meeting_active():
                self._meeting_capture_pending = False
                self._meeting.pause("排队录音读取失败，已暂停采集；可在会议页回放已保存的录音。")
                self._floating.show_meeting_paused(self._meeting.paused_detail)
            else:
                self._floating.show_error(str(exc))
            self._tray.showMessage("SayInk", str(exc), QSystemTrayIcon.MessageIcon.Warning, 8000)
            self._schedule_queue_pump()
            return
        self._begin_transcription(next_audio, route=next_route, context=next_context,
                                  recognized_turns=prepared_turns)

    def _prefetch_next_segment(self) -> None:
        """Overlap one ASR job with output, keeping its original queue identity.

        Pending history, speaker assignment and paste state still belong to
        the current output. Cache only the next segment; failures leave its
        audio in place for the normal recognition path to retry.
        """
        if (not self._segment_queue or not self._recognizer.is_ready
                or getattr(self._recognizer, "supports_prefetch", False) is not True):
            return
        segment = self._segment_queue[0]
        context = segment.context
        if (context is None or context.trigger_mode not in (TRIGGER_MODE_CONTINUOUS, TRIGGER_MODE_MEETING)
                or context.recognized_text is not None or segment.prefetch_attempted):
            return
        analyzer = None
        if (
            not self._continuous_diarization_unused(context)
            and getattr(context.embed, "supports_turn_detection", False) is True
        ):
            analyzer = SpeakerTurnDetector(
                context.embed,
                context=getattr(context.speakers, "turn_context", None),
                start_ms=context.captured_at,
                route=self._turn_detector_route(context, segment.route),
            )
            if should_apply_overlap_review(context.trigger_mode):
                analyzer = meeting_overlap_analyzer(
                    analyzer, getattr(context.embed, "activity_guard", None),
                )
        segment.prefetch_attempted = True
        self._prefetch_segment = segment

        def complete(*, text=None, turns=None, error=None):
            if self._prefetch_segment is not segment:
                return
            self._prefetch_segment = None
            if self._exit_started or not any(item is segment for item in self._segment_queue):
                return
            if error is not None or turns == []:
                log.warning("预识别失败，保留音频等待正常识别")
            elif turns is not None:
                segment.recognized_turns = turns
            else:
                context.recognized_text = text
            self._schedule_queue_pump()

        try:
            self._recognizer.prefetch_final(
                segment.load_audio(), turn_analyzer=analyzer,
                on_text=lambda text: complete(text=text),
                on_turns=lambda turns: complete(turns=turns),
                on_error=lambda error: complete(error=error),
            )
        except Exception:
            log.exception("无法启动预识别，保留音频")
            complete(error=True)

    def _on_stt_ready(self):
        coord = self._reload_coordinator()
        awaited = bool(coord.user_awaited_model_ready)
        coord.cold_boot_load_quiet = False
        coord.user_awaited_model_ready = False
        if getattr(self._recognizer, "last_ready_silent", False) is True:
            self._sync_settings_runtime_status()
            if self._segment_queue and not self._is_transcribing:
                self._pump_segment_queue()
            return
        had_queued = bool(self._segment_queue)
        self._floating.clear_model_loading_lock()
        self._tray.set_activity_tooltip(None)
        self._sync_settings_runtime_status()
        if self._segment_queue and not self._is_transcribing:
            log.info("模型就绪，处理排队语音 %d 段", len(self._segment_queue))
            self._pump_segment_queue()
        if self._meeting_active():
            self._resume_meeting_capture_if_pending()
            self._refresh_meeting_bar()
            if not self._is_transcribing:
                self._tray.set_activity_tooltip(
                    "meeting_paused" if self._meeting.state is MeetingState.PAUSED else "meeting"
                )
            return
        hotkey = self._continuous_hotkey_label()
        log.info("✓ 语音识别模型已就绪，按 %s 开始语音输入", hotkey)
        # Routine cold-boot model ready stays completely silent (Decision 1):
        # only notify when the user actively awaited model readiness (e.g. pressed hotkey
        # while loading or switched models in background), and use a single surface (FloatingWindow)
        # without duplicating via tray.showMessage.
        if (
            not awaited
            or had_queued
            or getattr(self._safe_attr("_onboarding"), "_setup_dialog", None) is not None
            or self._visible_main_window() is not None
        ):
            if not had_queued and not self._continuous_session_active() and not self._recorder.is_recording:
                self._floating.dismiss_if_idle()
            return
        if self._is_continuous_mode():
            stop = (
                "按 Esc 或转写条「结束」停止整场。"
                if self._config.get("audio.esc_stops_continuous", True)
                else "用转写条「结束」停止整场。"
            )
            self._floating.show_success(
                "持续转写已就绪",
                f"按住 {hotkey} 开始监听，说话停顿约 {SILENCE_HOLD_SEC:g} 秒后自动输入；{stop}",
            )
        else:
            self._floating.show_success("已就绪", f"按 {hotkey} 开始语音输入")

    # ── Polishing & Output ────────────────────────────

    def _on_polish_complete(self, polished_text: str):
        self._output_pipeline().on_polish_complete(polished_text)

    def _on_polish_error(self, error_msg: str):
        self._output_pipeline().on_polish_error(error_msg)

    def _output_text(self, text: str, *, degraded_from_polish: bool = False):
        self._output_pipeline().output_text(text, degraded_from_polish=degraded_from_polish)

    def _label_speaker(
        self,
        audio: np.ndarray,
        route: str,
        context: _SegmentContext | None,
    ) -> tuple[int, str]:
        """Number this segment inside its own continuous session only."""
        if context is None or context.trigger_mode == TRIGGER_MODE_HOTKEY:
            return 0, ""
        stored_route = ""
        if context.source == "mixed" and route in ("mic", "system"):
            stored_route = route
        embedding = context.speaker_vector
        if embedding is None:
            embed = context.embed if callable(context.embed) else voice_embedding
            try:
                embedding = embed(audio)
            except Exception as e:  # a broken speaker model must not drop the words
                log.warning("说话人特征提取失败，本段说话人待确认: %s", e)
                embedding = np.zeros(1, dtype=np.float32)
        # Wall-clock bounds let the session apply its continuity prior.
        start_ms = int(context.captured_at or 0)
        end_ms = start_ms + int(audio.size * 1000 / TARGET_SAMPLE_RATE) if start_ms else 0
        if isinstance(context.speakers, MeetingSpeakerSession):
            learnable = (
                voice_sample_is_clear(audio)
                if context.speaker_learnable is None
                else bool(context.speaker_learnable)
            )
            speaker_id = context.speakers.assign(
                embedding, stored_route, start_ms=start_ms, end_ms=end_ms,
                sample_key=context.seq, learnable=learnable,
            )
            review = speaker_review_for_segment(
                str(getattr(context, "speaker_review", "") or ""), learnable=learnable,
            )
        else:
            speaker_id = context.speakers.assign(embedding, stored_route, start_ms=start_ms, end_ms=end_ms)
            review = speaker_review_for_segment(
                str(getattr(context, "speaker_review", "") or ""), learnable=True,
            )
        return speaker_id, stored_route, review

    def _handle_paste_result(
        self,
        result: PasteResult | str,
        *,
        degraded_from_polish: bool = False,
        record: SegmentRecord | None = None,
        token: int | None = None,
    ):
        self._output_pipeline().handle_paste_result(
            result,
            degraded_from_polish=degraded_from_polish,
            record=record,
            token=token,
        )

    def _refresh_open_history_ui(self) -> None:
        if self._main is None:
            return
        self._main.history_panel.refresh()

    def _show_history_startup_notice(self, extra_info: list[str] | None = None) -> None:
        """Emit a single consolidated tray notice at startup so back-to-back calls do not clobber each other."""
        warnings: list[str] = []
        infos: list[str] = list(extra_info or ())
        models_notice = self._reload_coordinator().models_dir_notice
        if isinstance(models_notice, str) and models_notice.strip():
            log.warning(models_notice)
            warnings.append(models_notice.strip())
        notice = getattr(self._history, "startup_notice", "")
        if isinstance(notice, str) and notice.strip():
            log.warning("历史记录状态: %s", notice)
            warnings.append(notice.strip())
        combined = warnings + infos
        if not combined:
            return
        icon = (
            QSystemTrayIcon.MessageIcon.Warning
            if warnings
            else QSystemTrayIcon.MessageIcon.Information
        )
        self._tray.showMessage("SayInk", "\n".join(combined), icon, 10000)

    def _on_history_write_failed(self, message: str) -> None:
        self._output_pipeline().on_history_write_failed(message)

    def _publish_open_history_session(self) -> None:
        """Keep history from deleting or merging a session that is still being written."""
        session_id = None
        if (
            not self._meeting_active()
            and self._current_session_id
            and (getattr(self._recorder, "is_continuous", False) or self._pending_segment_count() > 0)
        ):
            session_id = self._current_session_id
        main = self._safe_attr("_main")
        panel = getattr(main, "history_panel", None) if main is not None else None
        setter = getattr(panel, "set_open_session", None) if panel is not None else None
        if callable(setter):
            setter(session_id)

    def _enqueue_history_cleanup(self) -> None:
        self._history.enqueue_cleanup(
            retention_days=int(self._config.get("history.retention_days", 90)),
            max_entries=int(self._config.get("history.max_entries", 5000)),
            active_session_id=self._current_session_id,
        )

    # ── Meeting ───────────────────────────────────────

    @property
    def meeting(self) -> MeetingController:
        return self._meeting

    def _on_meeting_page_start(self, options: object) -> None:
        if isinstance(options, MeetingOptions):
            self._request_meeting_start(options)

    def _start_meeting_from_tray(self) -> None:
        if getattr(self._meeting, "importing_media", False):
            self._floating.show_error("正在导入音视频，请完成或取消后再开始会议")
            return
        if self._meeting_active():
            self._show_meeting_window()
            return
        if self._config.get("meeting.show_start_card", True):
            self._show_main_window("meeting")
            main = self._main
            if main is not None:
                main.meeting_panel.show_start_card()
            return
        self._request_meeting_start(MeetingOptions.from_config(self._config))

    # ── aux models: first-meeting prompt ──────────────────────────

    def _request_meeting_start(self, options: MeetingOptions) -> None:
        """User asked for a meeting: offer the helper models once, then start."""
        if self._meeting_refusal(options):
            # The speech model has to be present before the one-time helper-model
            # prompt, otherwise that prompt consumes its only chance and the user
            # still cannot start.
            self._start_meeting_or_show_browse(options)
            return
        decision = self._offer_aux_download()
        if decision == "cancel":
            return
        if decision == "download":
            self._download_aux_then_start(options)
            return
        self._start_meeting_or_show_browse(options)

    def _start_meeting_or_show_browse(self, options: MeetingOptions) -> None:
        if not self.start_meeting(options):
            main = self._main
            if main is not None:
                panel = main.meeting_panel
                refusal = str(self._safe_attr("_last_meeting_refusal", "") or "").strip()
                on_start = getattr(panel, "is_on_start_card", None)
                inline = getattr(panel, "show_start_error_inline", None)
                if refusal and callable(on_start) and on_start() is True and callable(inline):
                    # Stay on the start card: title / participants / agenda are kept.
                    inline(refusal)
                    return
                panel.show_meeting("")
                show_refusal = getattr(panel, "show_start_refusal", None)
                if refusal and callable(show_refusal):
                    show_refusal(refusal)

    def _offer_aux_download(self) -> str:
        """「download」/「start」/「cancel」. Asks only once per install, and only
        while a helper model is missing (docs/meeting-notes-design.md §4.6)."""
        from sayink.aux_models import missing_aux_models

        if self._config.get("meeting.aux_prompted", False):
            return "start"
        missing = missing_aux_models()
        if not missing:
            return "start"
        decision = self._ask_aux_download(missing)
        if decision != "cancel":
            self._config.set("meeting.aux_prompted", True)
        return decision

    def _ask_aux_download(self, missing: list[dict]) -> str:
        from sayink.aux_models import describe_aux_models

        box = QMessageBox(self._main)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("会议辅助模型")
        box.setText("部分识别辅助模型尚未下载，现在下载吗？")
        box.setInformativeText(
            f"{describe_aux_models(missing)}。不下载也能开会，但语音分段或说话人区分可能不够准确。"
            "之后随时可在 会议 页或 引擎 页下载；此提示只出现一次。"
        )
        download = box.addButton("下载后开始", QMessageBox.ButtonRole.AcceptRole)
        start = box.addButton("直接开始", QMessageBox.ButtonRole.ActionRole)
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(download)
        try:
            box.exec()
            clicked = box.clickedButton()
            if clicked is download:
                return "download"
            if clicked is start:
                return "start"
            return "cancel"
        finally:
            retire_modal_dialog(box)

    def _download_aux_then_start(self, options: MeetingOptions) -> None:
        from PyQt6.QtWidgets import QProgressDialog

        from sayink.aux_models import AuxModelDownloads

        downloads = self._safe_attr("_meeting_start_downloads")
        if downloads is not None and downloads.running:
            return
        # Retain the batch and its threads until they have exited, including on quit.
        if downloads is None:
            downloads = AuxModelDownloads(str(self._config.get("stt.download_source", "auto") or "auto"), self)
            self._meeting_start_downloads = downloads
        dialog = QProgressDialog("正在下载会议辅助模型…", "取消", 0, 100, self._main)
        dialog.setWindowTitle("会议辅助模型")
        dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.setValue(0)
        downloads.progress.connect(dialog.setValue)
        dialog.canceled.connect(downloads.cancel)

        def finished(ok: bool, message: str) -> None:
            downloads.finished.disconnect(finished)
            dialog.close()
            dialog.deleteLater()
            if self._safe_attr("_exit_started", False):
                return
            if downloads.downloaded_any:
                self._on_models_changed()
            if ok:
                log.info("会议辅助模型已就绪，开始会议")
                self._start_meeting_or_show_browse(options)
                return
            if message == "已取消":
                self._tray.showMessage("SayInk", "已取消下载，会议未开始。", QSystemTrayIcon.MessageIcon.Information, 4000)
                return
            if confirm(
                self._main, "下载失败",
                f"{message}\n\n仍以粗略的说话人区分开始会议吗？（可稍后在 引擎 页重试下载）",
                accept="仍然开始", cancel="返回", default_accept=True,
            ):
                self._start_meeting_or_show_browse(options)

        downloads.finished.connect(finished)
        if not downloads.start():
            # Someone downloaded them meanwhile: nothing to wait for.
            downloads.finished.disconnect(finished)
            dialog.close()
            dialog.deleteLater()
            self._start_meeting_or_show_browse(options)
            return
        dialog.show()

    def _release_cached_media_import_recognizer_if_idle(self) -> None:
        meeting = self._safe_attr("_meeting")
        queued = getattr(meeting, "queued_media", lambda: ())() if meeting is not None else ()
        if not bool(getattr(meeting, "importing_media", False)) and not queued:
            self._cached_media_import_recognizer = None

    def _on_media_import_settled(self, meeting_id: str = "") -> None:
        self._release_cached_media_import_recognizer_if_idle()
        if self._safe_attr("_exit_started", False):
            return
        self._apply_pending_recognition_settings()
        tray = self._safe_attr("_tray")
        show = getattr(tray, "showMessage", None)
        if not callable(show):
            return
        queued = getattr(self._meeting, "queued_media", lambda: ())()
        if queued and not getattr(self._meeting, "_unsaved_media", None):
            return
        visible_main = self._visible_main_window()
        if visible_main is not None and not visible_main.isMinimized() and visible_main.isActiveWindow():
            return
        notice = str(getattr(self._meeting, "media_import_notice", "") or "")
        if meeting_id:
            show(
                "SayInk",
                notice or "音视频已导入，可以打开会议查看文字稿。",
                QSystemTrayIcon.MessageIcon.Information,
                6000,
            )
        elif notice:
            show("SayInk", notice, QSystemTrayIcon.MessageIcon.Information, 6000)

    def _on_media_import_failed_notify(self, message: str = "") -> None:
        self._release_cached_media_import_recognizer_if_idle()
        if self._safe_attr("_exit_started", False):
            return
        self._apply_pending_recognition_settings()
        visible_main = self._visible_main_window()
        if visible_main is not None and not visible_main.isMinimized() and visible_main.isActiveWindow():
            return
        tray = self._safe_attr("_tray")
        show = getattr(tray, "showMessage", None)
        if callable(show):
            show(
                "SayInk",
                message or "导入音视频失败",
                QSystemTrayIcon.MessageIcon.Warning,
                8000,
            )

    def _media_import_conflict(self) -> str:
        """Why a file cannot be imported while dictation, a meeting, or recovery owns audio."""
        if self._recovery_busy:
            return "正在恢复录音，请完成后再导入音视频"
        if self._meeting_active():
            return "已有会议在进行中"
        recording = bool(getattr(self._recorder, "is_recording", False))
        if recording or self._pipeline_busy() or self._segment_queue:
            return "正在转写，请完成后再导入音视频"
        if not getattr(self._recognizer, "is_ready", False):
            model_id = self._resolve_media_import_model_id()
            if model_id and not self._is_asr_model_downloaded(model_id):
                return "语音模型尚未下载，请先到 设置 → 引擎 下载后再导入音视频"
            return "语音模型正在加载，请稍后再导入音视频"
        return ""

    def _resolve_media_import_model_id(self) -> str:
        """H-31: Media import prefers dedicated meeting.model_id before falling back to stt.model_id."""
        from sayink.speech_recognizer import is_aux_model

        meeting_model = str(self._config.get("meeting.model_id", "") or "").strip()
        if meeting_model and self._is_asr_model_downloaded(meeting_model):
            return meeting_model
        stt_model = str(self._config.get("stt.model_id", DEFAULT_MODEL_ID) or DEFAULT_MODEL_ID).strip()
        if stt_model and not is_aux_model(stt_model):
            return stt_model
        return DEFAULT_MODEL_ID

    def _media_import_checkpoint(self, path, options):
        """Persist finished import lines so a crash can keep them."""
        def _write(rows, sample_stop: int) -> None:
            meeting = self._safe_attr("_meeting")
            save = getattr(meeting, "save_media_checkpoint", None)
            if not callable(save):
                return
            turns = [
                {
                    "text": str(getattr(turn, "text", "") or ""),
                    "offset_ms": int(getattr(turn, "offset_ms", 0) or 0),
                    "duration_ms": int(getattr(turn, "duration_ms", 0) or 0),
                    "speaker_id": int(getattr(turn, "speaker_id", 0) or 0),
                    "review": str(getattr(turn, "review", "") or ""),
                }
                for turn in rows
                if str(getattr(turn, "text", "") or "").strip()
            ]
            if not turns:
                return
            last_ms = turns[-1]["offset_ms"] + turns[-1]["duration_ms"]
            save({
                "path": str(path),
                "options": {k: v for k, v in (options or {}).items() if k != "resume_checkpoint"},
                "turns": turns,
                "audio_ms": last_ms,
                "sample_stop": int(sample_stop),
            })

        return _write

    @staticmethod
    def _create_dedicated_import_recognizer(
        _sr,
        effective_model_id: str,
        *,
        num_threads: int,
        hotwords: str,
        language: str,
        quiet: object,
    ):
        native = _sr._create_recognizer(
            effective_model_id,
            num_threads,
            hotwords=hotwords,
            language=language,
        )
        info = _sr.get_model_info(effective_model_id)
        window = _sr.slice_window_for_loader(info.get("loader", "") if info else "")
        slice_args = {} if window is None else {"max_slice_sec": window[0], "overlap_sec": window[1]}
        dedicated_lock = threading.Lock()

        class _DedicatedImportRecognizer:
            current_model_id = effective_model_id

            @staticmethod
            def decode_meeting_blocking(audio, *, turn_analyzer, cancelled, on_progress=None):
                if cancelled():
                    return [], ""
                worker = _sr.TranscribeWorker(
                    native,
                    audio,
                    retry_empty=True,
                    turn_analyzer=turn_analyzer,
                    on_audio_progress=on_progress,
                    **slice_args,
                )
                worker.native_lock = dedicated_lock
                worker.quiet_speech = quiet
                worker._external_cancelled = cancelled
                turns: list = []
                errors: list[str] = []
                worker.meeting_ready.connect(turns.extend)
                worker.error.connect(errors.append)
                worker.run()
                return turns, "" if cancelled() else "; ".join(errors)

        return _DedicatedImportRecognizer()

    def _release_cached_import_recognizer_if_queue_empty(self) -> None:
        meeting = self._safe_attr("_meeting")
        queued_after = getattr(meeting, "queued_media", lambda: ())() if meeting is not None else ()
        if not queued_after:
            self._cached_media_import_recognizer = None

    @staticmethod
    def _build_media_import_fallback_notice(
        _sr,
        *,
        requested_model: str,
        effective_model_id: str,
        actual_model_id: str,
        low_ram: bool,
    ) -> str:
        if low_ram and actual_model_id and actual_model_id != effective_model_id:
            req_name = (_sr.get_model_info(effective_model_id) or {}).get("name", effective_model_id)
            act_name = (_sr.get_model_info(actual_model_id) or {}).get("name", actual_model_id)
            return f"导入完成。因可用内存不足，本次已回退使用当前驻留模型 {act_name}（未加载 {req_name}）。"
        if requested_model and actual_model_id and actual_model_id != requested_model:
            req_name = (_sr.get_model_info(requested_model) or {}).get("name", requested_model)
            act_name = (_sr.get_model_info(actual_model_id) or {}).get("name", actual_model_id)
            return f"导入完成。所选模型 {req_name} 当前不可用，本次已改用 {act_name}。"
        return ""

    def _media_import_recognizer_scope(
        self,
        _sr,
        *,
        effective_model_id: str,
        requested_lang: str,
        settings: RecognitionSettings,
        vad: str,
        fallback_state: dict[str, Any],
    ):
        from contextlib import contextmanager

        @contextmanager
        def _scope():
            current_id = str(getattr(self._recognizer, "current_model_id", "") or "")
            same_model = not effective_model_id or effective_model_id == current_id
            resident_lang = str(getattr(self.applied_recognition_settings, "effective_language", "") or "")
            same_lang = (
                not requested_lang
                or not _sr.model_supports(effective_model_id, _sr.SUPPORTS_LANGUAGE)
                or _sr.language_argument(effective_model_id, settings.effective_language)
                == _sr.language_argument(current_id or effective_model_id, resident_lang)
            )
            if same_model and same_lang:
                fallback_state["actual_model_id"] = current_id or effective_model_id
                yield self._recognizer
                return
            for_model = getattr(self._recognizer, "for_model_id", None)
            if callable(for_model):
                scoped = for_model(effective_model_id)
                fallback_state["actual_model_id"] = str(
                    getattr(scoped, "current_model_id", "") or effective_model_id
                )
                yield scoped
                return
            if not isinstance(self._recognizer, SpeechRecognizer):
                fallback_state["actual_model_id"] = current_id or effective_model_id
                yield self._recognizer
                return

            num_threads = int(self._config.get("stt.num_threads", 4))
            hotwords = settings.hotwords if _sr.model_supports(effective_model_id, _sr.SUPPORTS_HOTWORDS) else ""
            language = (
                _sr.language_argument(effective_model_id, settings.effective_language)
                if settings.effective_language and _sr.model_supports(effective_model_id, _sr.SUPPORTS_LANGUAGE)
                else ""
            )
            quiet = settings.quiet_speech_mode if vad == VAD_SILERO else False
            cache_key = (effective_model_id, num_threads, hotwords, language, vad, quiet)
            cached = self._safe_attr("_cached_media_import_recognizer")
            if cached is not None and cached[0] == cache_key:
                try:
                    yield cached[1]
                finally:
                    self._release_cached_import_recognizer_if_queue_empty()
                return

            self._cached_media_import_recognizer = None
            resident_loaded = (
                getattr(self._recognizer, "_recognizer", None) is not None
                or bool(getattr(self._recognizer, "is_ready", False))
                or bool(current_id)
            )
            ram_ok_fn = (
                has_ram_for_warm_swap
                if has_ram_for_warm_swap is not _ORIG_HAS_RAM_FOR_WARM_SWAP
                else _sr.has_ram_for_warm_swap
            )
            if resident_loaded and not ram_ok_fn(effective_model_id):
                fallback_state["low_ram"] = True
                fallback_state["actual_model_id"] = current_id or effective_model_id
                log.warning(
                    "可用内存不足以并发加载媒体导入模型 %s，回退复用驻留模型 %s",
                    effective_model_id,
                    current_id or "current",
                )
                yield self._recognizer
                return

            dedicated_instance = self._create_dedicated_import_recognizer(
                _sr,
                effective_model_id,
                num_threads=num_threads,
                hotwords=hotwords,
                language=language,
                quiet=quiet,
            )
            self._cached_media_import_recognizer = (cache_key, dedicated_instance)
            try:
                yield dedicated_instance
            finally:
                self._release_cached_import_recognizer_if_queue_empty()

        return _scope()

    def _run_media_import(self, path, cancel, progress, preview=None, options=None, timeline=None):
        from sayink import speech_recognizer as _sr
        from sayink.media_import import recognize_file

        opts = dict(options or {})
        requested_model = str(opts.get("model_id", "") or "").strip()
        effective_model_id = (
            requested_model
            if requested_model and self._is_asr_model_downloaded(requested_model)
            else self._resolve_media_import_model_id()
        )
        settings = RecognitionSettings.from_config(self._config, meeting=True)
        requested_lang = str(opts.get("language", "") or "").strip()
        if requested_lang:
            settings = replace(settings, language=requested_lang)
        applied = self.applied_recognition_settings
        vad = getattr(settings, "vad", getattr(applied, "vad", VAD_SILERO))
        vad_path = self._aux_model_path(AUX_MODEL_SILERO_VAD) if vad == VAD_SILERO else None
        glossary = getattr(settings, "glossary", ()) or getattr(applied, "glossary", ()) or ()
        speaker_model_enabled = bool(getattr(settings, "speaker_model_enabled", True))
        speaker_activity_enabled = bool(getattr(settings, "speaker_activity_enabled", False))
        speaker_path = self._aux_model_path(AUX_MODEL_SPEAKER) if speaker_model_enabled else None
        activity_path = self._aux_model_path(AUX_MODEL_SPEAKER_ACTIVITY) if speaker_activity_enabled else None

        def _forward_timeline(sample) -> None:
            if timeline is not None:
                timeline(sample)

        def _forward_progress(pct: int, msg: str) -> None:
            if progress is None or not msg:
                return
            clamped = max(0, min(100, int(pct)))
            # "1/6 段" is which segment, not the job percent. Always keep the
            # percent the pipeline calculated, or the bar treats 3/10 as 30%.
            progress(msg if re.search(r"[（(]\s*\d+\s*%\s*[）)]", msg) else f"{msg}（{clamped}%）")

        fallback_state = {"low_ram": False, "actual_model_id": effective_model_id}
        scope = self._media_import_recognizer_scope(
            _sr,
            effective_model_id=effective_model_id,
            requested_lang=requested_lang,
            settings=settings,
            vad=vad,
            fallback_state=fallback_state,
        )
        with scope as import_recognizer:
            actual_model_id = str(
                getattr(import_recognizer, "current_model_id", "")
                or fallback_state["actual_model_id"]
                or effective_model_id
                or ""
            )
            fallback_notice = self._build_media_import_fallback_notice(
                _sr,
                requested_model=requested_model,
                effective_model_id=effective_model_id,
                actual_model_id=actual_model_id,
                low_ram=bool(fallback_state["low_ram"]),
            )
            checkpoint_options = dict(options or {})
            if actual_model_id:
                checkpoint_options["model_id"] = actual_model_id
            result = recognize_file(
                path,
                recognizer=import_recognizer,
                speaker_path=speaker_path,
                vad=vad,
                vad_path=vad_path,
                cancel=cancel,
                progress=progress,
                glossary=glossary,
                progress_cb=_forward_progress if progress is not None else None,
                preview_cb=preview,
                timeline_cb=_forward_timeline if timeline is not None else None,
                checkpoint_cb=self._media_import_checkpoint(path, checkpoint_options),
                **({"resume_checkpoint": opts["resume_checkpoint"]} if opts.get("resume_checkpoint") else {}),
                speaker_model_enabled=speaker_model_enabled,
                speaker_activity_enabled=speaker_activity_enabled,
                activity_path=activity_path,
            )
            if hasattr(result, "turns") and hasattr(result, "model_id"):
                result = replace(
                    result,
                    model_id=actual_model_id or getattr(result, "model_id", ""),
                    fallback_notice=fallback_notice or getattr(result, "fallback_notice", ""),
                )
            return result

    def _meeting_refusal(self, options: MeetingOptions) -> str:
        """Why a meeting cannot start right now ("" when it can)."""
        if getattr(self._meeting, "importing_media", False):
            return "正在导入音视频，请完成或取消后再开始会议"
        if self._recovery_busy:
            return "正在恢复录音，请完成后再开始会议"

        if self._meeting_active():
            return "已有会议在进行中"
        if self._history.disabled:
            # Every transcript row goes through the history DB; without it
            # the meeting would run with a blank transcript and save nothing.
            return HISTORY_DISABLED_MEETING_REFUSAL
        if self._recorder.is_recording and not self._recorder.is_continuous:
            return "正在进行单次转写，请松开快捷键后再开始会议"
        if (
            not self._is_continuous_mode()
            and not self._hold_paste_sent
            and (
                self._is_transcribing
                or bool(self._segment_queue)
                or self._output_pipeline().busy
                or bool((self._live_committed or "").strip())
            )
        ):
            return "上一句还在处理，请等它完成后再开始会议"
        configured = options.model_id or str(self._config.get("stt.model_id", DEFAULT_MODEL_ID))
        if not configured or not self._is_model_downloaded(configured):
            return "语音模型未下载：请在 设置 → 引擎 下载后再开始会议"
        return ""

    def start_meeting(self, options: MeetingOptions) -> bool:
        """Switch the audio pipeline to a meeting; False when refused."""
        refusal = self._meeting_refusal(options)
        self._last_meeting_refusal = refusal
        if refusal:
            log.warning("无法开始会议：%s", refusal)
            self._floating.show_error(refusal)
            self._tray.showMessage("SayInk", refusal, QSystemTrayIcon.MessageIcon.Warning, 6000)
            return False
        # H-01 & H-09: Cleanly close/isolate any active or draining continuous
        # dictation session before switching session identity to the meeting.
        was_continuous_pending = bool(self._safe_attr("_continuous_start_pending", False))
        self._continuous_start_pending = False
        if self._continuous_session_active() or was_continuous_pending or self._recorder.is_continuous:
            self._continuous_user_stopped = True
            if self._recorder.is_continuous or self._recorder.is_recording:
                self._recorder.stop_continuous()
            self._sync_continuous_listening_ui(False)
            self._enqueue_history_cleanup()
        old_sid = self._current_session_id
        old_speakers = self._speakers
        if old_sid and old_speakers is not None and old_sid != self._reclustered_session_id:
            if self._session_has_pending_segments(old_sid):
                self._draining_dictation_sessions[old_sid] = old_speakers
            else:
                self._finish_dictation_speakers_for(old_sid, old_speakers)
        dictation_model = str(self._config.get("stt.model_id", DEFAULT_MODEL_ID) or DEFAULT_MODEL_ID)
        meeting_settings = RecognitionSettings.from_config(
            self._config, meeting=True, input_source=options.input_source,
        )
        caps = resolve_capabilities(self._config, options, dictation_model_id=dictation_model)
        # A file on disk can still fail to load. Publish a live meeting only
        # after resolving the actual recorder gate.
        raw_sys_idx = int(self._config.get("audio.system_device_index", -1))
        sys_idx = sanitize_system_device_index(raw_sys_idx)
        if sys_idx != raw_sys_idx:
            self._config.set("audio.system_device_index", sys_idx)
        self._recorder.configure(
            input_source=options.input_source,
            mic_device_index=int(self._config.get("audio.mic_device_index", -1)),
            system_device_index=sys_idx,
        )
        self._recorder.set_quiet_speech(meeting_settings.quiet_speech_mode)
        self._recorder.set_segmenter_profile(
            vad=options.vad,
            vad_model_path=self._aux_model_path(AUX_MODEL_SILERO_VAD) if options.vad == VAD_SILERO else None,
            meeting=True,
        )
        actual = self._recorder.segmentation_status
        if isinstance(actual, SegmentationStatus):
            caps = replace(caps, vad=actual.effective, vad_error=actual.error)
        try:
            record = self._meeting.begin(options, caps)
        except RuntimeError as exc:
            # The DB could not create the meeting: hand the recorder back to
            # dictation and keep the user on the start card with the reason.
            reason = str(exc) or "会议创建失败"
            log.error("会议创建失败，已回滚音频设置: %s", reason)
            self._last_meeting_refusal = reason
            coord = self._reload_coordinator()
            coord.apply_audio_config()
            coord.apply_audio_options()
            self._floating.show_error(reason)
            return False
        caps = self._meeting.capabilities or caps
        self._pending_system_silent_warning = ""
        if self._main is not None:
            clear_warn = getattr(self._main.meeting_panel, "clear_system_silent_warning", None)
            if callable(clear_warn):
                clear_warn()
        self._apply_audio_options()
        set_sid = getattr(self._recorder, "set_recovery_session_id", None)
        if callable(set_sid):
            set_sid(record.id)
        set_paused = getattr(self._recorder, "set_paused", None)
        if callable(set_paused):
            set_paused(False)
        log.info(
            "开始会议 %s（来源 %s，模型 %s，VAD %s，热词 %d 字，说话人模型 %s，多人发言检测 %s）",
            record.id[:8], options.input_source, caps.model_id, caps.vad,
            len(caps.hotwords), "是" if caps.speaker_model_available else "否",
            _activity_state(self._meeting.embedder, caps.speaker_activity_enabled),
        )
        # Session identity for every segment captured from here on.
        self._current_session_id = record.id
        self._current_seq = 0
        self._speakers = self._meeting.speakers or SpeakerSession()
        self._continuous_user_stopped = False
        self._output_pipeline().keep_unsaved_continuous_text = False
        self._meeting_capture_pending = False
        self._clear_live_transcript()

        # The continuous slice still in ASR must not be destroyed when the
        # meeting reconfigures the recognizer: re-queue it ahead of the rest.
        self._requeue_inflight_dictation_for_takeover()
        self._notify_dictation_tail_to_history()
        self._recognizer.configure(
            caps.model_id,
            int(self._config.get("stt.num_threads", 4)),
            hotwords=caps.hotwords,
            language=caps.language,
        )
        self._recognizer.quiet_speech = (
            meeting_settings.quiet_speech_mode if caps.vad == VAD_SILERO else False
        )
        if self._segment_queue and not self._is_transcribing:
            self._schedule_queue_pump()
        self._tray.set_meeting_in_progress(True)
        self._tray.set_activity_tooltip("meeting")
        self._play_start_cue(options.input_source)
        self._floating.set_meeting_source(input_source_label(options.input_source))
        self._floating.show_meeting(self._meeting.elapsed_text())
        for note in caps.notes:
            log.info("会议提示：%s", note)
        self._start_meeting_capture()
        self._sync_recognition_runtime_status()
        self._publish_open_history_session()
        return True

    def _requeue_inflight_dictation_for_takeover(self) -> None:
        segment = self._safe_attr("_transcribing_segment")
        if not self._safe_attr("_is_transcribing", False) or segment is None:
            return
        context = segment.context
        if context is not None and context.trigger_mode == TRIGGER_MODE_MEETING:
            return
        log.info("会议接管：正在识别的持续转写片段重新排队，不丢弃")
        cancel_current = getattr(self._recognizer, "cancel_current", None)
        if callable(cancel_current):
            cancel_current()  # retires the worker's sequence; its late result is ignored
        self._segment_queue.insert(0, _QueuedSegment(segment.audio, segment.route, context))
        self._is_transcribing = False
        self._transcribing_segment = None
        self._output_pipeline().pending_record = None
        self._pending_turn_context = None
        self._pending_turn_audio = None
        if self._prefetch_segment is not None:
            self._prefetch_segment.prefetch_attempted = False
            self._prefetch_segment = None

    def _notify_dictation_tail_to_history(self) -> None:
        pending = sum(
            1
            for seg in self._segment_queue
            if seg.context is not None and seg.context.trigger_mode != TRIGGER_MODE_MEETING
        )
        pipe = self._output_pipeline()
        rec = pipe.record_for_output()
        if pipe.busy and rec is not None and rec.trigger_mode != TRIGGER_MODE_MEETING:
            pending += 1
        if not pending:
            return
        detail = f"会议已开始：持续转写剩余 {pending} 段将保存到历史，不会输入到其他窗口。"
        log.info(detail)
        self._tray.showMessage("SayInk", detail, QSystemTrayIcon.MessageIcon.Information, 6000)

    def _start_meeting_capture(self) -> None:
        """Open the device; segments queue while the model is still loading."""
        if self._recovery_busy:
            return
        if not self._meeting_active() or self._meeting_user_paused or self._recorder.is_continuous:
            return
        self._set_boundary_context_for_model(self._meeting.capabilities.model_id)
        self._capture_open_error = ""
        self._recorder.start_continuous()
        if not self._recorder.is_continuous:
            specific = str(getattr(self, "_capture_open_error", "") or "").strip()
            self._capture_open_error = ""
            if specific:
                if self._meeting.paused_detail != specific:
                    self._meeting.pause(specific)
            else:
                self._meeting.pause("音频设备打开失败 · 请检查设备后在会议页「继续采集」")
            self._floating.show_meeting_paused(self._meeting.paused_detail)
            tray_text = specific or "会议采集无法开启，请检查音频设备设置。"
            self._tray.showMessage(
                "SayInk", tray_text, QSystemTrayIcon.MessageIcon.Warning, 6000,
            )
            return
        set_paused = getattr(self._recorder, "set_paused", None)
        if callable(set_paused):
            set_paused(False)
        jpath = getattr(self._recorder, "recovery_journal_path", None)
        if isinstance(jpath, (str, os.PathLike)) and str(jpath):
            set_audio = getattr(self._meeting, "set_audio_path", None)
            if callable(set_audio):
                set_audio(str(jpath), self._meeting.current_id)
            if self._main is not None:
                reg = getattr(self._main.meeting_panel, "set_meeting_audio_path", None)
                if callable(reg):
                    reg(self._meeting.current_id, str(jpath))
        self._meeting.resume()
        self._tray.set_activity_tooltip("meeting")
        self._floating.show_meeting(self._meeting.elapsed_text())

    def pause_meeting_capture(self) -> None:
        if not self._meeting_active() or self._meeting.state is not MeetingState.LIVE:
            return
        self._meeting_user_paused = True
        self._meeting_capture_pending = False
        self._meeting.pause("你已暂停采集；暂停期间不采集新音频，已录内容继续识别。")
        self._recorder.stop_continuous()
        self._floating.show_meeting_paused(self._meeting.paused_detail)
        self._tray.set_activity_tooltip("meeting_paused")

    def resume_meeting_capture(self) -> None:
        """User-driven resume after a device error / backlog pause."""
        if not self._meeting_active() or self._meeting.state is not MeetingState.PAUSED:
            return
        self._meeting_user_paused = False
        self._meeting_capture_pending = False
        self._rebind_meeting_devices()
        if not self._recognizer.is_ready and not self._recognizer.is_loading:
            caps = self._meeting.capabilities
            if caps is not None and caps.model_id:
                self._recognizer.configure(
                    caps.model_id,
                    int(self._config.get("stt.num_threads", 4)),
                    hotwords=caps.hotwords,
                    language=caps.language,
                )
        self._start_meeting_capture()

    def _rebind_meeting_devices(self) -> None:
        """Pick up a device switched in Settings while paused (after an unplug).

        Only the device indices change: the meeting's own input source, its
        ``meeting=True`` segmenter profile and the queued segments are kept.
        """
        try:
            from sayink.audio_devices import invalidate_device_cache, refresh_audio_devices

            if isinstance(self._recorder, _RealAudioRecorder):
                refresh_audio_devices()  # re-enumerates only when no stream is open
            else:
                invalidate_device_cache()
        except Exception:
            log.debug("刷新音频设备列表失败", exc_info=True)
        options = getattr(self._meeting, "options", None)
        source = getattr(options, "input_source", None) or getattr(self._recorder, "input_source", None)
        if not source:
            return
        raw_sys_idx = int(self._config.get("audio.system_device_index", -1))
        sys_idx = sanitize_system_device_index(raw_sys_idx)
        configure = getattr(self._recorder, "configure", None)
        if not callable(configure):
            return
        configure(
            input_source=source,
            mic_device_index=int(self._config.get("audio.mic_device_index", -1)),
            system_device_index=sys_idx,
        )
        caps = getattr(self._meeting, "capabilities", None)
        vad = getattr(options, "vad", None) or getattr(caps, "vad", VAD_SILERO)
        self._recorder.set_segmenter_profile(
            vad=vad,
            vad_model_path=self._aux_model_path(AUX_MODEL_SILERO_VAD) if vad == VAD_SILERO else None,
            meeting=True,
        )
        self._reload_coordinator().deferred_meeting_audio_settings = False

    def _resume_meeting_capture_if_pending(self) -> None:
        if self._meeting_user_paused:
            return
        if not self._meeting_capture_pending or not self._meeting_active():
            return
        if self._meeting.state is not MeetingState.PAUSED:
            self._meeting_capture_pending = False
            return
        if not self._recognizer.is_ready or self._segment_queue:
            return
        self._meeting_capture_pending = False
        log.info("积压处理完毕，会议采集继续")
        self._start_meeting_capture()

    def _end_meeting(self) -> None:
        if not self._meeting_active():
            return
        if self._meeting.state is MeetingState.DRAINING:
            return
        log.info("结束会议，等待剩余 %d 段识别完成", self._pending_segment_count())
        self._meeting_capture_pending = False
        if self._recorder.is_continuous or self._recorder.is_recording:
            self._recorder.stop_continuous()
        if not self._recognizer.is_ready and not self._recognizer.is_loading:
            # No model will ever come for these; do not wait on them forever.
            self._drop_unrecognized_meeting_audio("模型不可用")
        self._sound.play_stop()
        self._tray.set_activity_tooltip("recognizing" if self._pending_segment_count() else None)
        self._refresh_meeting_bar()
        self._meeting.request_end()

    def _skip_meeting_drain(self) -> None:
        """Drop unrecognized meeting audio after a long drain and finish the meeting."""
        if not self._meeting_active() or self._meeting.state is not MeetingState.DRAINING:
            return
        pending = self._pending_segment_count()
        if not pending:
            self._meeting._poll_drain()
            return
        notice = f"结束时跳过了 {pending} 项待处理语音，文字稿可能不完整。"
        if not self._meeting.store.set_capture_notice(self._meeting.current_id, notice):
            self._meeting.notice.emit("未能记录跳过状态", "暂未跳过，正在继续等待，请检查本地存储。")
            return
        self._drop_unrecognized_meeting_audio("已跳过剩余未识别语音")
        self._unrecognized_meeting_notice = notice
        self._pending_turn_context = None
        self._pending_turn_audio = None
        cancel = getattr(self._recognizer, "cancel_current", None)
        if callable(cancel):
            cancel()
        self._is_transcribing = False
        self._transcribing_segment = None
        pipe = self._output_pipeline()
        if pipe.busy:
            pipe.busy = False
            pipe.stage = OutputStage.IDLE
        poll = getattr(self._meeting, "_poll_drain", None)
        if callable(poll):
            poll()

    def _on_meeting_state_changed(self, state: MeetingState) -> None:
        set_paused = getattr(self._recorder, "set_paused", None)
        if callable(set_paused):
            set_paused(state is MeetingState.PAUSED)
        timer = getattr(self, "_meeting_idle_timer", None)
        if state is MeetingState.LIVE and timer is not None:
            self._meeting_idle_warned = False
            timer.start()
        elif timer is not None:
            timer.stop()
        if state is MeetingState.DRAINING:
            self._refresh_meeting_bar()
        elif state is MeetingState.ENDED:
            self._on_meeting_ended()

    def _on_meeting_ended(self) -> None:
        self._meeting_user_paused = False
        self._pending_system_silent_warning = ""
        if self._main is not None:
            clear_warn = getattr(self._main.meeting_panel, "clear_system_silent_warning", None)
            if callable(clear_warn):
                clear_warn()
        set_paused = getattr(self._recorder, "set_paused", None)
        if callable(set_paused):
            set_paused(False)
        set_sid = getattr(self._recorder, "set_recovery_session_id", None)
        if callable(set_sid):
            set_sid("")
        meeting_id = self._meeting.current_id
        log.info("会议 %s 已结束", meeting_id[:8])
        self._tray.set_meeting_in_progress(False)
        self._tray.set_activity_tooltip(None)
        dropped = self._unrecognized_meeting_notice
        self._unrecognized_meeting_notice = ""
        self._clear_live_transcript()
        self._floating.end_meeting_state(dropped)
        # Hand the pipeline back to dictation (segmenter profile included).
        self._embedder = None
        self._embedder_policy_key = None
        self._reload_coordinator().reset_for_meeting_end()
        self._current_session_id = None
        self._current_seq = 0
        self._speakers = self._new_speaker_session()
        self._publish_open_history_session()
        self._sync_recognition_runtime_status()
        self._sync_hotkey_trigger_mode()
        main = self._main
        if main is not None and main.isVisible():
            main.meeting_panel.show_meeting(meeting_id)
        else:
            has_unsaved_fn = getattr(self._meeting, "has_unsaved_finalize", None)
            if callable(has_unsaved_fn) and has_unsaved_fn() is True:
                self._tray.showMessage(
                    "SayInk",
                    "会议结束状态未能写入数据库，请打开「会议」页重试保存。",
                    QSystemTrayIcon.MessageIcon.Warning,
                    8000,
                )
                return
            job = self._meeting.queued_generation(meeting_id)
            host = self._meeting.remote_host_needing_confirmation() if job is not None and job.automatic else ""
            if dropped:
                # The generic "meeting ended" balloon would replace this, and
                # it is the only notice that the last audio was not transcribed.
                self._tray.showMessage(
                    "SayInk", dropped, QSystemTrayIcon.MessageIcon.Warning, 8000,
                )
            elif not host:
                # An unconfirmed host is refused as soon as the queue runs,
                # and that failure already tells the user. Don't claim the
                # minutes have started.
                queued = job is not None and not job.failed
                self._tray.showMessage(
                    "SayInk",
                    "会议已结束，纪要正在后台生成，完成后会通知你。" if queued else "会议已结束，可到「会议」页生成纪要。",
                    QSystemTrayIcon.MessageIcon.Information, 5000,
                )

    def _on_meeting_notice(self, title: str, detail: str) -> None:
        if not self._meeting_active():
            return
        self._floating.show_info(title, detail)
        self._later(BAR_REFRESH_AFTER_STOP_MS, self._refresh_meeting_bar)

    def _on_minutes_generated(self, meeting_id: str) -> None:
        main = self._main
        if main is None or not main.isVisible():
            from sayink.minutes_prompts import get_template

            notes = self._meeting.store.get_notes(meeting_id)
            custom = self._config.get("meeting.custom_templates", []) or []
            refined = notes is not None and get_template(
                notes.template_id, custom if isinstance(custom, list) else [],
            ).is_refinement
            message = "原文已精整，可在会议页查看。" if refined else "会议纪要已生成。"
            self._tray.showMessage(
                "SayInk", message, QSystemTrayIcon.MessageIcon.Information, 5000
            )

    def _minutes_failure_is_on_screen(self, meeting_id: str) -> bool:
        main = self._main
        if main is None or not main.isVisible():
            return False
        panel = getattr(main, "meeting_panel", None)
        if panel is None:
            return False
        if getattr(panel, "_batch_mode", False):
            return True
        return str(getattr(panel, "current_meeting_id", "") or "") == meeting_id

    def _meeting_capture_pause_detail(self, error_msg: str) -> str:
        raw = str(error_msg or "").strip()
        # The recorder already names a privacy failure. The generic 「音频设备」
        # hint would replace that sentence because it also contains those words.
        if "系统隐私" in raw or raw.startswith("无法访问音频设备"):
            friendly = raw
        else:
            friendly = self._friendly_error(raw)
        return " · ".join(part.strip() for part in str(friendly).splitlines() if part.strip())

    def _on_minutes_failed(self, meeting_id: str, message: str) -> None:
        log.warning("纪要生成失败: %s", message)
        if self._minutes_failure_is_on_screen(meeting_id):
            return
        job = self._meeting.queued_generation(meeting_id)
        text = (f"纪要自动生成失败：{message.rstrip('。')}。可到「会议」页重试。" if job is not None and job.automatic
                else f"会议内容处理失败：{message}")
        self._tray.showMessage("SayInk", text, QSystemTrayIcon.MessageIcon.Warning, 8000)

    # ── Settings ──────────────────────────────────────

    def _runtime_status(self) -> RuntimeStatus:
        return self._reload_coordinator().runtime_status()

    def _dictation_model_id(self) -> str:
        return self._reload_coordinator().dictation_model_id()

    def _sync_tray_status_summary(self, status: RuntimeStatus | None = None) -> None:
        status = status or self._runtime_status()
        if status.state is RuntimeState.READY:
            summary = f"{status.label} · 按住 {format_hotkey(self._config.get('hotkey', DEFAULT_HOTKEY))}"
        else:
            summary = status.label
        self._tray.set_status_summary(summary)

    def _sync_settings_runtime_status(self, status: RuntimeStatus | None = None) -> None:
        status = status or self._runtime_status()
        self._sync_tray_status_summary(status)
        settings = self._settings_widget()
        if settings is None:
            return
        settings.set_runtime_status(status.state, status.label)
        self._sync_recognition_runtime_status()

    def _on_segmentation_changed(self, _status: SegmentationStatus) -> None:
        self._sync_recognition_runtime_status()

    def _sync_recognition_runtime_status(self) -> None:
        settings = self._settings_widget()
        coord = self._reload_coordinator()
        if settings is None:
            return
        status = getattr(self._safe_attr("_recorder"), "segmentation_status", None)
        if isinstance(status, SegmentationStatus):
            speaker = coord.speaker_runtime_status_text(
                active_meeting=self._meeting_or_none(),
                dictation_embedder=self._embedder,
            )
            settings.set_recognition_runtime_status(
                status, speaker_status=speaker, pending=coord.has_deferred_settings,
            )
        elif hasattr(settings, "_recognition_pending"):
            settings._recognition_pending = coord.has_deferred_settings
        self._sync_deferred_settings_notice(coord.pending_apply_notice)

    def _reassert_deferred_settings_notice(self) -> None:
        if self._safe_attr("_exit_started", False):
            return
        notice = self._reload_coordinator().pending_apply_notice
        if notice:
            self._apply_deferred_settings_notice_now(notice)

    def _sync_deferred_settings_notice(self, notice: str = "") -> None:
        self._apply_deferred_settings_notice_now(notice)
        if notice and not self._safe_attr("_exit_started", False):
            self._later(0, self._reassert_deferred_settings_notice)

    def _apply_deferred_settings_notice_now(self, notice: str = "") -> None:
        settings = self._settings_widget()
        if settings is None:
            return
        setter = getattr(settings, "set_pending_apply_notice", None)
        if callable(setter):
            setter(notice)
        from sayink.ui import design_tokens as tok

        coord = self._reload_coordinator()
        gp = getattr(settings, "general_page", None)
        if gp is not None:
            audio_deferred = bool(
                coord.deferred_audio_settings
                or coord.deferred_meeting_audio_settings
                or coord.settings_after_recovery
            )
            mic_status = getattr(gp, "mic_test_status", None)
            if mic_status is not None and not bool(getattr(settings, "_mic_probe_active", False)):
                if audio_deferred and notice:
                    mic_status.setText(notice)
                    mic_status.setStyleSheet(
                        f"color: {tok.AMBER_TEXT}; font-size: {tok.TYPE_FOOTNOTE}px; background: transparent;"
                    )
                elif mic_status.text() == DEFERRED_APPLY_NOTICE:
                    mic_status.setText("测试会临时采集约 2 秒声音，不保存音频或转写文本。")
                    mic_status.setStyleSheet(
                        f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_FOOTNOTE}px; background: transparent;"
                    )
            apply_lbl = getattr(gp, "recognition_apply_label", None)
            save_failed = getattr(self._safe_attr("_config"), "last_save_failed", False) is True
            if apply_lbl is not None and not save_failed:
                cur_text = apply_lbl.text()
                legacy_prefix = "已保存 · 待本场结束且已录语音处理完成后生效。"
                if notice:
                    if cur_text.startswith(legacy_prefix):
                        suffix = cur_text[len(legacy_prefix):].strip()
                        updated = f"{notice} {suffix}".strip()
                    elif DEFERRED_APPLY_NOTICE in cur_text:
                        updated = cur_text
                    elif cur_text:
                        updated = f"{notice} {cur_text}"
                    else:
                        updated = notice
                    apply_lbl.setStyleSheet(
                        f"color: {tok.AMBER_TEXT}; font-size: {tok.TYPE_FOOTNOTE}px;"
                        " font-weight: 400; background: transparent;"
                    )
                    apply_lbl.setText(updated)
                    apply_lbl.setVisible(True)
                    apply_row = apply_lbl.parentWidget()
                    if apply_row is not None:
                        apply_row.setVisible(True)
                elif cur_text == DEFERRED_APPLY_NOTICE:
                    apply_lbl.setText("")
                    apply_lbl.setVisible(False)
                    apply_row = apply_lbl.parentWidget()
                    if apply_row is not None:
                        apply_row.setVisible(False)
        mp = getattr(settings, "model_page", None)
        if mp is not None:
            show_notice = getattr(mp, "show_notice", None)
            notice_lbl = getattr(mp, "model_notice_label", None)
            if callable(show_notice):
                if notice and (coord.recognition_change_pending or coord.models_reload_pending):
                    show_notice(notice, "warn")
                elif not notice and notice_lbl is not None and notice_lbl.text() == DEFERRED_APPLY_NOTICE:
                    show_notice("", "idle")

    def _ensure_main_window(self):
        """Create the main window without showing it.

        Construction walks history, the meeting page, and every settings page.
        Doing that inside the tray click is why the first double-click sat
        there, then flashed when the frame was applied on an already visible
        window.
        """
        if self._safe_attr("_exit_started", False):
            return None
        if self._main is not None:
            return self._main
        try:
            self._main = _ui_class("MainWindow")(self._config, self._history, meeting=self._meeting_or_none())
        except Exception:
            log.exception("主窗口创建失败")
            self._tray.showMessage(
                "SayInk",
                "主窗口打开失败，错误已写入日志 sayink.log。转写不受影响，可稍后重试。",
                QSystemTrayIcon.MessageIcon.Warning,
                10000,
            )
            return None
        register = getattr(self._hotkey_mgr, "register_session_notifications", None)
        if callable(register):
            register()
        meeting_page = getattr(self._main, "meeting_panel", None)
        if meeting_page is not None and hasattr(meeting_page, "start_requested"):
            meeting_page.start_requested.connect(self._on_meeting_page_start)
            meeting_page.end_requested.connect(self._end_meeting)
            skip_drain = getattr(meeting_page, "skip_drain_requested", None)
            if skip_drain is not None:
                skip_drain.connect(self._skip_meeting_drain)
            meeting_page.pause_requested.connect(self.pause_meeting_capture)
            meeting_page.resume_requested.connect(self.resume_meeting_capture)
            meeting_page.aux_models_changed.connect(self._on_models_changed)
            recover = getattr(meeting_page, "recovery_requested", None)
            if recover is not None and hasattr(recover, "connect"):
                recover.connect(self._show_audio_recovery)
        pending_silent = self._safe_attr("_pending_system_silent_warning", "")
        if pending_silent and self._meeting_active() and meeting_page is not None:
            shower = getattr(meeting_page, "show_system_silent_warning", None)
            if callable(shower):
                shower(pending_silent)
        settings = self._main.settings_panel
        set_history_store = getattr(settings, "set_history_store", None)
        if callable(set_history_store):
            set_history_store(self._history)
        settings.set_pending_segment_counter(self._discardable_segment_count)
        set_hk_diag = getattr(settings, "set_hotkey_diagnostics_provider", None)
        hk_snap = getattr(self._hotkey_mgr, "diagnostics_snapshot", None)
        if callable(set_hk_diag) and callable(hk_snap):
            set_hk_diag(hk_snap)
        settings.set_recording_busy_checker(self._recording_blocks_mic_test)
        # Single-shot holds and live meetings defer settings without dropping speech;
        # continuous mode drops only what _discardable_segment_count reports.
        for name, checker in (
            ("set_capture_active_checker", self._capture_or_processing_active),
            ("set_preserves_pending_checker", self._preserves_pending_on_settings_change),
        ):
            setter = getattr(settings, name, None)
            if callable(setter):
                setter(checker)
        closed_first = getattr(self._main, "closed_to_tray_first_time", None)
        if closed_first is not None and hasattr(closed_first, "connect"):
            closed_first.connect(
                lambda: self._tray.showMessage(
                    "SayInk",
                    "SayInk 仍在后台运行，按快捷键即可随时语音输入。",
                    QSystemTrayIcon.MessageIcon.Information,
                    4000,
                )
            )
        settings.hotkey_updated.connect(self._on_hotkey_updated)
        extra_hk = getattr(settings, "extra_hotkeys_updated", None)
        if extra_hk is not None and hasattr(extra_hk, "connect"):
            extra_hk.connect(self._on_extra_hotkeys_updated)
        settings.settings_changed.connect(self._on_settings_changed)
        settings.audio_options_changed.connect(self._apply_audio_options)
        settings.usage_hint_changed.connect(
            lambda: self._floating.set_esc_stops_continuous(
                self._config.get("audio.esc_stops_continuous", True)
            )
        )
        settings.auto_start_changed.connect(self._on_auto_start_toggled)
        settings.sound_enabled_changed.connect(self._on_sound_enabled_changed)
        settings.restore_clipboard_changed.connect(self._on_restore_clipboard_changed)
        settings.models_changed.connect(self._on_models_changed)
        settings.recognition_changed.connect(self._on_recognition_settings_changed)
        settings.theme_changed.connect(self._on_theme_changed)
        settings.listen_bar_prefs_changed.connect(self._on_listen_bar_prefs_changed)
        settings.finished.connect(self._on_settings_closed)
        settings.hotkey_capture_started.connect(self._hotkey_mgr.pause)
        settings.hotkey_capture_ended.connect(self._hotkey_mgr.resume)
        settings.update_check_requested.connect(
            lambda: self._updates.check(interactive=True)
        )
        settings.update_install_requested.connect(self._updates.install)
        audio_recovery_sig = getattr(settings, "audio_recovery_requested", None)
        if audio_recovery_sig is not None and hasattr(audio_recovery_sig, "connect"):
            audio_recovery_sig.connect(self._show_audio_recovery)
        audio_cleared_sig = getattr(settings, "meeting_audio_cleared", None)
        if audio_cleared_sig is not None and hasattr(audio_cleared_sig, "connect"):
            audio_cleared_sig.connect(self._on_saved_meeting_audio_cleared)
        download_notice = getattr(settings, "download_completed_notice", None)
        if download_notice is not None:
            download_notice.connect(self._on_download_completed_notice)
        self._main.installEventFilter(self)
        self._sync_settings_runtime_status()
        return self._main

    def _visible_main_window(self):
        """Dialog owner. A prebuilt window stays hidden, and a hidden owner
        would keep the first-run questions from coming to the front."""
        window = self._safe_attr("_main")
        if window is None:
            return None
        visible = getattr(window, "isVisible", None)
        if callable(visible) and not visible():
            return None
        return window

    def _prebuild_main_window(self) -> None:
        """Build the hidden main window once model loading settles so startup stays smooth."""
        if self._main is not None or self._safe_attr("_exit_started", False):
            return
        onboarding = self._safe_attr("_onboarding")
        if getattr(onboarding, "_setup_dialog", None) is not None:
            self._later(500, self._prebuild_main_window)
            return
        defer_count = int(self._safe_attr("_prebuild_defer_count", 0) or 0)
        recognizer = self._safe_attr("_recognizer")
        is_loading = bool(getattr(recognizer, "is_loading", False)) is True
        if is_loading and defer_count < 40:
            self._prebuild_defer_count = defer_count + 1
            self._later(500, self._prebuild_main_window)
            return
        self._prebuild_defer_count = 0
        self._ensure_main_window()

    def _reload_presented_settings(self, window) -> None:
        panel = getattr(window, "settings_panel", None)
        reload = getattr(panel, "reload_settings", None)
        if not callable(reload):
            return
        try:
            reload(refresh_devices=False, heavy=False)
        except TypeError:
            reload()
        self._sync_deferred_settings_notice(self._reload_coordinator().pending_apply_notice)

    def _dismiss_passive_floating_for_main_window(self) -> None:
        floating = self._safe_attr("_floating")
        if floating is None:
            return
        hide_passive = getattr(floating, "hide_passive_overlay", None)
        if callable(hide_passive):
            hide_passive()
            return
        if not self._capture_open() and not self._meeting_active():
            dismiss = getattr(floating, "dismiss_if_idle", None)
            if callable(dismiss):
                dismiss()

    @staticmethod
    def _is_win32_tray_shell_foreground() -> bool:
        if sys.platform != "win32":
            return False
        try:
            import ctypes

            user32 = ctypes.windll.user32
            fg = user32.GetForegroundWindow()
            if not fg:
                return True
            buf = ctypes.create_unicode_buffer(96)
            user32.GetClassNameW(fg, buf, len(buf))
            cls_name = buf.value
            return cls_name in {
                "Shell_TrayWnd",
                "Shell_SecondaryTrayWnd",
                "NotifyIconOverflowWindow",
                "TopLevelWindowForOverflowXamlIsland",
            } or cls_name.endswith("TrayIconMessageWindowClass")
        except Exception:
            return False

    def _should_toggle_hide_main_window(self, window) -> bool:
        if window is None:
            return False
        is_visible = getattr(window, "isVisible", None)
        if not callable(is_visible) or is_visible() is not True:
            return False
        is_minimized = getattr(window, "isMinimized", None)
        if callable(is_minimized) and is_minimized() is True:
            return False
        if QApplication.activeWindow() is window:
            return True
        deactivated_at = float(self._safe_attr("_main_deactivated_at", 0.0) or 0.0)
        if deactivated_at > 0.0 and (time.monotonic() - deactivated_at) < 0.45:
            if self._is_win32_tray_shell_foreground():
                return True
        return False

    def _on_tray_wake(self) -> None:
        if self._safe_attr("_exit_started", False):
            return
        main = self._safe_attr("_main")
        if self._should_toggle_hide_main_window(main):
            main.hide()
            return
        target_page: str | None = None
        meeting = self._meeting_or_none()
        if self._meeting_active() or bool(getattr(meeting, "importing_media", False)):
            target_page = "meeting"
        self._show_main_window(target_page)

    def _show_main_window(self, page: str | None = None):
        if self._safe_attr("_exit_started", False):
            return
        if sys.platform == "win32":
            from sayink.ui.tray_icon import in_win32_input_sync_call

            if in_win32_input_sync_call():
                self._later(0, lambda p=page: self._show_main_window(p))
                return
        window = self._ensure_main_window()
        if window is None:
            return
        if page:
            window.show_page(page)
        self._dismiss_passive_floating_for_main_window()
        # Paint the window before refreshing settings. A hidden reload is what
        # made the first open wait, then appear.
        from sayink.ui.tray_icon import _hide_tray_message_window

        _hide_tray_message_window()
        win_state_fn = getattr(window, "windowState", None)
        set_state_fn = getattr(window, "setWindowState", None)
        if callable(win_state_fn) and callable(set_state_fn):
            try:
                cur_state = win_state_fn()
                if cur_state & Qt.WindowState.WindowMinimized:
                    set_state_fn(cur_state & ~Qt.WindowState.WindowMinimized)
            except Exception:
                pass
        window.show()
        window.raise_()
        window.activateWindow()
        self._main_presented = True
        if page == "history" or (not page and window.current_page() == "history"):
            window.history_panel.refresh()
        self._reload_presented_settings(window)
        self._sync_settings_runtime_status()
        self._updates.sync_status()

    def _note_main_before_tray_menu(self) -> None:
        main = self._main
        active = QApplication.activeWindow()
        self._restore_main_after_menu = bool(
            main is not None and main.isVisible() and active is main
        )

    def _restore_main_after_tray_menu(self) -> None:
        if not self._restore_main_after_menu:
            return
        self._restore_main_after_menu = False
        self._later(0, self._reactivate_main_window)

    def _reactivate_main_window(self) -> None:
        main = self._main
        if main is None or not main.isVisible():
            return
        main.raise_()
        main.activateWindow()
        app = QApplication.instance()
        if app is not None and app.overrideCursor() is not None:
            app.restoreOverrideCursor()

    def show_main_window(self) -> None:
        self._show_main_window(None)

    def _show_settings(self):
        self._show_main_window(None)

    def _show_history_window(self):
        self._show_main_window("history")

    def _show_meeting_window(self):
        self._show_main_window("meeting")

    def eventFilter(self, obj, event):
        if obj is getattr(self, "_main", None):
            etype = event.type()
            if etype == QEvent.Type.Hide:
                self._main_deactivated_at = 0.0
                self._on_settings_closed()
            elif etype == QEvent.Type.WindowActivate:
                self._main_deactivated_at = 0.0
            elif etype == QEvent.Type.WindowDeactivate:
                self._main_deactivated_at = time.monotonic()
        return super().eventFilter(obj, event)

    def _on_settings_closed(self):
        settings = self._settings_widget()
        if settings is not None:
            settings.cancel_hotkey_capture()
        self._hotkey_mgr.resume()
        self._update_tray_models()

    def _on_download_completed_notice(self, text: str) -> None:
        if not text:
            return
        main = self._safe_attr("_main")
        if main is None or not main.isVisible():
            tray = self._safe_attr("_tray")
            if tray is not None:
                tray.showMessage("SayInk", text, QSystemTrayIcon.MessageIcon.Information, 4000)

    def _on_hotkey_updated(self, new_hotkey: str):
        self._hotkey_mgr.update_hotkey(new_hotkey)

    def _on_models_changed(self):
        """Keep current speech intact; apply the latest settings when idle."""
        self._reload_coordinator().on_models_changed()
        settings = self._settings_widget()
        if settings is not None:
            rebuild = getattr(settings, "_rebuild_model_cards", None)
            if callable(rebuild):
                rebuild()
            refresh_about = getattr(settings, "_refresh_about_info", None)
            if callable(refresh_about):
                refresh_about()

    def _apply_pending_recognition_settings(self) -> None:
        self._reload_coordinator().apply_pending_recognition_settings()

    def _on_recognition_settings_changed(self):
        """Glossary / language / VAD / speaker settings changed: apply only the
        affected subsystem so glossary edits do not rebuild VAD or CAM++."""
        self._reload_coordinator().on_recognition_settings_changed()

    def _on_theme_changed(self, mode: str):
        """Apply appearance without reconfiguring STT / audio."""
        self.apply_appearance_theme(mode)

    def _apply_listen_bar_preferences(self) -> None:
        floating = getattr(self, "_floating", None)
        config = getattr(self, "_config", None)
        if floating is None or config is None:
            return
        floating.set_placement_preference(
            config.get("appearance.listen_bar_placement", "auto")
        )
        saved = config.get("appearance.listen_bar_position", {})
        floating.set_saved_positions(saved if isinstance(saved, dict) else {})
        floating.set_autohide(bool(config.get("appearance.listen_bar_autohide", True)))

    def _on_listen_bar_prefs_changed(self) -> None:
        self._apply_listen_bar_preferences()
        floating = getattr(self, "_floating", None)
        reposition = getattr(floating, "reposition_for_preference", None)
        if callable(reposition):
            reposition()

    def _on_listen_bar_position_committed(self, payload: dict) -> None:
        if not isinstance(payload, dict):
            return
        screen = str(payload.get("screen") or "")
        if not screen:
            return
        try:
            entry = {
                "rel_x": float(payload["rel_x"]),
                "rel_y": float(payload["rel_y"]),
                "anchor": payload.get("anchor") if payload.get("anchor") in ("top", "bottom") else "top",
            }
        except (KeyError, TypeError, ValueError):
            return
        current = self._config.get("appearance.listen_bar_position", {})
        positions = dict(current) if isinstance(current, dict) else {}
        positions[screen] = entry
        self._config.set("appearance.listen_bar_position", positions)
        self._config.set("appearance.listen_bar_placement", "last")
        self._floating.set_saved_positions(positions)
        self._floating.set_placement_preference("last")
        main = getattr(self, "_main", None)
        panel = getattr(main, "settings_panel", None) if main is not None else None
        if panel is not None and hasattr(panel, "set_listen_bar_placement"):
            panel.set_listen_bar_placement("last")

    def _on_listen_bar_placement_reset(self) -> None:
        self._config.set("appearance.listen_bar_placement", "auto")
        self._floating.set_placement_preference("auto")
        main = getattr(self, "_main", None)
        panel = getattr(main, "settings_panel", None) if main is not None else None
        if panel is not None and hasattr(panel, "set_listen_bar_placement"):
            panel.set_listen_bar_placement("auto")

    def apply_appearance_theme(self, mode: str | None = None) -> None:
        from PyQt6.QtWidgets import QApplication
        from sayink.ui.theme import apply_theme

        config = self._safe_attr("_config")
        theme_mode = "dark"
        if mode is not None:
            theme_mode = mode
        elif config is not None:
            theme_mode = config.get("appearance.theme_mode", "dark")

        surfaces = [
            surface
            for attr in ("_main", "_floating", "_tray", "_recovery_dialog")
            if (surface := self._safe_attr(attr)) is not None
        ]
        seen_ids = {id(s) for s in surfaces}
        main = self._safe_attr("_main")
        if main is not None:
            for child_attr in (
                "settings_panel",
                "history_panel",
                "meeting_panel",
                "_settings",
                "_history",
                "_meeting",
            ):
                child = getattr(main, child_attr, None)
                if (
                    child is not None
                    and id(child) not in seen_ids
                    and callable(getattr(child, "reapply_theme", None))
                ):
                    seen_ids.add(id(child))
                    surfaces.append(child)
        qapp = QApplication.instance()
        if qapp is not None:
            top_level_fn = getattr(qapp, "topLevelWidgets", None)
            for widget in (top_level_fn() if callable(top_level_fn) else ()):
                if (
                    widget is not None
                    and id(widget) not in seen_ids
                    and callable(getattr(widget, "reapply_theme", None))
                ):
                    seen_ids.add(id(widget))
                    surfaces.append(widget)
        apply_theme(qapp, mode=theme_mode, surfaces=surfaces)
        onb = self._safe_attr("_onboarding")
        refresh_onb = getattr(onb, "refresh_theme", None) if onb is not None else None
        if callable(refresh_onb):
            refresh_onb()

    def _on_extra_hotkeys_updated(self) -> None:
        update_paste = getattr(self._hotkey_mgr, "update_paste_last_hotkey", None)
        if callable(update_paste):
            update_paste(str(self._config.get("audio.paste_last_hotkey", "") or ""))
        update_rewrite = getattr(self._hotkey_mgr, "update_rewrite_hotkey", None)
        if callable(update_rewrite):
            update_rewrite(str(self._config.get("audio.rewrite_hotkey", "") or ""))

    def _on_settings_changed(self):
        self._reload_coordinator().on_settings_changed()

    def _has_active_transcribe_workers(self) -> bool:
        transcribe_workers = getattr(self._recognizer, "running_transcribe_workers", None)
        if isinstance(transcribe_workers, (list, tuple)):
            return any(w.isRunning() for w in transcribe_workers)
        if getattr(self._recognizer, "is_silent_loading", False) is True:
            return False
        return any(w.isRunning() for w in getattr(self._recognizer, "running_workers", ()))

    def _on_meeting_audio_backfilled(self, meeting_id: str, _count: int = 0) -> None:
        emit = getattr(self._meeting, "meeting_changed", None)
        if emit is not None and meeting_id:
            emit.emit(str(meeting_id))

    def _on_saved_meeting_audio_cleared(self) -> None:
        meeting = self._safe_attr("_meeting")
        if meeting is not None and hasattr(meeting, "clear_all_saved_meeting_audio"):
            meeting.clear_all_saved_meeting_audio()
        main = self._safe_attr("_main")
        mp = getattr(main, "meeting_page", None) if main is not None else None
        inv = getattr(mp, "invalidate_local_audio_caches", None)
        if callable(inv):
            inv()

    def _show_audio_recovery(self):
        silent_unready = (
            getattr(self._recognizer, "is_silent_loading", False) is True
            and not self._recognizer.is_ready
        )
        if (self._recorder.is_recording or self._pipeline_busy()
                or bool(getattr(self._meeting, "importing_media", False))
                or self._segment_queue or self._meeting_active()
                or getattr(self._recorder, "storage_busy", False) is True
                or self._recognizer.is_loading or silent_unready or self._has_active_transcribe_workers()):
            self._tray.showMessage("SayInk", "请先结束当前录音，并等待已录内容处理完成。",
                                   QSystemTrayIcon.MessageIcon.Information, 5000)
            return
        from sayink.ui.audio_recovery_dialog import AudioRecoveryDialog
        # The modal dialog temporarily owns the same resident native decoder.
        # Hotkeys cannot start a second decode while recovery is running.
        self._recovery_busy = True
        dialog = None
        try:
            applied = self.applied_recognition_settings
            dialog = AudioRecoveryDialog(
                self._config.config_dir / "audio-recovery",
                recognizer=self._recognizer._recognizer if self._recognizer.is_ready else None,
                vad=applied.vad,
                vad_path=self._aux_model_path(AUX_MODEL_SILERO_VAD),
                quiet=applied.quiet_speech_mode,
                glossary=applied.glossary,
                decode_lock=getattr(self._recognizer, "_decode_lock", None),
                recognizer_getter=lambda: (
                    self._recognizer._recognizer if self._recognizer.is_ready else None
                ),
                config=self._config,
                parent=self._safe_attr("_main") or self._settings_widget(),
            )
            self._recovery_dialog = dialog
            backfilled = getattr(dialog, "meeting_backfilled", None)
            if backfilled is not None:
                backfilled.connect(self._on_meeting_audio_backfilled)
            dialog.exec()
        finally:
            self._recovery_dialog = None
            retire_modal_dialog(dialog)
            self._recovery_busy = False
            if not self._exit_started:
                self._reload_coordinator().resume_after_recovery()

    def _on_tray_model_switch(self, model_id: str):
        self._reload_coordinator().on_tray_model_switch(model_id)
        settings = self._settings_widget()
        if settings is not None:
            rebuild = getattr(settings, "_rebuild_model_cards", None)
            if callable(rebuild):
                rebuild()
            refresh_about = getattr(settings, "_refresh_about_info", None)
            if callable(refresh_about):
                refresh_about()

    def _update_tray_models(self):
        self._reload_coordinator().update_tray_models()

    def _on_auto_start_toggled(self, enabled: bool):
        self._config.set("auto_start", enabled)
        self._tray.set_auto_start(enabled)
        # The tray toggle and the settings row are the same switch; keep the
        # visible row in step instead of waiting for the next window show.
        settings = self._settings_widget()
        if settings is not None and hasattr(settings, "set_auto_start"):
            settings.set_auto_start(enabled)
        self._setup_auto_start(enabled)

    def _on_sound_enabled_changed(self, enabled: bool):
        self._config.set("sound_enabled", enabled)
        self._sound.enabled = enabled

    def _on_restore_clipboard_changed(self, enabled: bool):
        self._paster.restore_clipboard = enabled

    def _setup_auto_start(self, enabled: bool):
        if sys.platform != "win32":
            return
        try:
            import winreg
            key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
            app_name = "SayInk"

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
                if enabled:
                    winreg.SetValueEx(
                        key, app_name, 0, winreg.REG_SZ, auto_start_command()
                    )
                else:
                    try:
                        winreg.DeleteValue(key, app_name)
                    except FileNotFoundError:
                        pass
        except Exception as e:
            log.warning("设置开机自启失败: %s", e)

    # ── Lifecycle ─────────────────────────────────────

    def _quit(self):
        if self._exit_started or not self._confirm_exit():
            return
        self._finish_quit()

    def _unsaved_meeting_draft(self) -> str | None:
        panel = getattr(self._main, "meeting_panel", None) if self._main is not None else None
        report = getattr(panel, "unsaved_exit_draft", None)
        if not callable(report):
            return None
        draft = report()
        # Only a real leftover string blocks exit. A missing panel must not.
        return draft if isinstance(draft, str) and draft else None

    def _has_active_minutes_generation(self) -> bool:
        meeting = self._meeting_or_none()
        if meeting is None:
            return False
        if bool(getattr(meeting, "is_generating", False)):
            return True
        workers = getattr(meeting, "running_workers", ()) or ()
        return any(getattr(w, "isRunning", lambda: False)() for w in workers)

    def _generating_refinement(self) -> bool:
        meeting = self._meeting_or_none()
        template_id = str(getattr(meeting, "generating_template_id", "") or "") if meeting is not None else ""
        if not template_id:
            return False
        from sayink.minutes_prompts import get_template

        custom = self._config.get("meeting.custom_templates", []) or []
        try:
            return bool(get_template(template_id, custom if isinstance(custom, list) else []).is_refinement)
        except Exception:
            return False

    def _has_active_model_downloads(self) -> bool:
        settings = self._settings_widget()
        if settings is not None:
            dl_workers = getattr(settings, "_dl_workers", None)
            if isinstance(dl_workers, dict) and any(
                getattr(w, "isRunning", lambda: False)() for w in dl_workers.values()
            ):
                return True
        meeting_dl = self._safe_attr("_meeting_start_downloads")
        if meeting_dl is not None and bool(getattr(meeting_dl, "running", False)):
            return True
        main = self._safe_attr("_main")
        if main is not None:
            mp = getattr(main, "meeting_panel", None)
            if mp is not None and any(
                getattr(w, "isRunning", lambda: False)()
                for w in (getattr(mp, "running_workers", ()) or ())
            ):
                return True
        onboarding = self._safe_attr("_onboarding")
        if onboarding is not None and any(
            getattr(w, "isRunning", lambda: False)()
            for w in (getattr(onboarding, "running_workers", ()) or ())
        ):
            return True
        return False

    def _confirm_unsaved_history_inline_edit(self, *, install_update: bool = False) -> bool:
        main = self._safe_attr("_main")
        history_panel = getattr(main, "history_panel", None) if main is not None else None
        if history_panel is None:
            return True
        has_unsaved_fn = getattr(history_panel, "has_unsaved_inline_edit", None)
        has_unsaved = (
            bool(has_unsaved_fn())
            if callable(has_unsaved_fn)
            else bool(getattr(history_panel, "_editing_session", False))
        )
        if not has_unsaved:
            return True
        try_leave_fn = getattr(history_panel, "try_leave", None)
        if callable(try_leave_fn) and try_leave_fn():
            return True
        self._exit_dialog_open = True
        try:
            parent = main if main is not None and main.isVisible() else None
            box = QMessageBox(parent)
            box.setWindowTitle("安装更新" if install_update else "退出 SayInk")
            box.setIcon(QMessageBox.Icon.Warning)
            box.setText("历史记录修改尚未保存")
            box.setInformativeText(
                "历史记录中的内联修改未能保存。可以返回继续编辑，或放弃这次修改并安装更新。"
                if install_update
                else "历史记录中的内联修改未能保存。可以返回继续编辑，或放弃这次修改并退出。"
            )
            back = box.addButton("返回编辑", QMessageBox.ButtonRole.RejectRole)
            discard = box.addButton(
                "放弃修改并安装更新" if install_update else "放弃修改并退出",
                QMessageBox.ButtonRole.DestructiveRole,
            )
            box.setDefaultButton(back)
            box.setEscapeButton(back)
            try:
                box.exec()
                discarded = box.clickedButton() == discard
            finally:
                retire_modal_dialog(box)
            if discarded:
                return True
            if main is not None and not main.isVisible():
                self._show_main_window("history")
            return False
        finally:
            self._exit_dialog_open = False

    def _confirm_exit(self, *, install_update: bool = False) -> bool:
        """Never silently discard captured or in-flight speech on exit."""
        if self._exit_dialog_open:
            return False
        if not self._confirm_unsaved_history_inline_edit(install_update=install_update):
            return False
        draft = self._unsaved_meeting_draft()
        if draft:
            self._exit_dialog_open = True
            try:
                main = self._safe_attr("_main")
                parent = main if main is not None and main.isVisible() else None
                box = QMessageBox(parent)
                box.setWindowTitle("安装更新" if install_update else "退出 SayInk")
                box.setIcon(QMessageBox.Icon.Warning)
                box.setText("有修改尚未保存")
                box.setInformativeText(
                    "纪要或会中笔记没能写入。可以返回继续编辑，或放弃这次修改并安装更新。"
                    if install_update
                    else "纪要或会中笔记没能写入。可以返回继续编辑，或放弃这次修改并退出。"
                )
                back = box.addButton("返回编辑", QMessageBox.ButtonRole.RejectRole)
                discard = box.addButton(
                    "放弃修改并安装更新" if install_update else "放弃修改并退出",
                    QMessageBox.ButtonRole.DestructiveRole,
                )
                box.setDefaultButton(back)
                box.setEscapeButton(back)
                try:
                    box.exec()
                    if box.clickedButton() != discard:
                        return False
                finally:
                    retire_modal_dialog(box)
            finally:
                self._exit_dialog_open = False
        meeting_live = self._meeting_active()
        minutes_busy = self._has_active_minutes_generation()
        download_busy = self._has_active_model_downloads()
        recording_or_pipeline_busy = bool(
            self._recorder.is_recording
            or self._recorder.is_continuous
            or self._pipeline_busy()
            or bool(getattr(self._meeting, "importing_media", False))
            or self._segment_queue
        )
        unsaved_output = list(getattr(self._output_pipeline(), "unsaved_records", []) or [])
        unsaved_media = bool(getattr(self._meeting, "has_unsaved_media", lambda: False)())
        pending = (
            meeting_live
            or recording_or_pipeline_busy
            or minutes_busy
            or download_busy
            or bool(unsaved_output)
            or unsaved_media
        )
        if not pending:
            return True
        self._exit_dialog_open = True
        try:
            main = self._safe_attr("_main")
            parent = main if main is not None and main.isVisible() else None
            box = QMessageBox(parent)
            box.setWindowTitle("安装更新" if install_update else "退出 SayInk")
            box.setIcon(QMessageBox.Icon.Question)
            if meeting_live:
                box.setText("会议记录仍在进行")
                box.setInformativeText(
                    "已识别的文字稿已保存；立即退出会丢弃尚未识别的语音，"
                    "这场会议将标记为「已中断」，之后仍可生成纪要。\n"
                    "建议返回应用，先结束会议再退出。"
                )
            elif (
                bool(getattr(self._meeting, "importing_media", False))
                and not self._recorder.is_recording
                and not self._recorder.is_continuous
                and not self._segment_queue
            ):
                box.setText("音视频仍在导入")
                box.setInformativeText(
                    "立即退出会停在当前这段之后。已经识别的文字会保留为已中断的会议，剩下的不再识别。\n"
                    "可以返回应用，等导入完成或先取消导入再退出。"
                )
            elif unsaved_media:
                box.setText("导入结果还没写入")
                box.setInformativeText(
                    "音视频已经识别完，但结果还没保存到会议。立即退出会丢掉这次识别。\n"
                    "可以返回应用，先重试保存或明确放弃。"
                )
            elif unsaved_output:
                box.setText("有转写还没保存到历史")
                box.setInformativeText(
                    "识别结果还在等待写入历史。立即退出会丢掉这些文字。\n"
                    "可以返回应用，先复制原文或重试保存。"
                )
            elif recording_or_pipeline_busy:
                box.setText("仍在录音或有转写尚未完成")
                box.setInformativeText(
                    "立即退出会丢弃尚未识别、润色或输出的内容。\n"
                    "可以返回应用，结束监听并等待处理完成后再退出。"
                )
            elif minutes_busy:
                refining = self._generating_refinement()
                noun = "原文精整" if refining else "会议纪要"
                box.setText(f"{noun}正在生成" if not refining else "原文正在精整")
                box.setInformativeText(
                    f"后台正在生成{noun}；立即退出会暂停这次生成，下次启动后会自动继续，已完成的分段会保留。\n"
                    f"也可以等待{noun}完成后再退出。"
                )
            else:
                box.setText("模型下载仍在进行")
                box.setInformativeText(
                    "后台正在下载语音模型；立即退出会中断下载，已下载分片在下次继续时可复用。\n"
                    "可以返回等待下载完成，或中断下载并退出。"
                )
            # Only resumable background work is left: leaving keeps the progress, so it is not destructive.
            resumable_only = not (
                meeting_live or recording_or_pipeline_busy or bool(unsaved_output) or unsaved_media
                or bool(getattr(self._meeting, "importing_media", False))
            )
            back = box.addButton("返回继续处理", QMessageBox.ButtonRole.RejectRole)
            if resumable_only:
                discard = box.addButton("暂停并退出", QMessageBox.ButtonRole.AcceptRole)
            else:
                discard = box.addButton("放弃并退出", QMessageBox.ButtonRole.DestructiveRole)
            box.setDefaultButton(back)
            box.setEscapeButton(back)
            try:
                box.exec()
                return box.clickedButton() == discard
            finally:
                retire_modal_dialog(box)
        finally:
            self._exit_dialog_open = False

    def _release_instance_lock_once(self) -> None:
        if self._safe_attr("_instance_lock_released", False):
            return
        self._instance_lock_released = True
        releaser = self._safe_attr("_on_release_instance_lock")
        if callable(releaser):
            try:
                releaser()
            except Exception:
                log.exception("提前释放单实例锁失败")

    def _finalize_quit_persistence(self) -> None:
        """Close HistoryStore and flush Config only after storage and workers finish draining."""
        if self._safe_attr("_quit_persistence_finalized", False):
            return
        self._quit_persistence_finalized = True
        try:
            from PyQt6.QtCore import QCoreApplication

            if QCoreApplication.instance() is not None:
                QCoreApplication.sendPostedEvents(None, int(QEvent.Type.MetaCall.value))
        except Exception:
            log.debug("退出前派发待处理跨线程信号失败", exc_info=True)
        history = self._safe_attr("_history")
        close_history = getattr(history, "close", None)
        if callable(close_history):
            close_history()
        config = self._safe_attr("_config")
        if isinstance(config, _ConfigRules):
            config.save_if_dirty()
        else:
            save_config = getattr(config, "save_immediate", None)
            if callable(save_config):
                save_config()

    def _flush_open_ui_before_shutdown(self) -> None:
        main = self._safe_attr("_main")
        if main is None:
            return
        history_panel = getattr(main, "history_panel", None)
        if history_panel is not None:
            has_unsaved_fn = getattr(history_panel, "has_unsaved_inline_edit", None)
            has_unsaved = (
                bool(has_unsaved_fn())
                if callable(has_unsaved_fn)
                else bool(getattr(history_panel, "_editing_session", False))
            )
            try_leave_fn = getattr(history_panel, "try_leave", None)
            if has_unsaved and callable(try_leave_fn):
                try:
                    try_leave_fn()
                except Exception:
                    log.debug("退出前保存历史内联编辑失败", exc_info=True)
            flush_del = getattr(history_panel, "flush_pending_delete", None)
            if callable(flush_del):
                flush_del()
        panel = getattr(main, "meeting_panel", None)
        flush_all = getattr(panel, "flush_all_drafts", None)
        if callable(flush_all):
            try:
                flush_all(sync=True)
            except TypeError:
                flush_all()
        else:
            flush_notes = getattr(panel, "flush_pending_user_notes", None)
            if callable(flush_notes):
                flush_notes()
            flush_title = getattr(panel, "_flush_bound_title", None)
            if callable(flush_title):
                try:
                    flush_title(sync=True)
                except TypeError:
                    flush_title()
            save_rec_notes = getattr(panel, "_save_record_notes", None)
            if callable(save_rec_notes):
                save_rec_notes()

    def commit_session_data(self) -> None:
        """Synchronously flush open edits, HistoryStore, and dirty Config on OS shutdown."""
        if self._safe_attr("_quit_persistence_finalized", False):
            return
        self._exit_started = True
        try:
            self._flush_open_ui_before_shutdown()
            meeting = self._safe_attr("_meeting")
            shutdown_meeting = getattr(meeting, "shutdown", None)
            if callable(shutdown_meeting):
                shutdown_meeting(wait_ms=0)
            recorder = self._safe_attr("_recorder")
            if recorder is not None:
                if getattr(recorder, "is_continuous", False):
                    recorder.stop_continuous()
                elif getattr(recorder, "is_recording", False):
                    recorder.cancel()
        except Exception:
            log.debug("会话结束前冲刷界面或录音缓存失败", exc_info=True)
        self._finalize_quit_persistence()
        self._release_instance_lock_once()

    def quit_for_external_request(self) -> None:
        """Non-interactive graceful quit triggered via wake pipe (e.g. installer/reinstall)."""
        if self._safe_attr("_exit_started", False):
            return
        self._flush_open_ui_before_shutdown()
        self._finish_quit()

    def _finish_quit(self):
        """Release resources after the user has accepted any pending loss."""
        if self._exit_started:
            return
        self._exit_started = True
        self._quit_drain_deadline = None
        self._quit_persistence_finalized = False
        from sayink.ui.theme import unwatch_system_color_scheme

        unwatch_system_color_scheme()
        recovery = self._safe_attr("_recovery_dialog")
        if recovery is not None:
            recovery.cancel_processing()
        self._clear_queued_audio()
        self._output_pipeline().stage = OutputStage.IDLE
        log.info("SayInk 正在退出...")
        for timer in self.findChildren(QTimer):
            timer.stop()
        self._stop_continuous_listening()
        panel = getattr(self._main, "meeting_panel", None) if self._main is not None else None
        flush_notes = getattr(panel, "flush_pending_user_notes", None)
        if callable(flush_notes):
            flush_notes()
        flush_title = getattr(panel, "_flush_bound_title", None)
        if callable(flush_title):
            try:
                flush_title(sync=True)
            except TypeError:
                flush_title()
        save_rec_notes = getattr(panel, "_save_record_notes", None)
        if callable(save_rec_notes):
            save_rec_notes()
        cleanup = getattr(panel, "cleanup", None)
        if callable(cleanup):
            cleanup()
        else:
            cleanup_temp = getattr(getattr(panel, "_audio_player", None), "cleanup_temp_files", None)
            if callable(cleanup_temp):
                cleanup_temp()
        self._meeting.shutdown(wait_ms=0)
        self._cached_media_import_recognizer = None
        self._hotkey_mgr.stop()
        if self._recorder.is_recording:
            self._recorder.cancel()

        settings = self._settings_widget()
        if settings is not None:
            settings.cancel_all_downloads()
        meeting_start_downloads = self._safe_attr("_meeting_start_downloads")
        if meeting_start_downloads is not None:
            meeting_start_downloads.cancel()
        if self._main is not None:
            cancel_meeting_dl = getattr(self._main.meeting_panel, "cancel_downloads", None)
            if callable(cancel_meeting_dl):
                cancel_meeting_dl()
            self._main.hide()

        if self._main is not None:
            self._main.history_panel.flush_pending_delete()
        self._recognizer.shutdown(wait_ms=0)
        self._polisher.cancel()
        # Paste and clipboard-restore timers belong to TextPaster, not this
        # window, so stopping child QTimers does not drop a queued Ctrl+V.
        self._paster.cancel()
        self._updates.shutdown()
        onb = self._safe_attr("_onboarding")
        if onb is not None and callable(getattr(onb, "shutdown", None)):
            onb.shutdown()
        snd = self._safe_attr("_sound")
        if snd is not None and callable(getattr(snd, "shutdown", None)):
            snd.shutdown()
        self._tray.hide()
        self._complete_quit_when_idle()

    def _check_quit_drain_deadline(self) -> tuple[bool, float]:
        now = time.monotonic()
        timeout_s = float(
            self._safe_attr("_quit_drain_timeout_s", QUIT_NATIVE_DRAIN_TIMEOUT_S)
        )
        deadline = self._safe_attr("_quit_drain_deadline")
        if deadline is None:
            deadline = now + max(0.0, timeout_s)
            self._quit_drain_deadline = deadline
        return now >= deadline, timeout_s

    def _complete_quit_when_idle(self):
        recorder = self._safe_attr("_recorder")
        if getattr(recorder, "storage_busy", False) is True:
            expired, timeout_s = self._check_quit_drain_deadline()
            if not expired:
                self._later(QUIT_POLL_MS, self._complete_quit_when_idle)
                return
            log.warning(
                "退出等待录音缓存落盘超时（%.1fs），强制结束进程",
                timeout_s,
            )
            self._finalize_quit_persistence()
            self._release_instance_lock_once()
            QApplication.quit()
            _force_process_exit(0)
            return
        meeting = self._safe_attr("_meeting")
        meeting_workers = [
            worker
            for worker in (getattr(meeting, "running_workers", ()) or ())
            if isinstance(worker, QThread) and worker.isRunning()
        ]
        updating_to_installer = bool(self._safe_attr("_updating_to_installer", False))
        owners = [self._recognizer, self._polisher, meeting, self._updates, self._settings_widget()]
        owners.extend(
            (
                self._safe_attr("_recovery_dialog"),
                self._safe_attr("_meeting_start_downloads"),
                self._safe_attr("_onboarding"),
            )
        )
        if self._main is not None:
            owners.append(self._main.meeting_panel)
            owners.append(getattr(self._main, "history_panel", None))
        # Native model loading and in-flight import/minutes workers cannot safely be
        # force-terminated; keep HistoryStore open until running_workers drain.
        pending = [worker for owner in owners if owner is not None
                   for worker in getattr(owner, "running_workers", ())
                   if isinstance(worker, QThread) and worker.isRunning()]
        if pending:
            if not updating_to_installer and not meeting_workers:
                cfg = self._safe_attr("_config")
                if isinstance(cfg, _ConfigRules):
                    cfg.save_if_dirty()
                self._release_instance_lock_once()
            expired, timeout_s = self._check_quit_drain_deadline()
            if not expired:
                self._later(QUIT_POLL_MS, self._complete_quit_when_idle)
                return
            log.warning(
                "退出等待后台工作线程超时（%.1fs，仍有 %d 个线程运行中），强制结束进程",
                timeout_s,
                len(pending),
            )
            self._finalize_quit_persistence()
            self._release_instance_lock_once()
            QApplication.quit()
            _force_process_exit(0)
            return
        self._finalize_quit_persistence()
        self._release_instance_lock_once()
        QApplication.quit()

    def start(self, *, show_main: bool = False):
        self._hotkey_mgr.start()
        from sayink.audio_recovery import recordings
        interrupted = [item for item in recordings(self._config.config_dir / "audio-recovery")
                       if not item.metadata.get("complete")]
        extra_infos: list[str] = []
        if interrupted:
            extra_infos.append(
                f"发现 {len(interrupted)} 段可恢复录音。请到通用 → 会议默认设置 → 查看 / 恢复未完成录音。"
            )
        self._show_history_startup_notice(extra_infos)
        self._meeting.mark_interrupted()
        self._meeting.resume_generation_queue()
        self._enqueue_history_cleanup()
        self._later(UPDATE_CHECK_STARTUP_DELAY_MS, self._updates.maybe_auto_check)
        self._onboarding.schedule(self._recognizer.ready, show_main_planned=show_main)
        if show_main:
            self._later(0, self.show_main_window)
        else:
            # Silent / tray startup: defer hidden prebuild until model loading settles.
            self._later(250, self._prebuild_main_window)

    def _settings_widget(self):
        if self._main is not None:
            return getattr(self._main, "settings_panel", None)
        return None
