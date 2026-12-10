"""Meeting page actions kept beside the page so the page module stays reviewable."""

from __future__ import annotations

from pathlib import Path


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
        from sayink.ui.meeting_page import PAGE_BROWSE

        button = getattr(self, "_return_live_btn", None)
        if button is None:
            return
        show = self._stack.currentIndex() == PAGE_BROWSE and bool(getattr(self._ctrl, "is_active", False))
        button.setVisible(show)

    def _return_to_live_meeting(self) -> None:
        from sayink.ui.meeting_page import PAGE_LIVE

        if not getattr(self._ctrl, "is_active", False):
            self._sync_live_return_banner()
            return
        if not self._flush_bound_title(sync=True) or not self._save_notes_draft(announce=True) or not self._save_record_notes():
            return
        self._audio_player.stop()
        self._stack.setCurrentIndex(PAGE_LIVE)

    def prepare_to_start_meeting(self) -> bool:
        if not self.flush_all_drafts(sync=True):
            self._set_status("会议资料尚未保存，请先保存后再开始。")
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
        from sayink.ui.prompts import confirm_box

        box, accept = confirm_box(
            self,
            title,
            prompt,
            accept="放弃编辑并恢复",
            cancel="返回",
            destructive=True,
            informative_text="当前编辑框里还没保存的修改会被丢掉。",
        )
        box.exec()
        if box.clickedButton() is not accept:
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

    def _ask_remote_minutes(self, template_id: str, *, batch: bool) -> tuple[bool, bool | None]:
        """Confirm a remote minutes host and remember whether notes may be sent."""
        from sayink.meeting_session import minutes_remote_origin
        from sayink.ui.meeting_workspace_chrome import confirm_remote_ai_consent

        origin = minutes_remote_origin(self._config)
        refinement = self._is_refinement(template_id)
        if not origin:
            return True, None
        needs_host = bool(self._ctrl.remote_host_needing_confirmation())
        needs_choice = (not refinement) and (not bool(self._config.get("meeting.notes_choice_made", False)))
        if needs_host or needs_choice:
            ok, include_notes = confirm_remote_ai_consent(
                self, origin, is_refinement=refinement, batch=batch,
            )
            if not ok:
                return False, None
            if needs_host:
                self._ctrl.confirm_remote_host(origin)
            if include_notes is not None:
                self._config.set("meeting.send_user_notes", bool(include_notes))
                self._config.set("meeting.notes_choice_made", True)
            return True, include_notes
        if refinement:
            return True, None
        return True, bool(self._config.get("meeting.send_user_notes", True))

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

    def _save_participants(self) -> None:
        meeting_id = self._detail_id
        edit = getattr(self, "_participants_edit", None)
        if not meeting_id or edit is None:
            return
        text = edit.text().strip()
        record = self._store.get_meeting(meeting_id)
        if record is None or (record.participants or "") == text:
            return
        if not self._ctrl.update_meeting(meeting_id, participants=text):
            self._set_status("参会人尚未保存，输入已保留。")
            return
        if not self._store.flush():
            self._set_status("参会人尚未保存，输入已保留。")
            return
        self._announce_materials_updated(meeting_id)

    @staticmethod
    def _draft_untouched(text: str, notes) -> bool:
        """True when the editor holds nothing beyond the saved notes.

        An empty 「手写纪要」 editor on a meeting without notes is not a draft:
        saving "" would only dequeue (or cancel) the AI minutes it is waiting for.
        """
        if notes is None:
            return not text.strip()
        return text == notes.markdown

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


