"""Inspect, export or re-transcribe opt-in local recording journals."""
import hashlib
from pathlib import Path
from dataclasses import replace
import time

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QFont, QPalette
from PyQt6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel, QListWidget,
    QPlainTextEdit, QPushButton, QVBoxLayout,
)

from sayink.asr_correction import apply_glossary_variants
from sayink.atomic_io import atomic_write_text
from sayink.audio_recovery import (
    INCOMPLETE_RETENTION_SECONDS,
    MAX_RECOVERY_BYTES,
    delete_recording,
    normalize_meeting_audio_retention_days,
    recordings,
    recovery_list_state,
)
from sayink.audio_utils import TARGET_SAMPLE_RATE
from sayink.speech_recognizer import (
    decode_asr_slice,
    normalize_asr_output,
    restore_glossary_case,
)
from sayink.vad_segmenter import SpeechSegmenter, make_speech_gate
from sayink.ui import design_tokens as tok
from sayink.ui import settings_styles
from sayink.ui.native_dialog import native_file_dialog
from sayink.ui.prompts import confirm
from sayink.ui.settings_components import ElidedComboBox, _qcolor
from sayink.ui.theme import sync_window_dark_titlebar


_ACTIVE_RECOVERY_WORKERS: set[QThread] = set()


def _track_recovery_worker(worker: QThread) -> None:
    if isinstance(worker, QThread):
        _ACTIVE_RECOVERY_WORKERS.add(worker)

        def _release(w: QThread = worker) -> None:
            _ACTIVE_RECOVERY_WORKERS.discard(w)
            w.deleteLater()

        worker.finished.connect(_release)


class RecoveryWorker(QThread):
    text_ready = pyqtSignal(str)
    segment_ready = pyqtSignal(int, int, str)
    progress = pyqtSignal(int, int)
    failed = pyqtSignal(str)

    def __init__(
        self,
        recording,
        *,
        target=None,
        recognizer=None,
        vad="energy",
        vad_path=None,
        quiet=False,
        glossary=None,
        decode_lock=None,
        recognizer_getter=None,
        min_offset_ms: int = 0,
        covered: tuple[tuple[int, int], ...] = (),
        parent=None,
    ):
        super().__init__(parent)
        self.recording = recording
        self.target = target
        self.recognizer = recognizer
        self.vad = vad
        self.vad_path = vad_path
        self.quiet = quiet
        self.glossary = list(glossary) if glossary else []
        self.decode_lock = decode_lock
        self.recognizer_getter = recognizer_getter
        self.min_offset_ms = max(0, int(min_offset_ms or 0))
        self.covered = covered
        self.skipped = 0
        self.attempted = 0
        self.cancelled = False
        self._active_quiet = False
        self._last_pct = -1

    def _report_progress(self, done: int, total: int) -> None:
        if total <= 0:
            return
        pct = min(100, int(done * 100 // total))
        if pct != self._last_pct:
            self._last_pct = pct
            self.progress.emit(min(done, total), total)

    @staticmethod
    def _slice_timing_ms(seg, audio, done_samples: int) -> tuple[int, int]:
        bounds = getattr(seg, "last_bounds", None)
        if bounds is not None and len(bounds) == 2:
            start_s, end_s = max(0, int(bounds[0])), max(0, int(bounds[1]))
            offset_ms = start_s * 1000 // TARGET_SAMPLE_RATE
            dur_ms = max(1, (end_s - start_s) * 1000 // TARGET_SAMPLE_RATE)
            return (offset_ms, dur_ms)
        dur_ms = max(1, len(audio) * 1000 // TARGET_SAMPLE_RATE)
        offset_ms = max(0, done_samples * 1000 // TARGET_SAMPLE_RATE - dur_ms)
        return (offset_ms, dur_ms)

    def run(self):
        try:
            total = max(1, int(self.recording.samples))
            if self.target is not None:
                self.recording.export_wav(
                    self.target,
                    cancelled=lambda: self.cancelled,
                    on_progress=self._report_progress,
                )
                return
            seg = SpeechSegmenter()
            seg.set_gate(make_speech_gate(self.vad, seg, model_path=self.vad_path))
            if self.quiet is None:
                self._active_quiet = None if seg.gate_name == "silero" else False
                seg.quiet_speech = self._active_quiet
            else:
                seg.quiet_speech = bool(self.quiet) and seg.gate_name == "silero"
                self._active_quiet = seg.quiet_speech
                if seg.gate_name == "silero":
                    seg.gate.input_gain = 4.0 if self.quiet else 1.0
            done = 0
            # Same 100 ms blocks as live capture; bounded to one ASR slice.
            for block in self.recording.blocks(TARGET_SAMPLE_RATE // 10):
                if self.cancelled:
                    return
                done += len(block)
                audio = seg.feed(block)
                if audio is not None:
                    off_ms, dur_ms = self._slice_timing_ms(seg, audio, done)
                    if off_ms >= self.min_offset_ms:
                        self._decode(audio, offset_ms=off_ms, duration_ms=dur_ms)
                self._report_progress(done, total)
            if not self.cancelled and (audio := seg.flush()) is not None:
                off_ms, dur_ms = self._slice_timing_ms(seg, audio, done)
                if off_ms >= self.min_offset_ms:
                    self._decode(audio, offset_ms=off_ms, duration_ms=dur_ms)
            if not self.cancelled:
                self._report_progress(total, total)
        except Exception as exc:
            self.failed.emit(str(exc))

    def _decode(self, audio, *, offset_ms: int = 0, duration_ms: int = 0):
        if self.covered and AudioRecoveryDialog._fully_covered(offset_ms, offset_ms + duration_ms, self.covered):
            self.skipped += 1
            return
        self.attempted += 1
        if self.decode_lock is not None:
            with self.decode_lock:
                active = (
                    self.recognizer_getter()
                    if callable(self.recognizer_getter)
                    else self.recognizer
                ) or self.recognizer
                text = decode_asr_slice(
                    active,
                    audio,
                    retry_empty=True,
                    cancelled=lambda: self.cancelled,
                    quiet_speech=self._active_quiet,
                )
        else:
            active = (
                self.recognizer_getter()
                if callable(self.recognizer_getter)
                else self.recognizer
            ) or self.recognizer
            text = decode_asr_slice(
                active,
                audio,
                retry_empty=True,
                cancelled=lambda: self.cancelled,
                quiet_speech=self._active_quiet,
            )
        if self.cancelled or not text:
            return
        raw_text = normalize_asr_output(text)
        if self.glossary:
            final_text = apply_glossary_variants(
                restore_glossary_case(raw_text, self.glossary),
                self.glossary,
            )
        else:
            final_text = raw_text
        if final_text:
            self.segment_ready.emit(int(offset_ms), int(duration_ms), final_text)
            self.text_ready.emit(final_text)


class AudioRecoveryDialog(QDialog):
    meeting_backfilled = pyqtSignal(str, int)

    def __init__(
        self,
        root,
        *,
        recognizer=None,
        vad="energy",
        vad_path=None,
        quiet=False,
        glossary=None,
        decode_lock=None,
        recognizer_getter=None,
        meeting_store=None,
        history_store=None,
        config=None,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("本地录音恢复")
        font = QFont(tok.UI_FONT_FAMILY)
        font.setPixelSize(tok.TYPE_BODY)
        self.setFont(font)
        self._config = config if config is not None else getattr(parent, "_config", None)
        self.root = root
        self.recognizer = recognizer
        self.vad = vad
        self.vad_path = vad_path
        self.quiet = quiet
        self.glossary = list(glossary) if glossary else []
        self.decode_lock = decode_lock
        self.recognizer_getter = recognizer_getter
        self.meeting_store, self.history_store = self._resolve_stores(
            parent, meeting_store, history_store
        )
        self.worker = None
        self._worker_failed = False
        self._busy = False
        self._decoded_key: tuple[str, str] | None = None
        self._decoded_segments: list[tuple[int, int, str]] = []
        self._decoded_partial = False
        self._pending_backfill_target: tuple[str, object, int] | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(tok.SPACE_MD, tok.SPACE_MD, tok.SPACE_MD, tok.SPACE_MD)
        layout.setSpacing(10)

        self._note_label = QLabel(self._build_retention_note_text())
        self._note_label.setWordWrap(True)
        layout.addWidget(self._note_label)

        self._empty_banner = QFrame()
        self._empty_banner.setObjectName("recoveryEmptyBanner")
        empty_banner_lay = QVBoxLayout(self._empty_banner)
        empty_banner_lay.setContentsMargins(12, 10, 12, 10)
        empty_banner_lay.setSpacing(2)
        self._empty_banner_title = QLabel("当前没有可恢复的本地录音缓存")
        self._empty_banner_title.setObjectName("recoveryEmptyBannerTitle")
        self._empty_banner_desc = QLabel(self._build_empty_banner_desc())
        self._empty_banner_desc.setObjectName("recoveryEmptyBannerDesc")
        self._empty_banner_desc.setWordWrap(True)
        empty_banner_lay.addWidget(self._empty_banner_title)
        empty_banner_lay.addWidget(self._empty_banner_desc)
        self._empty_banner.hide()
        layout.addWidget(self._empty_banner)

        self.items = QListWidget()
        self.items.setAccessibleName("可恢复录音列表")
        self._empty_list_hint = QLabel("暂无可恢复的录音记录")
        self._empty_list_hint.setObjectName("recoveryEmptyListHint")
        self._empty_list_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_list_hint.setWordWrap(False)
        self._empty_list_hint.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        items_overlay = QVBoxLayout(self.items)
        items_overlay.setContentsMargins(16, 16, 16, 16)
        items_overlay.addWidget(self._empty_list_hint, 1)
        layout.addWidget(self.items, 1)

        track_row = QHBoxLayout()
        track_row.setContentsMargins(0, 0, 0, 0)
        track_row.setSpacing(tok.SPACE_SM)
        self._track_label = QLabel("恢复音轨")
        track_row.addWidget(self._track_label)
        self.track = ElidedComboBox()
        self.track.setAccessibleName("恢复音轨")
        track_row.addWidget(self.track, 1)
        layout.addLayout(track_row)
        self.items.currentRowChanged.connect(self._update_tracks)
        self.track.currentIndexChanged.connect(lambda _idx: self._sync_backfill_btn())

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(tok.SPACE_SM)
        self.transcribe_btn = QPushButton("重新识别")
        self.transcribe_btn.setProperty("viBtn", "primarySm")
        self.backfill_btn = QPushButton("补回原会议")
        self.backfill_btn.setAccessibleName("补回原会议")
        self.backfill_btn.setProperty("viBtn", "ghostSm")
        self.backfill_btn.setToolTip("检查当前音轨，补回原会议缺失的段落。已有内容不会被覆盖。")
        self.backfill_btn.hide()
        self.export_btn = QPushButton("导出 WAV")
        self.export_btn.setProperty("viBtn", "ghostSm")
        self.stop_btn = QPushButton("停止")
        self.stop_btn.setProperty("viBtn", "ghostSm")
        self.delete_btn = QPushButton("删除所选录音")
        self.delete_btn.setProperty("viBtn", "dangerSm")
        actions.addWidget(self.transcribe_btn)
        actions.addWidget(self.backfill_btn)
        actions.addWidget(self.export_btn)
        actions.addWidget(self.stop_btn)
        actions.addStretch(1)
        actions.addWidget(self.delete_btn)
        layout.addLayout(actions)

        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setAccessibleName("恢复的识别文字")
        self.output.setPlaceholderText("恢复的识别文字将显示在这里")
        layout.addWidget(self.output, 1)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(tok.SPACE_SM)
        footer.addStretch(1)
        self.save_btn = QPushButton("另存文字")
        self.save_btn.setProperty("viBtn", "ghostSm")
        self.close_btn = QPushButton("关闭")
        self.close_btn.setProperty("viBtn", "ghostSm")
        footer.addWidget(self.save_btn)
        footer.addWidget(self.close_btn)
        layout.addLayout(footer)

        for button in (
            self.transcribe_btn,
            self.backfill_btn,
            self.export_btn,
            self.stop_btn,
            self.delete_btn,
            self.save_btn,
            self.close_btn,
        ):
            button.setCursor(Qt.CursorShape.PointingHandCursor)

        self.output.textChanged.connect(self._sync_save_enabled)
        self.export_btn.clicked.connect(self._export)
        self.transcribe_btn.clicked.connect(self._transcribe)
        self.backfill_btn.clicked.connect(lambda: self.backfill_selected_meeting())
        self.stop_btn.clicked.connect(self.cancel_processing)
        self.delete_btn.clicked.connect(self._delete)
        self.save_btn.clicked.connect(self._save_text)
        self.close_btn.clicked.connect(self.close)
        self.reapply_theme()
        self._fit_to_available_screen()
        self._refresh()

    def _meeting_save_audio_enabled(self) -> bool:
        if self._config is None:
            return True
        getter = getattr(self._config, "get", None)
        if callable(getter):
            return bool(getter("meeting.save_audio", True))
        return True

    def _meeting_retention_days(self) -> int:
        if self._config is None:
            return 0
        getter = getattr(self._config, "get", None)
        if callable(getter):
            return normalize_meeting_audio_retention_days(getter("meeting.audio_retention_days", 0))
        return 0

    def _build_retention_note_text(self) -> str:
        retention_days = self._meeting_retention_days()
        incomplete_days = max(1, INCOMPLETE_RETENTION_SECONDS // 86400)
        max_gb = max(1, MAX_RECOVERY_BYTES // (1024**3))
        if retention_days > 0:
            linked_clause = f"已关联会议的本机录音按当前设置保留 {retention_days} 天（也可随会议删除或手动清理）"
        else:
            linked_clause = "已关联会议的本机录音默认长期保留（随会议删除或在这里手动清理）"
        return (
            f"录音仅保存在本机。{linked_clause}；"
            f"未完成的异常录音缓存保留 {incomplete_days} 天（超过 24 小时后纳入 {max_gb} GB 容量上限自动淘汰）。\n"
            "可导出 WAV、重新识别或补回原会议，恢复文字可另存为文本。"
        )

    def _build_empty_banner_desc(self) -> str:
        if self._meeting_save_audio_enabled():
            return "「保存会议录音」已开启；会议录音或异常中断的缓存产生后会显示在这里。单次转写和持续转写不保存录音。"
        return "当前已在通用设置中关闭「保存会议录音」；开启后会议录音才会保存在本机。单次转写和持续转写不保存录音。"

    def _fit_to_available_screen(self) -> None:
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            self.resize(720, 580)
            return
        avail = screen.availableGeometry()
        if avail.isEmpty():
            self.resize(720, 580)
            return
        max_w = max(240, avail.width() - 24)
        max_h = max(220, avail.height() - 24)
        self.setMinimumSize(min(480, avail.width()), min(360, avail.height()))
        self.resize(min(720, max_w), min(580, max_h))

    def showEvent(self, event):
        super().showEvent(event)
        self._fit_to_available_screen()

    def reapply_theme(self) -> None:
        primary_sm = getattr(settings_styles, "BTN_PRIMARY_SM", settings_styles.BTN_ACCENT_SM)
        self.setStyleSheet(
            settings_styles.WINDOW_CSS
            + settings_styles.build_combo_css()
            + f"\nQDialog {{ background: {tok.BG}; color: {tok.TEXT}; }}"
            + "\nQFrame#recoveryEmptyBanner {"
            + f" background: {tok.SURFACE_PEARL}; border: 1px solid {tok.HAIRLINE};"
            + f" border-radius: {tok.RADIUS_MD}px; }}"
            + "\nQLabel#recoveryEmptyBannerTitle {"
            + f" color: {tok.TEXT}; font-size: {tok.TYPE_BODY_SM}px; font-weight: 700; background: transparent; }}"
            + "\nQLabel#recoveryEmptyBannerDesc {"
            + f" color: {tok.TEXT_SEC}; font-size: {tok.TYPE_FOOTNOTE}px; background: transparent; }}"
            + "\nQLabel#recoveryEmptyListHint {"
            + f" color: {tok.TEXT_DIM}; font-size: {tok.TYPE_FOOTNOTE}px; background: transparent; }}"
            + "\nQListWidget {"
            + f" background: {tok.INPUT_BG}; color: {tok.TEXT};"
            + f" border: 1px solid {tok.CONTROL_BORDER}; border-radius: {tok.RADIUS_MD}px;"
            + " padding: 4px; outline: none; }"
            + "\nQListWidget:disabled {"
            + f" background: {tok.SURFACE_PEARL}; color: {tok.TEXT_DIM}; border-color: {tok.HAIRLINE}; }}"
            + "\nQListWidget::item {"
            + f" color: {tok.TEXT}; border-radius: {tok.RADIUS_SM}px;"
            + " padding: 7px 10px; margin: 1px 0; }"
            + f"\nQListWidget::item:hover:!selected {{ background: {tok.ROW_HOVER}; color: {tok.TEXT}; }}"
            + "\nQListWidget::item:selected, QListWidget::item:selected:active, QListWidget::item:selected:!active {"
            + f" background: {tok.ACCENT_SOFT}; color: {tok.TEXT}; }}"
            + "\nQPlainTextEdit {"
            + f" background: {tok.INPUT_BG}; color: {tok.TEXT};"
            + f" border: 1px solid {tok.CONTROL_BORDER}; border-radius: {tok.RADIUS_MD}px; padding: 8px 10px; }}"
            + "\nQPlainTextEdit:focus {"
            + f" border: 2px solid {tok.ACCENT_FOCUS}; padding: 7px 9px; }}"
        )
        self._note_label.setStyleSheet(
            f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_FOOTNOTE}px; background: transparent;"
        )
        self._track_label.setStyleSheet(
            f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_BODY_SM}px; background: transparent;"
        )
        self.status.setStyleSheet(
            f"color: {tok.TEXT_SEC}; font-size: {tok.TYPE_FOOTNOTE}px; background: transparent;"
        )
        self.transcribe_btn.setStyleSheet(primary_sm)
        for button in (self.backfill_btn, self.export_btn, self.stop_btn, self.save_btn, self.close_btn):
            button.setStyleSheet(settings_styles.BTN_GHOST_SM)
        self.delete_btn.setStyleSheet(settings_styles.BTN_DANGER_SM)
        palette = self.output.palette()
        palette.setColor(QPalette.ColorRole.PlaceholderText, _qcolor(tok.TEXT_DIM))
        self.output.setPalette(palette)
        sync_window_dark_titlebar(self, getattr(tok, "ACTIVE_THEME", "light") == "dark")

    def _sync_save_enabled(self) -> None:
        has_text = bool(self.output.toPlainText().strip())
        self.save_btn.setEnabled((not self._busy) and has_text)

    @property
    def running_workers(self):
        return (self.worker,) if self.worker is not None else ()

    def _current_recognizer(self):
        if callable(self.recognizer_getter):
            live = self.recognizer_getter()
            if live is not None:
                self.recognizer = live
            return live
        return self.recognizer

    def cancel_processing(self):
        if self.worker is not None:
            self.worker.cancelled = True
            self.stop_btn.setEnabled(False)
            if self.worker.isRunning():
                self.status.setText("正在停止，请等待当前识别片段完成…")

    @staticmethod
    def _resolve_stores(parent, meeting_store, history_store):
        m_store = meeting_store
        h_store = history_store
        if m_store is None and parent is not None:
            candidates = [parent]
            win_fn = getattr(parent, "window", None)
            if callable(win_fn):
                win = win_fn()
                if win is not None and win is not parent:
                    candidates.append(win)
            for obj in candidates:
                ctrl = getattr(obj, "_meeting_controller", None) or getattr(obj, "_ctrl", None)
                if ctrl is not None:
                    m_store = getattr(ctrl, "store", None) or getattr(ctrl, "_store", None)
                    if h_store is None:
                        h_store = getattr(ctrl, "_history", None)
                    if m_store is not None:
                        break
                panel = getattr(obj, "meeting_panel", None)
                if panel is not None:
                    m_store = getattr(panel, "_store", None)
                    if m_store is not None:
                        break
        if h_store is None and m_store is not None:
            h_store = getattr(m_store, "_history", None)
        return (m_store, h_store)

    @staticmethod
    def _item_key(item) -> tuple[str, str] | None:
        if item is None:
            return None
        d = getattr(item, "directory", getattr(item, "path", ""))
        return (str(d), str(getattr(item, "track", "audio") or "audio"))

    def _matched_meeting_for(self, item):
        if item is None or self.meeting_store is None or getattr(self.meeting_store, "disabled", False):
            return None
        meta = getattr(item, "metadata", None) or {}
        mid = str(meta.get("meeting_id") or "").strip()
        if not mid:
            return None
        return self.meeting_store.get_meeting(mid)

    def _has_cached_segments_for_selected(self) -> bool:
        key = self._item_key(self._selected())
        return bool(
            not getattr(self, "_decoded_partial", False)
            and key is not None
            and self._decoded_key == key
            and self._decoded_segments
        )

    def _sync_backfill_btn(self) -> None:
        matched = self._matched_meeting_for(self._selected())
        self.backfill_btn.setVisible(matched is not None)
        can_run = (
            matched is not None
            and not self._busy
            and (self._has_cached_segments_for_selected() or self._current_recognizer() is not None)
        )
        self.backfill_btn.setEnabled(can_run)

    def _refresh(self):
        self.recordings = recordings(self.root)
        self.items.clear()
        for item in self.recordings:
            try:
                stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item.metadata.get("started_at", 0)))
            except (OSError, OverflowError, ValueError, TypeError):
                stamp = "未知时间"
            state = recovery_list_state(item.metadata)
            matched = self._matched_meeting_for(item)
            suffix = f" · 原会议：{matched.display_title}" if matched is not None else ""
            self.items.addItem(f"{stamp} · {item.seconds / 60:.1f} 分钟 · {state}{suffix}")
        has_recordings = bool(self.recordings)
        self._note_label.setText(self._build_retention_note_text())
        self._empty_banner_desc.setText(self._build_empty_banner_desc())
        self._empty_banner.setVisible(not has_recordings)
        self._empty_list_hint.setVisible(not has_recordings)
        if has_recordings:
            self.items.setCurrentRow(0)
            if self._current_recognizer() is None:
                self.status.setText("模型尚未就绪，可先导出录音；模型载入后可重新识别。")
            else:
                self.status.setText("")
        else:
            self.track.clear()
            self.status.setText("")
        self._set_busy(False)

    def _update_tracks(self, row):
        self.track.blockSignals(True)
        self.track.clear()
        if 0 <= row < len(self.recordings):
            titles = {"audio": "混合录音", "microphone": "麦克风原始音轨", "system": "电脑声音原始音轨"}
            for track in self.recordings[row].available_tracks:
                self.track.addItem(titles.get(track, track), track)
        self.track.blockSignals(False)
        self._sync_backfill_btn()

    def _selected(self):
        row = self.items.currentRow()
        return (replace(self.recordings[row], track=self.track.currentData() or "audio")
                if 0 <= row < len(self.recordings) else None)

    def _set_busy(self, busy):
        self._busy = bool(busy)
        for button in (self.export_btn, self.delete_btn):
            button.setEnabled(not busy and bool(self.recordings))
        self.transcribe_btn.setEnabled(
            not busy and bool(self.recordings) and self._current_recognizer() is not None
        )
        self.stop_btn.setEnabled(bool(busy))
        self.items.setEnabled(not busy)
        self.track.setEnabled(not busy)
        self._sync_save_enabled()
        self._sync_backfill_btn()

    def _on_progress(self, done: int, total: int) -> None:
        if self.worker is None or self.worker.cancelled or self._worker_failed:
            return
        pct = min(100, int(done * 100 // max(1, total)))
        done_min = done / TARGET_SAMPLE_RATE / 60.0
        total_min = total / TARGET_SAMPLE_RATE / 60.0
        self.status.setText(f"正在本机处理… {pct}%（{done_min:.1f} / {total_min:.1f} 分钟）")

    def _on_failed(self, message: str) -> None:
        self._worker_failed = True
        self._decoded_key = None
        self._decoded_partial = True
        self.status.setText(f"处理失败：{message}")

    def _on_segment_ready(self, offset_ms: int, duration_ms: int, text: str) -> None:
        self._decoded_segments.append((int(offset_ms), int(duration_ms), str(text)))

    def _start(self, worker):
        from PyQt6 import sip
        import weakref

        self.worker = worker
        _track_recovery_worker(worker)
        self._worker_failed = False
        self._set_busy(True)
        self.status.setText("正在本机处理…")
        self_ref = weakref.ref(self)
        worker.text_ready.connect(
            lambda txt: self_ref().output.appendPlainText(txt)
            if (self_ref() is not None and not sip.isdeleted(self_ref()))
            else None
        )
        if hasattr(worker, "segment_ready"):
            worker.segment_ready.connect(
                lambda off, dur, txt: self_ref()._on_segment_ready(off, dur, txt)
                if (self_ref() is not None and not sip.isdeleted(self_ref()))
                else None
            )
        worker.progress.connect(
            lambda done, tot: self_ref()._on_progress(done, tot)
            if (self_ref() is not None and not sip.isdeleted(self_ref()))
            else None
        )
        worker.failed.connect(
            lambda msg: self_ref()._on_failed(msg)
            if (self_ref() is not None and not sip.isdeleted(self_ref()))
            else None
        )
        worker.finished.connect(
            lambda: self_ref()._finished()
            if (self_ref() is not None and not sip.isdeleted(self_ref()))
            else None
        )
        worker.start()

    def _finished(self):
        worker = self.worker
        pending_target = self._pending_backfill_target
        self._pending_backfill_target = None
        cancelled = bool(worker is not None and worker.cancelled)
        failed = self._worker_failed
        if not failed and worker is not None:
            self.status.setText("处理完成" if not cancelled else "已停止，已有恢复文字保留")
        self._set_busy(False)
        self.worker = None
        if worker is not None and not isinstance(worker, QThread) and hasattr(worker, "deleteLater"):
            worker.deleteLater()
        if cancelled:
            self._decoded_partial = True
            self._decoded_key = None
            return
        if pending_target is not None and not failed:
            mid, item, base_ms = pending_target
            meeting = self.meeting_store.get_meeting(mid) if self.meeting_store is not None else None
            if meeting is not None:
                if not self._decoded_segments and worker.skipped and not worker.attempted:
                    self.status.setText("原会议已包含当前音轨检测到的全部语音。")
                    return
                self._commit_backfill_segments(item, meeting, base_ms, list(self._decoded_segments), preview=True)

    def _export(self):
        if item := self._selected():
            with native_file_dialog(self):
                target, _ = QFileDialog.getSaveFileName(self, "导出录音", "恢复录音.wav", "WAV (*.wav)")
            if target:
                self._pending_backfill_target = None
                self._start(RecoveryWorker(item, target=Path(target)))

    def _transcribe(self):
        rec = self._current_recognizer()
        if (item := self._selected()) and rec is not None:
            self.output.clear()
            self._decoded_partial = False
            self._decoded_key = self._item_key(item)
            self._decoded_segments = []
            self._pending_backfill_target = None
            self._start(
                RecoveryWorker(
                    item,
                    recognizer=rec,
                    vad=self.vad,
                    vad_path=self.vad_path,
                    quiet=self.quiet,
                    glossary=self.glossary,
                    decode_lock=self.decode_lock,
                    recognizer_getter=self.recognizer_getter,
                )
            )

    @staticmethod
    def _recording_start(item, meeting) -> int:
        meta = getattr(item, "metadata", None) or {}
        raw_ts = meta.get("started_at")
        if isinstance(raw_ts, (int, float)) and raw_ts > 0:
            rec_ms = int(raw_ts) if raw_ts > 100_000_000_000 else int(round(float(raw_ts) * 1000.0))
            base_ms = rec_ms if abs(rec_ms - int(meeting.started_at)) > 5000 else int(meeting.started_at)
        else:
            base_ms = int(meeting.started_at)
        return base_ms

    @staticmethod
    def _recording_key(item) -> str:
        # The journal folder is shared by its tracks. Keep paths out of the history rows.
        directory = getattr(item, "directory", getattr(item, "path", ""))
        identity = f"{Path(directory).name}|{(item.metadata or {}).get('started_at', '')}"
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def _matching_segments(self, item, mid):
        key = self._recording_key(item)
        return [s for s in self.meeting_store.get_segments(mid)
                if not s.recording_key or s.recording_key == key]

    @staticmethod
    def _normalize_route(route: str) -> str:
        value = str(route or "").strip().lower()
        if value in {"mic", "microphone"}:
            return "mic"
        if value == "system":
            return "system"
        return ""

    def _incoming_route(self, item) -> str:
        track = str(getattr(item, "track", "audio") or "audio")
        if track == "audio":
            source = (item.metadata or {}).get("source", "")
            return self._normalize_route(source)
        return self._normalize_route(track)

    @staticmethod
    def _segment_bounds(segment, base_ms: int) -> tuple[int, int]:
        start = (
            int(segment.captured_at) if int(segment.captured_at or 0) > 0
            else max(0, int(segment.created_at) - max(0, int(segment.duration_ms or 0)))
        )
        end = start + max(0, int(segment.duration_ms or 0))
        return max(0, start - base_ms), max(0, end - base_ms)

    @staticmethod
    def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
        ordered = sorted((int(start), int(end)) for start, end in intervals if int(end) > int(start))
        if not ordered:
            return []
        merged = [list(ordered[0])]
        for start, end in ordered[1:]:
            if start <= merged[-1][1] + 100:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        return [(int(start), int(end)) for start, end in merged]

    @classmethod
    def _fully_covered(cls, start: int, end: int, covered: list[tuple[int, int]]) -> bool:
        if end <= start:
            return False
        inner_start, inner_end = start + 100, end - 100
        if inner_end <= inner_start:
            midpoint = (start + end) // 2
            return any(left <= midpoint <= right for left, right in covered)
        cursor = inner_start
        for left, right in covered:
            if right < cursor:
                continue
            if left > cursor:
                return False
            cursor = max(cursor, right)
            if cursor >= inner_end:
                return True
        return False

    @staticmethod
    def _text_key(text: str) -> str:
        return " ".join(str(text or "").split())

    def _slice_already_saved(self, start: int, end: int, text: str, route: str, segments, base_ms: int) -> bool:
        same_route = [
            segment for segment in segments
            if self._normalize_route(getattr(segment, "speaker_route", "")) == route
        ]
        same_cover = self._merge_intervals([self._segment_bounds(segment, base_ms) for segment in same_route])
        if self._fully_covered(start, end, same_cover):
            return True
        key = self._text_key(text)
        if not key:
            return False
        for segment in segments:
            other = self._normalize_route(getattr(segment, "speaker_route", ""))
            if other == route or (other and route):
                continue
            other_start, other_end = self._segment_bounds(segment, base_ms)
            if other_end <= start + 100 or end <= other_start + 100:
                continue
            existing = getattr(segment, "raw_text", "") or getattr(segment, "polished_text", "")
            if self._text_key(existing) == key:
                return True
        return False

    def _commit_backfill_segments(
        self,
        item,
        meeting,
        base_ms: int,
        decoded_segments: list[tuple[int, int, str]],
        *,
        preview: bool = False,
    ) -> int:
        if self.meeting_store is None or self.history_store is None:
            self.status.setText("当前未连接会议数据库，无法补回原会议。")
            return 0
        if self.meeting_store.get_meeting(meeting.id) is None:
            self.status.setText("原会议已不存在，未改动本机恢复缓存。")
            return 0
        existing = self._matching_segments(item, meeting.id)
        if not decoded_segments:
            self.status.setText("本次未识别出可补回的文字，请核对音轨或保留录音后重试。")
            return 0
        route = self._incoming_route(item)
        fresh: list[tuple[int, int, str]] = []
        conflicts = []
        # Older one-file journals did not record a lane. Only those journals
        # have a single timeline for both the original and recovered rows.
        legacy = not route and not (item.metadata or {}).get("source") and len(item.available_tracks) == 1
        if legacy:
            existing = [replace(s, speaker_route="") for s in existing]
        seen_intervals = set()
        for off_ms, dur_ms, text in sorted(decoded_segments):
            cleaned = str(text or "").strip()
            if not cleaned:
                continue
            start = max(0, int(off_ms))
            end = start + max(1, int(dur_ms or 1))
            if (start, end) in seen_intervals or self._slice_already_saved(
                start, end, cleaned, route, existing, base_ms,
            ):
                continue
            seen_intervals.add((start, end))
            if preview:
                for old in existing:
                    other = self._normalize_route(old.speaker_route)
                    if other != route and other and route:
                        continue
                    a, b = self._segment_bounds(old, base_ms)
                    if min(end, b) - max(start, a) > 100:
                        conflicts.append(f"{start / 1000:.1f} 秒  已有「{(old.corrected_text or old.raw_text)[:50]}」"
                                         f"\n补回「{cleaned[:70]}」")
                        break
            fresh.append((start, max(1, int(dur_ms or 1)), cleaned))
        if not fresh:
            self.status.setText("没有新的未保存片段需要补回（原会议已包含最新内容）。")
            return 0
        if conflicts and not confirm(
            self, "核对可能重复的语音", f"{len(conflicts)} 段与现有内容部分重叠，补回后将保留两份。\n"
            + "\n".join(conflicts[:4]), accept="保留并补回", destructive=False,
        ):
            self.status.setText("已取消补回，识别结果和录音仍保留。")
            return 0
        existing = self.meeting_store.get_segments(meeting.id)
        next_seq = max((int(s.seq) for s in existing), default=0) + 1
        route = self._incoming_route(item)
        meta = getattr(item, "metadata", None) or {}
        model_name = str(meta.get("model_id") or getattr(meeting, "model_id", "") or "")
        source = str(getattr(meeting, "source", "") or "mixed")
        rec_dir = str(getattr(item, "directory", getattr(item, "path", "")) or "")
        now_epoch_ms = int(time.time() * 1000)
        new_end_ms = base_ms + max(off + dur for off, dur, _ in fresh)
        key = self._recording_key(item)
        inserted = []

        def _write(conn) -> None:
            current = conn.execute(
                "SELECT status FROM meetings WHERE id = ?", (meeting.id,),
            ).fetchone()
            if not current or current[0] not in ("ended", "interrupted"):
                return
            if conn.execute("SELECT 1 FROM history WHERE session_id=? AND trigger_mode='meeting' AND seq>=?",
                            (meeting.id, next_seq)).fetchone():
                return
            for idx, (off_ms, dur_ms, text) in enumerate(fresh):
                cap_at = base_ms + off_ms
                created_at = max(cap_at + dur_ms, now_epoch_ms)
                seq = next_seq + idx
                conn.execute(
                    """
                    INSERT INTO history (
                      session_id, seq, created_at, raw_text, polished_text,
                      source, duration_ms, target_app, trigger_mode, model,
                      speaker_id, speaker_route, captured_at, corrected_text, speaker_locked, speaker_review, recording_key
                    )
                    SELECT ?, ?, ?, ?, ?, ?, ?, '', 'meeting', ?, 0, ?, ?, '', 0, 'unlearnable', ?
                    WHERE NOT EXISTS (
                      SELECT 1 FROM history WHERE session_id = ? AND seq = ? AND trigger_mode = 'meeting'
                    )
                    """,
                    (
                        meeting.id, seq, created_at, text, text,
                        source, dur_ms, model_name, route, cap_at, key,
                        meeting.id, seq,
                    ),
                )
                inserted.append(seq)
            conn.execute(
                """
                UPDATE meetings
                SET ended_at = MAX(COALESCE(ended_at, 0), ?),
                    audio_path = CASE WHEN COALESCE(audio_path, '') = '' THEN ? ELSE audio_path END
                WHERE id = ?
                """,
                (new_end_ms, rec_dir, meeting.id),
            )
            conn.execute(
                "UPDATE meeting_notes SET transcript_changed = 1 WHERE meeting_id = ? AND COALESCE(markdown, '') != ''",
                (meeting.id,),
            )

        ticket = self.history_store.enqueue_write(_write)
        flushed = ticket > 0 and self.meeting_store.flush_ticket(ticket, timeout=5.0)
        if not flushed:
            self.status.setText("补回原会议失败：数据库写入未完成，请稍后重试。")
            return 0
        stored = {s.seq: s for s in self.meeting_store.get_segments(meeting.id)}
        if len(inserted) != len(fresh) or any(
            seq not in stored or stored[seq].recording_key != key or stored[seq].speaker_route != route
            or stored[seq].raw_text != row[2] or stored[seq].speaker_review != "unlearnable"
            for seq, row in zip(inserted, fresh, strict=True)
        ):
            self.status.setText("原会议已变化或仍在进行，未能确认补回结果。请保留录音并重新核对。")
            return 0
        count = len(inserted)
        self.status.setText(
            f"已将 {count} 段新识别内容补回「{meeting.display_title}」。这些段落的人物仍需核对。"
        )
        self.meeting_backfilled.emit(meeting.id, count)
        return count

    def append_recovered_segments(
        self,
        recovered_segments: list[tuple[int, int, str]],
        *,
        item=None,
    ) -> int:
        """Public helper to append ``(offset_ms, duration_ms, text)`` slices to the matched meeting."""
        target_item = item or self._selected()
        meeting = self._matched_meeting_for(target_item)
        if target_item is None or meeting is None:
            return 0
        base_ms = self._recording_start(target_item, meeting)
        return self._commit_backfill_segments(target_item, meeting, base_ms, list(recovered_segments))

    def backfill_selected_meeting(self) -> int:
        """Recover missing intervals on the selected recording and track."""
        item = self._selected()
        meeting = self._matched_meeting_for(item)
        if item is None or meeting is None:
            return 0
        base_ms = self._recording_start(item, meeting)
        if self._has_cached_segments_for_selected():
            return self._commit_backfill_segments(item, meeting, base_ms, list(self._decoded_segments), preview=True)
        rec = self._current_recognizer()
        if rec is None:
            self.status.setText("模型尚未就绪，请等待识别模型加载后再补回原会议。")
            return 0
        self.output.clear()
        self._decoded_key = self._item_key(item)
        self._decoded_segments = []
        self._decoded_partial = False
        self._pending_backfill_target = (meeting.id, item, base_ms)
        route = self._incoming_route(item)
        covered = self._merge_intervals([
            self._segment_bounds(s, base_ms) for s in self._matching_segments(item, meeting.id)
            if self._normalize_route(s.speaker_route) == route
        ])
        self._start(
            RecoveryWorker(
                item,
                recognizer=rec,
                vad=self.vad,
                vad_path=self.vad_path,
                quiet=self.quiet,
                glossary=self.glossary,
                decode_lock=self.decode_lock,
                recognizer_getter=self.recognizer_getter,
                covered=tuple(covered),
            )
        )
        return 0

    def _delete(self):
        if (item := self._selected()) and confirm(
                self, "删除录音", "永久删除所选录音缓存？已导出的文件和识别文字会保留。",
                accept="删除", destructive=True,
        ):
            try:
                delete_recording(self.root, item)
                self._refresh()
            except OSError as exc:
                self.status.setText(str(exc))

    def _save_text(self):
        with native_file_dialog(self):
            target, _ = QFileDialog.getSaveFileName(self, "另存恢复文字", "恢复文字.txt", "Text (*.txt)")
        if target:
            try:
                atomic_write_text(target, self.output.toPlainText(), encoding="utf-8")
            except PermissionError as exc:
                self.status.setText(f"目标文件可能正被占用，无法写入：{exc}")
            except OSError as exc:
                self.status.setText(str(exc))

    def reject(self):
        if self.worker is not None and self.worker.isRunning():
            self.worker.cancelled = True
            self.stop_btn.setEnabled(False)
            self.status.setText("正在停止，请等待当前识别片段完成…")
            return
        super().reject()

    def closeEvent(self, event):
        if self.worker is not None and self.worker.isRunning():
            self.reject()
            event.ignore()
        else:
            super().closeEvent(event)
