"""Meeting page actions kept beside the page so the page module stays reviewable."""

from __future__ import annotations

import copy
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QDialog, QWidget

from sayink.meeting_store import MeetingRecord, MergeScope
from sayink.minutes_prompts import list_templates
from sayink.ui.meeting_dialogs import _quiet_tooltips
from sayink.ui.meeting_host_protocol import PAGE_BROWSE, PAGE_LIVE, PAGE_START
from sayink.ui.meeting_views import _format_dt


class MeetingPageDelegates:
    def _on_aux_progress(self, pct: int) -> None:
        self._live_ui.on_aux_progress(pct)

    def _on_aux_finished(self, ok: bool, message: str) -> None:
        self._live_ui.on_aux_finished(ok, message)

    def _options_from_card(self):
        return self._live_ui.options_from_card()

    def _leave_start_card(self) -> None:
        self._live_ui.leave_start_card()

    def _start_from_card(self) -> None:
        self._live_ui.start_from_card()

    def _dismiss_system_silent_warning(self) -> None:
        self._live_ui.dismiss_system_silent_warning()

    def _check_live_remote_silence(self) -> None:
        self._live_ui.check_live_remote_silence()

    def _on_live_range_changed(self, minimum: int, maximum: int) -> None:
        self._live_ui.on_live_range_changed(minimum, maximum)

    def _on_live_scroll_changed(self, value: int) -> None:
        self._live_ui.on_live_scroll_changed(value)

    def _scroll_live_to_bottom(self) -> None:
        self._live_ui.scroll_live_to_bottom()

    def _position_live_new_msg_btn(self) -> None:
        self._live_ui.position_live_new_msg_btn()

    def _enter_live(self) -> None:
        closer = getattr(self, "_close_materials_dialog", None)
        if callable(closer) and not closer():
            return
        self._live_ui.enter_live()

    def _sync_live_state(self) -> None:
        self._live_ui.sync_live_state()

    def _paint_live_clock(self) -> None:
        self._live_ui.paint_live_clock()

    def _on_state_changed(self, state) -> None:
        self._live_ui.on_state_changed(state)
        self._sync_live_return_banner()

    def _on_meeting_stack_changed(self, _index: int) -> None:
        self.view_mode_changed.emit(self.current_view_mode())
        self._sync_live_return_banner()

    def _sync_live_return_banner(self) -> None:
        button = getattr(self, "_return_live_btn", None)
        if button is None:
            return
        show = self._stack.currentIndex() == PAGE_BROWSE and bool(getattr(self._ctrl, "is_active", False))
        button.setVisible(show)

    def _return_to_live_meeting(self) -> None:
        if not getattr(self._ctrl, "is_active", False):
            self._sync_live_return_banner()
            return
        if not self._save_detail_drafts(announce=True):
            return
        closer = getattr(self, "_close_materials_dialog", None)
        if callable(closer) and not closer():
            return
        self._audio_player.stop()
        self._stack.setCurrentIndex(PAGE_LIVE)

    def prepare_to_start_meeting(self) -> bool:
        if not self.flush_all_drafts(sync=True):
            from sayink.ui.meeting_workspace_chrome import announce_materials_unsaved

            announce_materials_unsaved(self, "会议资料尚未保存，请先保存后再开始。")
            return False
        player = getattr(self, "_audio_player", None)
        if player is not None and callable(getattr(player, "stop", None)):
            player.stop()
        return True

    def _abandon_open_notes_edit(
        self,
        *,
        title: str = "恢复上一版",
        prompt: str = "放弃当前编辑并恢复上一版？",
    ) -> bool:
        from sayink.ui.prompts import confirm_box, retire_modal_dialog

        box, accept = confirm_box(
            self,
            title,
            prompt,
            accept="放弃编辑并恢复",
            cancel="返回",
            destructive=True,
            informative_text="当前编辑框里还没保存的修改会被丢掉。",
        )
        try:
            box.exec()
            confirmed = box.clickedButton() is accept
        finally:
            retire_modal_dialog(box)
        if not confirmed:
            return False
        self._editing_notes = False
        self._notes_edit.hide()
        self._notes_stack.setCurrentWidget(self._notes_view)
        return True

    def _start_meeting_from_toolbar(self) -> None:
        if bool(self._config.get("meeting.show_start_card", True)):
            self.show_start_card()
            return
        if not self.prepare_to_start_meeting():
            return
        from sayink.meeting_session import MeetingOptions

        self.start_requested.emit(MeetingOptions.from_config(self._config))

    def _meetings_have_user_notes(self, meeting_ids: list[str] | None) -> bool:
        store = getattr(self, "_store", None)
        if store is None or not meeting_ids:
            return True
        getter = getattr(store, "get_meeting", None)
        if not callable(getter):
            return True
        for meeting_id in meeting_ids:
            try:
                record = getter(meeting_id)
            except Exception:
                return True
            if record is None:
                return True
            if str(getattr(record, "notes_user", "") or "").strip():
                return True
        return False

    def _ask_remote_minutes(
        self,
        template_id: str,
        *,
        batch: bool,
        meeting_ids: list[str] | None = None,
    ) -> tuple[bool, bool | None]:
        """Confirm a remote minutes host and scope, remembering per-origin consent."""
        from sayink.meeting_session import (
            REMOTE_SCOPE_MINUTES,
            REMOTE_SCOPE_MINUTES_NOTES,
            REMOTE_SCOPE_REFINE,
            confirmed_remote_scope_for_origin,
            minutes_remote_origin,
        )
        from sayink.ui.meeting_workspace_chrome import confirm_remote_ai_consent

        origin = minutes_remote_origin(self._config)
        refinement = self._is_refinement(template_id)
        if not origin:
            return True, None
        scope = confirmed_remote_scope_for_origin(self._config, origin)
        needs_host = bool(self._ctrl.remote_host_needing_confirmation(template_id=template_id))
        send_notes_pref = bool(self._config.get("meeting.send_user_notes", True))
        needs_scope_upgrade = not refinement and scope == REMOTE_SCOPE_MINUTES and send_notes_pref
        if needs_host or needs_scope_upgrade:
            ok, _include_notes = confirm_remote_ai_consent(
                self,
                origin,
                is_refinement=refinement,
                batch=batch,
                include_notes=send_notes_pref,
                has_user_notes=self._meetings_have_user_notes(meeting_ids),
            )
            if not ok:
                return False, None
            new_scope = (
                REMOTE_SCOPE_REFINE
                if refinement
                else (REMOTE_SCOPE_MINUTES_NOTES if send_notes_pref else REMOTE_SCOPE_MINUTES)
            )
            self._ctrl.confirm_remote_host(origin, scope=new_scope)
            if not refinement:
                self._config.set("meeting.notes_choice_made", True)
            return True, None if refinement else send_notes_pref
        if refinement:
            return True, None
        effective_notes = send_notes_pref and scope == REMOTE_SCOPE_MINUTES_NOTES
        return True, effective_notes

    def _remember_title_for_notes(self, meeting_id: str, record) -> None:
        pending = getattr(self, "_note_title_from", None)
        if pending is None:
            pending = {}
            self._note_title_from = pending
        pending[meeting_id] = [record.title, getattr(record, "display_title", record.title)]

    def _apply_saved_title_to_notes(self, meeting_id: str, new_title: str) -> None:
        olds = getattr(self, "_note_title_from", {}).pop(meeting_id, [])
        if not olds:
            return
        self._store.retitle_notes_heading(meeting_id, olds, new_title)
        self._store.flush()

    def _save_detail_drafts(self, *, announce: bool = False) -> bool:
        """Keep the current meeting selected if any of its editors cannot save."""
        return (
            self._flush_bound_title(sync=True)
            and self._save_participants()
            and self._save_agenda()
            and self._save_notes_draft(announce=announce)
            and self._save_record_notes()
        )

    def _save_participants(self) -> bool:
        meeting_id = getattr(self, "_participants_meeting_id", "") or self._detail_id
        edit = getattr(self, "_participants_edit", None)
        if not meeting_id or edit is None:
            return True
        text = edit.text().strip()
        record = self._store.get_meeting(meeting_id)
        if record is None or (record.participants or "") == text:
            edit.setModified(False)
            return True
        if not self._ctrl.update_meeting(meeting_id, participants=text) or not self._store.flush():
            edit.setModified(True)
            from sayink.ui.meeting_workspace_chrome import announce_materials_unsaved

            announce_materials_unsaved(self, "参会人尚未保存，输入已保留。")
            return False
        edit.setModified(False)
        self._announce_materials_updated(meeting_id)
        return True

    def _save_agenda(self) -> bool:
        meeting_id = getattr(self, "_agenda_meeting_id", "") or self._detail_id
        edit = getattr(self, "_materials_agenda", None)
        if not meeting_id or edit is None or not hasattr(edit, "toPlainText"):
            return True
        text = edit.toPlainText().strip()
        record = self._store.get_meeting(meeting_id)
        if record is None or (record.agenda or "") == text:
            edit.document().setModified(False)
            return True
        if not self._ctrl.update_meeting(meeting_id, agenda=text) or not self._store.flush():
            edit.document().setModified(True)
            from sayink.ui.meeting_workspace_chrome import announce_materials_unsaved

            announce_materials_unsaved(self, "议程尚未保存，输入已保留。")
            return False
        edit.document().setModified(False)
        self._announce_materials_updated(meeting_id)
        return True

    def _draft_untouched(self, text: str, notes) -> bool:
        """True when the editor holds nothing beyond the saved notes.

        An empty 「手写纪要」 editor on a meeting without notes is not a draft:
        saving "" would only dequeue (or cancel) the AI minutes it is waiting for.
        """
        # Merely opening a partial result must never promote it to a manual version.
        if text == self._drafts.partial_edit_text:
            return True
        if notes is None or not (notes.markdown or "").strip():
            return not text.strip()
        return text == notes.markdown

    def _save_notes_draft(self, *, announce: bool = False, explicit: bool = False) -> bool:
        if not self._editing_notes or not self._detail_id:
            return True
        text = self._notes_edit.toPlainText()
        notes = self._store.get_notes(self._detail_id)
        has_saved = notes is not None and bool((notes.markdown or "").strip())
        if has_saved and not text.strip():
            label = self._result_label(notes)
            if explicit:
                self._set_status(f"{label}内容不能为空；如需放弃修改请点「取消」。")
                return False
            self._notes_edit.blockSignals(True)
            self._notes_edit.setPlainText(notes.markdown)
            self._notes_edit.blockSignals(False)
            self._editing_notes = False
            if announce:
                self._set_status(f"空白草稿未保存，已保留原{label}。", transient=True)
            return True
        if not self._draft_untouched(text, notes):
            if not self._ctrl.save_user_markdown(self._detail_id, text):
                self._set_status("修改尚未保存，请重试；可先复制草稿保留内容。")
                return False
            if text.strip():
                self._drafts.user_markdown_backups[self._detail_id] = text
            if announce:
                self._set_status("已自动保存草稿，可在「更多 → 恢复上一版」撤回。", transient=True)
        self._editing_notes = False
        return True

    def _cancel_edit_notes(self) -> None:
        if not self._editing_notes:
            return
        notes = self._store.get_notes(self._detail_id) if self._detail_id else None
        original = notes.markdown if notes is not None else ""
        draft = self._notes_edit.toPlainText()
        if draft != original and draft != self._drafts.partial_edit_text:
            from sayink.ui.prompts import confirm_box, retire_modal_dialog

            label = self._result_label()
            box, discard = confirm_box(
                self,
                "放弃未保存修改",
                f"放弃本次对{label}的未保存修改？",
                accept="放弃修改",
                cancel="继续编辑",
                destructive=True,
                informative_text="放弃后将恢复为编辑前的已保存内容。",
            )
            try:
                with _quiet_tooltips(self):
                    box.exec()
                confirmed_discard = box.clickedButton() == discard
            finally:
                retire_modal_dialog(box)
            if not confirmed_discard:
                return
        self._notes_edit.blockSignals(True)
        self._notes_edit.setPlainText(original)
        self._notes_edit.blockSignals(False)
        self._editing_notes = False
        self._render_detail()
        self._set_status("已取消编辑，恢复修改前内容。", transient=True)

    def _save_open_minutes(self) -> None:
        if not self._editing_notes:
            return
        unchanged_partial = self._notes_edit.toPlainText() == self._drafts.partial_edit_text
        if not self._save_notes_draft(explicit=True):
            return
        self._set_status("草稿未改动，已保留分段进度。" if unchanged_partial else "修改已保存")
        self._render_detail()

    def _keep_open_draft(self, meeting_id: str) -> None:
        """A draft the user is still typing must not be replaced by the model."""
        text = self._notes_edit.toPlainText()
        notes = self._store.get_notes(meeting_id)
        if self._draft_untouched(text, notes):
            self._editing_notes = False
            return
        saved = self._save_notes_draft()
        self._ctrl.remove_from_queue(meeting_id)
        if meeting_id != self._detail_id:
            return
        # Cancellation announces itself first. Say what actually happened to
        # this draft, or the status bar keeps claiming generation is running.
        if saved:
            self._set_status(f"已保留正在编辑的{self._result_label()}，未用生成结果覆盖。")
        else:
            self._set_status("修改尚未保存，请重试；可先复制草稿保留内容。")

    def _keep_surrogate_titlebar_hidden(self) -> None:
        """A streaming repaint can show Qt's title-bar helper at the screen origin."""
        window = self.window()
        schedule = getattr(window, "_schedule_bury_surrogates", None)
        if callable(schedule):
            schedule(restart=False)

    def _announce_materials_updated(self, meeting_id: str) -> None:
        if getattr(self._ctrl, "generating_for", "") == meeting_id:
            self._set_status("会议资料已更新；本次生成仍使用开始时的资料，完成后重新生成才会写入。", transient=True)
            return
        notes = self._store.get_notes(meeting_id)
        if notes is not None and notes.markdown.strip():
            self._set_status("会议资料已更新，重新生成后才会写进纪要。", transient=True)

    def _place_batch_tools(self) -> None:
        tools = getattr(self, "_batch_tools", None)
        host = getattr(self, "_compact_batch_host", None)
        if tools is None or host is None:
            return
        compact_batch = bool(self.is_compact_single_pane and self._batch_mode)
        if compact_batch:
            if tools.parentWidget() is not host:
                tools.setParent(host)
                self._compact_batch_lay.addWidget(tools)
            host.show()
            if self._batch_mode:
                tools.show()
            return
        host.hide()
        detail = getattr(self, "_detail_pane", None)
        if detail is not None and tools.parentWidget() is not detail:
            tools.setParent(detail)
            notice = getattr(self, "_batch_notice_scroll", None)
            index = self._detail_layout.indexOf(notice) if notice is not None else -1
            if index >= 0:
                self._detail_layout.insertWidget(index, tools)
            else:
                self._detail_layout.addWidget(tools)

    def _on_meeting_changed(self, meeting_id: str) -> None:
        self._live_ui.on_meeting_changed(meeting_id)

    def _refresh_now(self) -> None:
        self._live_ui.refresh_now()

    def _render_live(self) -> None:
        self._live_ui.render_live()

    def _add_mark(self) -> None:
        self._live_ui.add_mark()

    def _save_user_notes(self) -> None:
        self._live_ui.save_user_notes()

    def _confirm_end(self) -> None:
        self._live_ui.confirm_end()

    def _ask_import(self):
        return self._import_ui.ask_import()

    def _import_transcript(self) -> None:
        self._import_ui.import_transcript()

    def _remove_queued_media(self, index: int) -> None:
        self._import_ui.remove_queued_media(index)

    def _sync_media_buttons(self) -> None:
        self._import_ui.sync_media_buttons()

    def _import_media(self) -> None:
        self._import_ui.import_media()

    def _confirm_and_begin_media_paths(self, paths: list[Path]) -> tuple[bool, str]:
        return self._import_ui.confirm_and_begin_media_paths(paths)

    def _begin_media_paths(self, paths: list[Path]) -> str:
        return self._import_ui.begin_media_paths(paths)

    def _show_import_detail(self) -> None:
        self._import_ui.show_import_detail()

    def _paint_import_banner(self) -> None:
        self._import_ui.paint_import_banner()

    def _hide_import_chrome(self) -> None:
        self._import_ui.hide_import_chrome()

    def _cancel_media_import(self) -> None:
        self._import_ui.cancel_media_import()

    def _confirm_cancel_import(self) -> bool:
        return self._import_ui.confirm_cancel_import()

    def _confirm_cancel_queued_import(self, queued_count: int) -> str:
        return self._import_ui.confirm_cancel_queued_import(queued_count)

    def _on_media_started(self, path: str, title: str) -> None:
        self._import_ui.on_media_started(path, title)

    def _on_media_progress(self, text: str) -> None:
        self._import_ui.on_media_progress(text)

    def _on_media_timeline(self, sample) -> None:
        self._import_ui.on_media_timeline(sample)

    def _on_media_preview(self, text: str) -> None:
        self._import_ui.on_media_preview(text)

    def _on_media_finished(self, meeting_id: str) -> None:
        self._import_ui.on_media_finished(meeting_id)

    def _retry_media_save(self) -> None:
        self._import_ui.retry_media_save()

    def _discard_unsaved_media(self) -> None:
        self._import_ui.discard_unsaved_media()

    def _on_finalize_save_failed(self, meeting_id: str, message: str) -> None:
        self._import_ui.on_finalize_save_failed(meeting_id, message)

    def _retry_finalize_save(self, meeting_id: str | None = None) -> str | None:
        return self._import_ui.retry_finalize_save(meeting_id)

    def _discard_unsaved_finalize(self, meeting_id: str | None = None) -> bool:
        return self._import_ui.discard_unsaved_finalize(meeting_id)

    retry_finalize_save = _retry_finalize_save
    discard_unsaved_finalize = _discard_unsaved_finalize

    def _retry_failed_media(self) -> None:
        self._import_ui.retry_failed_media()

    def _on_media_failed(self, message: str) -> None:
        self._import_ui.on_media_failed(message)

    def _install_import_drop_targets(self) -> None:
        self._import_ui.install_import_drop_targets()

    def _handle_import_drag(self, event, *, dropping: bool) -> bool:
        return self._import_ui.handle_import_drag(event, dropping=dropping)

    def _accept_dropped_files(self, paths: list[Path]) -> None:
        self._import_ui.accept_dropped_files(paths)

    def _import_dropped_transcript(self, path: Path, *, ignored: int) -> None:
        self._import_ui.import_dropped_transcript(path, ignored=ignored)

    def dragLeaveEvent(self, event) -> None:
        self._drag_url_cache = None
        super().dragLeaveEvent(event)

    def dragEnterEvent(self, event) -> None:
        if not self._handle_import_drag(event, dropping=False):
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:
        if not self._handle_import_drag(event, dropping=False):
            super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:
        if not self._handle_import_drag(event, dropping=True):
            super().dropEvent(event)

    def _build_start_card(self) -> QWidget:
        return self._live_ui.build_start_card()

    def _build_live(self) -> QWidget:
        return self._live_ui.build_live()

    def show_start_card(self, *, reset: bool = False) -> None:
        closer = getattr(self, "_close_materials_dialog", None)
        if callable(closer) and not closer():
            return
        self._live_ui.show_start_card(reset=reset)

    def reset_start_card(self) -> None:
        self._live_ui.reset_start_card()

    def current_view_mode(self) -> str:
        return {PAGE_START: "start", PAGE_LIVE: "live"}.get(self._stack.currentIndex(), "browse")

    def is_on_start_card(self) -> bool:
        return self._stack.currentIndex() == PAGE_START

    def start_card_values(self):
        return self._live_ui.options_from_card()

    def set_start_card_fields(self, **kwargs) -> None:
        from sayink.ui import meeting_workspace_chrome as mwc
        mwc.set_start_card_fields_ui(self, **kwargs)

    def retry_unsaved_segments(self, meeting_id: str | None = None) -> tuple[bool, str]:
        from sayink.ui import meeting_workspace_chrome as mwc
        return mwc.retry_unsaved_segments_ui(self, meeting_id)

    def select_meetings_for_batch(self, meeting_ids: list[str] | tuple[str, ...]) -> None:
        from sayink.ui import meeting_workspace_chrome as mwc
        mwc.select_meetings_for_batch_ui(self, meeting_ids)

    def ui_state_snapshot(self) -> dict[str, object]:
        from sayink.ui import meeting_workspace_chrome as mwc
        return mwc.page_ui_snapshot(self)

    def trigger_export(self, scope: str = "all") -> None:
        self._export(scope=scope)

    def cancel_downloads(self) -> None:
        self._aux_dl.cancel()

    @property
    def running_workers(self):
        return self._aux_dl.running_workers

    def set_lane_levels(self, mic_level: float = 0.0, system_level: float = 0.0) -> None:
        self._live_ui.set_lane_levels(mic_level, system_level)

    def show_system_silent_warning(self, message: str = "") -> None:
        self._live_ui.show_system_silent_warning(message)

    def clear_system_silent_warning(self) -> None:
        self._live_ui.clear_system_silent_warning()

    def flush_pending_user_notes(self) -> bool:
        return self._live_ui.flush_pending_user_notes()

    def _follow_model_label(self) -> str:
        return self._live_ui.follow_model_label()

    def _update_card_notes(self) -> None:
        self._live_ui.update_card_notes()

    def _download_aux_models(self) -> None:
        self._live_ui.download_aux_models()

    # Delivery and speaker operations keep the same slots for Qt and external callers.

    def _toggle_edit(self) -> None:
        self._speaker_ui.toggle_edit()

    def _confirm_stale_minutes_delivery(self, *, copying: bool) -> bool:
        return self._speaker_ui.confirm_stale_minutes_delivery(copying=copying)

    def _regenerate_stale_batch(self, titles: dict[str, str]) -> None:
        self._speaker_ui.regenerate_stale_batch(titles)

    def _confirm_stale_batch_delivery(self, meeting_ids) -> bool:
        return self._speaker_ui.confirm_stale_batch_delivery(meeting_ids)

    def _outgoing_notes_text(self) -> str:
        return self._speaker_ui.outgoing_notes_text()

    def _copy_notes(self) -> None:
        self._speaker_ui.copy_notes()

    def _copy_current(self) -> None:
        self._speaker_ui.copy_current()

    def _copy_transcript(self) -> None:
        self._speaker_ui.copy_transcript()

    def _markdown_for_export_scope(
        self,
        record: MeetingRecord,
        scope: str,
        *,
        include_user_notes: bool | None = None,
    ) -> str:
        return self._speaker_ui.markdown_for_export_scope(record, scope, include_user_notes=include_user_notes)

    def _docx_metadata_rows(self, record: MeetingRecord) -> list[tuple[str, str]]:
        return self._speaker_ui.docx_metadata_rows(record)

    def export_meeting_to_path(
        self,
        meeting_id: str,
        path: str | Path,
        *,
        scope: str = "all",
        include_user_notes: bool | None = None,
    ) -> bool:
        return self._speaker_ui.export_meeting_to_path(meeting_id, path, scope=scope, include_user_notes=include_user_notes)

    def _export(self, scope: str = "all") -> None:
        self._speaker_ui.export(scope)

    def invalidate_local_audio_caches(self) -> None:
        self._speaker_ui.invalidate_local_audio_caches()

    def _clear_meeting_audio(self) -> None:
        self._speaker_ui.clear_meeting_audio()

    def _delete(self) -> None:
        self._speaker_ui.delete()

    def _on_transcript_link(self, url) -> None:
        self._speaker_ui.on_transcript_link(url)

    def _undo_merge(self) -> None:
        self._speaker_ui.undo_merge()

    def _undo_split(self) -> None:
        self._speaker_ui.undo_split()

    def _prompt_segment_text(self, seq: int, *, details: bool = False, meeting_id: str | None = None) -> None:
        self._speaker_ui.prompt_segment_text(seq, details=details, meeting_id=meeting_id)

    def _toggle_speaker_correction(self, enabled: bool) -> None:
        self._speaker_ui.toggle_speaker_correction(enabled)

    def _prompt_segment_speaker(self, seq: int, *, meeting_id: str | None = None) -> None:
        self._speaker_ui.prompt_segment_speaker(seq, meeting_id=meeting_id)

    def _remember_speaker_undo(self, meeting_id: str, seq: int, before: tuple) -> None:
        self._speaker_ui.remember_speaker_undo(meeting_id, seq, before)

    def _undo_speaker_correction(self) -> None:
        self._speaker_ui.undo_speaker_correction()

    def _prompt_rename_speaker(self, speaker_id: int, *, meeting_id: str | None = None) -> None:
        self._speaker_ui.prompt_rename_speaker(speaker_id, meeting_id=meeting_id)

    def _confirm_speaker_merge(
        self, speaker_id: int, name: str, *, meeting_id: str, scope: MergeScope,
    ) -> str:
        return self._speaker_ui.confirm_speaker_merge(speaker_id, name, meeting_id=meeting_id, scope=scope)

    def _rename_speaker(
        self,
        speaker_id: int,
        name: str,
        *,
        meeting_id: str | None = None,
        confirm_duplicate: bool = False,
    ) -> bool:
        return self._speaker_ui.rename_speaker(speaker_id, name, meeting_id=meeting_id, confirm_duplicate=confirm_duplicate)

    def _speaker_edit_status(self, meeting_id: str, text: str, *, transient: bool = False) -> None:
        self._speaker_ui.speaker_edit_status(meeting_id, text, transient=transient)

    def _populate_live_speaker_menu(self) -> None:
        self._speaker_ui.populate_live_speaker_menu()

    def _toggle_live_speaker_correction(self, enabled: bool) -> None:
        self._speaker_ui.toggle_live_speaker_correction(enabled)

    def _on_live_transcript_link(self, url) -> None:
        self._speaker_ui.on_live_transcript_link(url)

    def _custom_templates(self) -> list[dict]:
        custom = self._config.get("meeting.custom_templates", []) or []
        return [t for t in custom if isinstance(t, dict)]

    def _reload_templates(self) -> None:
        from sayink.ui.minutes_templates import populate_template_combo

        selected = self._template_combo.currentData() or self._config.get("meeting.template_id", "general")
        snapshot = (copy.deepcopy(self._custom_templates()), selected)
        if (
            self._template_combo.count() > 0
            and bool(self._template_menu.actions())
            and snapshot == self._templates_snapshot
        ):
            return
        populate_template_combo(self._template_combo, self._config, self._template_combo.currentData())
        if hasattr(self, "_batch_template_combo"):
            batch_cur = self._batch_template_combo.currentData() or self._config.get("meeting.template_id", "general")
            populate_template_combo(self._batch_template_combo, self._config, batch_cur)
        self._rebuild_template_menu()
        self._templates_snapshot = (
            copy.deepcopy(self._custom_templates()),
            self._template_combo.currentData() or self._config.get("meeting.template_id", "general"),
        )

    def _rebuild_template_menu(self) -> None:
        menu = self._template_menu
        menu.clear()
        current = self._template_combo.currentData()
        for index in range(self._template_combo.count()):
            action = menu.addAction(self._template_combo.itemText(index))
            action.setCheckable(True)
            action.setChecked(self._template_combo.itemData(index) == current)
            tip = self._template_combo.itemData(index, Qt.ItemDataRole.ToolTipRole)
            if tip:
                action.setToolTip(str(tip))
            action.triggered.connect(lambda _checked=False, idx=index: self._select_template(idx))
        menu.addSeparator()
        manage = menu.addAction("管理模板")
        manage.triggered.connect(self._manage_templates)
        self._sync_template_menu_tip()

    def _sync_template_menu(self) -> None:
        if not hasattr(self, "_template_menu"):
            return
        names = [self._template_combo.itemText(i) for i in range(self._template_combo.count())]
        actions = [action for action in self._template_menu.actions() if not action.isSeparator() and action.text() != "管理模板"]
        if [action.text() for action in actions] != names:
            self._rebuild_template_menu()
            return
        current = self._template_combo.currentData()
        for index, action in enumerate(actions):
            action.setChecked(self._template_combo.itemData(index) == current)
        self._sync_template_menu_tip()

    def _sync_template_menu_tip(self) -> None:
        self._apply_template_menu_label()

    def _template_menu_labels(self) -> list[str]:
        text = self._template_combo.currentText().strip()
        if not text:
            return ["模板"]
        short = text if len(text) <= 8 else text[:7] + "…"
        labels = [f"模板 · {short}", short, "模板"]
        unique: list[str] = []
        for label in labels:
            if label not in unique:
                unique.append(label)
        return unique

    def _apply_template_menu_label(self) -> None:
        """Show the current template on the collapsed button without wrapping the action row."""
        btn = self._template_menu_btn
        text = self._template_combo.currentText().strip()
        btn.setToolTip(f"当前模板：{text}" if text else "选择纪要模板")
        labels = self._template_menu_labels()
        bar = getattr(self, "_notes_bar", None)
        width = bar.width() if bar is not None else 0
        actions = []
        if bar is not None:
            actions = [
                widget
                for widget in (self._generate_btn, self._edit_btn, self._cancel_notes_edit_btn, self._copy_btn)
                if not widget.isHidden()
            ]
        if bar is None or width <= 0 or btn.isHidden() or not actions:
            chosen = labels[0]
        else:
            gap = bar._spacing
            avail = width - bar._span(actions) - gap
            chosen = labels[-1]
            previous = btn.text()
            for label in labels:
                btn.setText(label)
                if btn.sizeHint().width() <= avail:
                    chosen = label
                    break
            if btn.text() != previous and previous:
                btn.setText(previous)
        if btn.text() != chosen:
            btn.setText(chosen)

    def _select_template(self, index: int) -> None:
        if self._template_combo.currentIndex() != index:
            self._template_combo.setCurrentIndex(index)
        else:
            self._sync_template_menu()

    def _fit_template_cluster(self) -> None:
        """Keep post-meeting actions on one row when the window is narrow.

        The label, combo and 管理模板 stay inline when they fit. Otherwise they
        collapse into the 模板 menu so the notes body does not lose a row.
        """
        if self._fitting_templates or not hasattr(self, "_notes_bar"):
            return
        bar = self._notes_bar
        width = bar.width()
        if width <= 0:
            return
        full = (self._template_label, self._template_combo, self._manage_templates_btn)
        actions = [
            widget
            for widget in (self._generate_btn, self._edit_btn, self._cancel_notes_edit_btn, self._copy_btn)
            if not widget.isHidden()
        ]
        gap = bar._spacing if actions else 0
        compact = bar._span(list(full)) + gap + bar._span(actions) > width
        if compact == self._template_menu_btn.isVisible() and all(widget.isVisible() != compact for widget in full):
            self._apply_template_menu_label()
            return
        self._fitting_templates = True
        try:
            for widget in full:
                widget.setVisible(not compact)
            self._template_menu_btn.setVisible(compact)
            self._apply_template_menu_label()
        finally:
            self._fitting_templates = False

    def _manage_templates(self) -> None:
        from sayink.ui.minutes_templates import MinutesTemplatesDialog
        from sayink.ui.prompts import retire_modal_dialog

        dialog = MinutesTemplatesDialog(self._config, self._template_combo.currentData(), self)
        try:
            with _quiet_tooltips(self):
                accepted = dialog.exec() == QDialog.DialogCode.Accepted
            selected_tid = dialog.selected_template_id
        finally:
            retire_modal_dialog(dialog)
        if accepted:
            self._reload_templates()
            chosen = self._template_combo.findData(selected_tid)
            if chosen < 0:
                chosen = self._template_combo.findData(
                    str(self._config.get("meeting.template_id", "general") or "general")
                )
            if chosen < 0 and self._template_combo.count():
                chosen = 0
            if chosen >= 0:
                self._template_combo.setCurrentIndex(chosen)
            self._on_template_changed(self._template_combo.currentIndex())

    def _rebuild_versions_menu(self) -> None:
        menu = getattr(self, "_versions_menu", None)
        if menu is None:
            return
        menu.clear()
        if not self._detail_id or self._ctrl.generating_for == self._detail_id:
            empty = menu.addAction("暂无已保存版本")
            empty.setEnabled(False)
            return
        list_fn = getattr(self._store, "list_note_versions", None)
        versions = list_fn(self._detail_id) if callable(list_fn) else []
        if not versions:
            empty = menu.addAction("暂无已保存版本")
            empty.setEnabled(False)
            return
        current_notes = self._store.get_notes(self._detail_id)
        cur_md = (current_notes.markdown if current_notes is not None else "") or ""
        cur_tpl = (current_notes.template_id if current_notes is not None else "") or ""
        templates_by_id = {t.id: t.name for t in list_templates(self._custom_templates())}
        active_marked = False
        for ver in versions:
            kind_label = "精整正文" if ver.artifact_kind == "refine" else "纪要"
            tpl_name = templates_by_id.get(ver.template_id, ver.template_id or ("手写" if ver.user_edited else kind_label))
            stamp = _format_dt(ver.generated_at) if ver.generated_at else ""
            src_tag = "手动修改" if ver.user_edited else "AI 生成"
            is_current = (not active_marked) and ver.markdown == cur_md and ver.template_id == cur_tpl
            if is_current:
                active_marked = True
            label = f"[{kind_label}] {tpl_name} · {src_tag}"
            if stamp:
                label += f" ({stamp})"
            if is_current:
                label += " · 当前"
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(is_current)
            act.triggered.connect(lambda _checked=False, vid=ver.id: self._switch_to_note_version(vid))

    def _switch_to_note_version(self, version_id: int) -> None:
        if not self._detail_id or self._ctrl.generating_for == self._detail_id:
            return
        if self._editing_notes and not self._abandon_open_notes_edit(
            title="切换历史成果版本",
            prompt="放弃当前编辑并切换到所选版本？",
        ):
            return
        self._drafts.pop_pending_template(self._detail_id)
        activate_fn = getattr(self._ctrl, "activate_note_version", None)
        ok = bool(activate_fn(self._detail_id, int(version_id))) if callable(activate_fn) else False
        self._switch_tab(0)
        self._render_detail()
        if not ok:
            self._set_status("未能切换到所选版本，当前内容保持不变。", tone="error")
            return
        self._set_status(f"已切换到所选{self._result_label()}版本。")
