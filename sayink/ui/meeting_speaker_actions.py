"""Delivery, export, and speaker editing actions composed by MeetingPage."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PyQt6.QtWidgets import QDialog, QMessageBox

from sayink.ui.clipboard import COPY_FAILED_TEXT
from sayink.meeting_session import (
    IMPORT_SOURCE,
    MEDIA_SOURCE,
    MeetingState,
    minutes_settings_complete,
    transcript_lines,
)
from sayink.meeting_store import (
    STATUS_ENDED,
    STATUS_INTERRUPTED,
    STATUS_LIVE,
    MeetingRecord,
    MergeScope,
    now_ms,
)
from sayink.ui.history_window import freeze_widget_updates
from sayink.ui.meeting_host_protocol import PAGE_LIVE, MeetingWorkspaceHostProtocol
from sayink.ui.meeting_views import (
    _duration_label,
    _format_dt,
    _position_label,
    _speaker_source,
)


class MeetingSpeakerActions:
    def __init__(self, host: MeetingWorkspaceHostProtocol) -> None:
        self._host: Any = host

    def toggle_edit(self) -> None:
        h = self._host
        if not h._detail_id:
            return
        if h._editing_notes:
            h._save_open_minutes()
            return
        notes = h._store.get_notes(h._detail_id)
        partial = None
        if notes is not None and (notes.markdown or "").strip():
            initial = notes.markdown
        else:
            partial = h._active_partial_draft()
            initial = partial.markdown if partial is not None and partial.markdown else ""
        h._notes_edit.setPlainText(initial)
        if partial is not None:
            # Compare with the editor's normalized newlines, including after Undo.
            h._drafts.partial_edit_text = h._notes_edit.toPlainText()
        h._editing_notes = True
        h._notes_edit.setFocus()
        h._render_detail()

    def confirm_stale_minutes_delivery(self, *, copying: bool) -> bool:
        """Ask before minutes that no longer match the transcript leave the app.

        Transcript-only export does not call this. Returns True when delivery
        should continue.
        """
        h = self._host
        notes = h._store.get_notes(h._detail_id) if h._detail_id else None
        if notes is None or not notes.transcript_changed:
            return True
        from sayink.ui import meeting_page as mp
        box = mp.QMessageBox(h)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("纪要需核对")
        box.setText("文字稿已更正，当前纪要仍可能沿用更正前的负责人。")
        box.setInformativeText("先回到文字稿核对，重新生成，或继续外发并在正文标明待核对。")
        review = box.addButton("先核对", QMessageBox.ButtonRole.ActionRole)
        regenerate = box.addButton("重新生成", QMessageBox.ButtonRole.ActionRole)
        deliver = box.addButton(
            "仍复制并标明待核对" if copying else "仍导出并标明待核对",
            QMessageBox.ButtonRole.AcceptRole,
        )
        cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(review)
        box.setEscapeButton(cancel)
        from sayink.ui.prompts import retire_modal_dialog, style_message_box

        style_message_box(box, primary=deliver)
        try:
            with mp._quiet_tooltips(h):
                box.exec()
            clicked = box.clickedButton()
        finally:
            retire_modal_dialog(box)
        if clicked == review:
            h._tab_transcript.click()
            return False
        if clicked == regenerate:
            h._generate()
            return False
        return clicked == deliver

    @staticmethod
    def _batch_title_list(titles: list[str]) -> str:
        listed = "\n".join(f"· {title}" for title in titles[:8])
        if len(titles) > 8:
            listed += f"\n· 另有 {len(titles) - 8} 场"
        return listed

    def regenerate_stale_batch(self, titles: dict[str, str]) -> None:
        h = self._host
        if not minutes_settings_complete(h._config):
            h.configure_requested.emit()
            return
        if not h.flush_all_drafts(sync=True):
            from sayink.ui.meeting_workspace_chrome import announce_materials_unsaved

            announce_materials_unsaved(h, "会议资料尚未保存，请先保存后再生成。")
            return

        pending = {}
        for mid in titles:
            if h._ctrl.generating_for == mid:
                continue
            job = h._ctrl.queued_generation(mid)
            if job is not None and not job.failed and job.not_before <= now_ms():
                continue
            notes = h._store.get_notes(mid)
            if notes is not None and notes.transcript_changed:
                pending[mid] = notes

        from sayink.ui import meeting_page as mp
        edited = [mid for mid, notes in pending.items() if notes.user_edited]
        if edited:
            box = mp.QMessageBox(h)
            box.setWindowTitle("保留手动修改的纪要")
            box.setIcon(QMessageBox.Icon.Warning)
            box.setTextFormat(mp.Qt.TextFormat.PlainText)
            box.setText(f"以下 {len(edited)} 场会议包含手动修改，重新生成会替换当前正文。")
            box.setInformativeText(
                self._batch_title_list([titles[mid] for mid in edited])
                + "\n替换后可在会议的「更多」菜单恢复手动修改版。"
            )
            if len(edited) > 8:
                box.setDetailedText("\n".join(titles[mid] for mid in edited))
            skip = box.addButton("跳过手写稿", QMessageBox.ButtonRole.ActionRole) if len(edited) < len(pending) else None
            replace = box.addButton("确认替换并重新生成", QMessageBox.ButtonRole.DestructiveRole)
            cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(skip or cancel)
            box.setEscapeButton(cancel)
            from sayink.ui.prompts import retire_modal_dialog

            mp._style_dialog_box(box)
            try:
                with mp._quiet_tooltips(h):
                    box.exec()
                clicked_edit = box.clickedButton()
            finally:
                retire_modal_dialog(box)
            if skip is not None and clicked_edit == skip:
                for mid in edited:
                    del pending[mid]
            elif clicked_edit != replace:
                return

        if not pending:
            h._set_status("没有需要重新生成的会议，正在处理的会议会跳过。")
            return
        templates = {mid: notes.template_id or "general" for mid, notes in pending.items()}
        regular = {mid for mid, template in templates.items() if not h._is_refinement(template)}
        first = next((mid for mid in pending if mid in regular), next(iter(pending)))
        ok, include_notes = h._ask_remote_minutes(
            templates[first], batch=True, meeting_ids=list(pending),
        )
        if not ok:
            return

        queued = 0
        for mid, notes in pending.items():
            if h._store.get_notes(mid) != notes:
                continue
            if notes.user_edited and notes.markdown:
                h._drafts.user_markdown_backups[mid] = notes.markdown
            if h._ctrl.generate(
                mid, template_id=templates[mid], include_user_notes=include_notes if mid in regular else False,
            ):
                queued += 1
        if queued:
            h._set_status(f"已提交 {queued} 场重新生成，跳过 {len(titles) - queued} 场。完成后请重新导出。")
        else:
            h._set_status("未提交重新生成，请检查会议状态。")

    def confirm_stale_batch_delivery(self, meeting_ids) -> bool:
        """One choice for every selected meeting whose minutes no longer match the transcript."""
        h = self._host
        stale = {}
        for meeting_id in meeting_ids:
            notes = h._store.get_notes(meeting_id)
            record = h._store.get_meeting(meeting_id)
            if notes is not None and notes.transcript_changed and record is not None:
                stale[meeting_id] = record.display_title
        if not stale:
            return True
        from sayink.ui.prompts import retire_modal_dialog, style_message_box

        from sayink.ui import meeting_page as mp
        listed = self._batch_title_list(list(stale.values()))
        box = mp.QMessageBox(h)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("纪要需核对")
        box.setText(f"所选 {len(stale)} 场会议的文字稿已更正，纪要仍可能沿用更正前的负责人。")
        box.setInformativeText(listed + "\n仍导出时，每场都会标明待核对。")
        if len(stale) > 8:
            box.setDetailedText("\n".join(stale.values()))
        review = box.addButton("先核对", QMessageBox.ButtonRole.ActionRole)
        regenerate = box.addButton("重新生成", QMessageBox.ButtonRole.ActionRole)
        deliver = box.addButton("仍导出并标明待核对", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(review)
        box.setEscapeButton(cancel)
        style_message_box(box, primary=deliver)
        try:
            with mp._quiet_tooltips(h):
                box.exec()
            clicked = box.clickedButton()
        finally:
            retire_modal_dialog(box)
        if clicked == review:
            h.show_meeting(next(iter(stale)))
            h._tab_transcript.click()
            return False
        if clicked == regenerate:
            h._regenerate_stale_batch(stale)
            return False
        return clicked == deliver

    def outgoing_notes_text(self) -> str:
        h = self._host
        text = h._current_notes_text()
        if not text.strip() or not h._detail_id:
            return text
        banner = h._ctrl.stale_minutes_banner(h._detail_id)
        if banner and not text.lstrip().startswith("> 待核对：文字稿已更正"):
            text = banner + text
        record = h._store.get_meeting(h._detail_id)
        if record and record.integrity_notice:
            text = f"> 完整性提醒：{record.integrity_notice}\n\n" + text
        names_notice_fn = getattr(h._ctrl, "unconfirmed_names_notice", None)
        names_notice = names_notice_fn(h._detail_id, markdown=True) if callable(names_notice_fn) else ""
        if names_notice and names_notice not in text:
            text = f"{names_notice}\n\n" + text
        return text

    def copy_notes(self) -> None:
        h = self._host
        if not h._confirm_stale_minutes_delivery(copying=True):
            return
        text = h._outgoing_notes_text()
        if not text:
            return
        from sayink.ui import meeting_page as mp
        notes = h._store.get_notes(h._detail_id) if h._detail_id else None
        is_partial = not h._editing_notes and (notes is None or not (notes.markdown or "").strip())
        if h._editing_notes:
            done = "已复制当前草稿"
        elif is_partial:
            done = "已复制部分完成草稿"
        else:
            done = "已复制精整正文" if h._result_label() == "精整正文" else "已复制纪要 Markdown"
        h._set_status(done if mp.copy_text(text) else COPY_FAILED_TEXT)

    def copy_current(self) -> None:
        h = self._host
        if h._content_stack.currentIndex() == 0:
            h._copy_notes()
        else:
            h._copy_transcript()

    def copy_transcript(self) -> None:
        h = self._host
        if h._detail_id:
            text = h._ctrl.transcript_text(h._detail_id)
            if text:
                from sayink.ui import meeting_page as mp
                h._set_status("已复制文字稿" if mp.copy_text(text) else COPY_FAILED_TEXT)

    def markdown_for_export_scope(
        self,
        record: MeetingRecord,
        scope: str,
        *,
        include_user_notes: bool | None = None,
    ) -> str:
        h = self._host
        if scope == "transcript":
            return h._ctrl.export_transcript_markdown(record.id)
        if scope == "notes":
            return h._outgoing_notes_text()
        eff_notes = (
            False
            if scope == "share"
            else (
                (not bool(getattr(record, "local_only", False)))
                if include_user_notes is None
                else bool(include_user_notes)
            )
        )
        notes = h._store.get_notes(record.id)
        has_inline_draft = h._editing_notes or (
            record.id == h._detail_id
            and (notes is None or not (notes.markdown or "").strip())
            and bool(h._current_notes_text(notes).strip())
        )
        if has_inline_draft:
            supplement = h._ctrl.supplements_markdown(record.id, include_user_notes=eff_notes)
            text = h._outgoing_notes_text().rstrip()
            if supplement:
                text += "\n\n" + supplement
            text += "\n\n## 文字稿\n\n" + h._ctrl.transcript_text(record.id) + "\n"
            return text
        return h._ctrl.export_markdown(record.id, include_user_notes=eff_notes)

    def docx_metadata_rows(self, record: MeetingRecord) -> list[tuple[str, str]]:
        h = self._host
        rows: list[tuple[str, str]] = [("时间", _format_dt(record.started_at))]
        if record.ended_at:
            rows.append(("时长", _duration_label(record.duration_ms)))
        if (record.participants or "").strip():
            rows.append(("参会人", record.participants.strip()))
        unconfirmed_fn = getattr(h._ctrl, "unconfirmed_speaker_names", None)
        unconfirmed = unconfirmed_fn(record.id) if callable(unconfirmed_fn) else {}
        if unconfirmed:
            rows.append(("建议姓名", f"{'、'.join(unconfirmed.values())}（来自原文自报，待确认）"))
        return rows

    def export_meeting_to_path(
        self,
        meeting_id: str,
        path: str | Path,
        *,
        scope: str = "all",
        include_user_notes: bool | None = None,
    ) -> bool:
        """Public contract writing ``meeting_id`` to ``path`` (.md, .docx, .txt, or .srt)."""
        h = self._host
        from sayink.ui import meeting_workspace_chrome as mwc
        return mwc.export_meeting_to_path(
            h,
            meeting_id,
            path,
            scope=scope,
            include_user_notes=include_user_notes,
        )

    def export(self, scope: str = "all") -> None:
        h = self._host
        from sayink.ui import meeting_workspace_chrome as mwc
        mwc.export_single_meeting(h, scope=scope)

    def invalidate_local_audio_caches(self) -> None:
        """Unload any local recovery playback source and reset cached audio path lookups."""
        h = self._host
        cur = str(h._audio_player.audio_path or "").strip()
        if cur:
            cfg_dir = getattr(h._config, "config_dir", None)
            if cfg_dir is not None:
                try:
                    if Path(cur).resolve().is_relative_to((Path(cfg_dir) / "audio-recovery").resolve()):
                        h._audio_player.unload_source()
                except OSError:
                    h._audio_player.unload_source()
        h._meeting_audio_paths.clear()
        h._recovery_audio_cache.clear()
        no_audio = getattr(h, "_no_audio_meeting_ids", None)
        if isinstance(no_audio, set):
            no_audio.clear()
        if h._detail_id and not h._batch_mode:
            h._render_detail()

    def clear_meeting_audio(self) -> None:
        h = self._host
        record = h._store.get_meeting(h._detail_id) if h._detail_id else None
        if record is None or record.status == STATUS_LIVE or record.source in (MEDIA_SOURCE, IMPORT_SOURCE):
            return
        resolved = h._resolve_meeting_audio_path(record)
        if not resolved:
            return
        from sayink.ui.prompts import confirm_box, retire_modal_dialog

        from sayink.ui import meeting_page as mp
        box, confirm_btn = confirm_box(
            h,
            "仅删除本场录音",
            f"仅删除「{record.display_title}」的本机录音？",
            accept="删除录音",
            cancel="取消",
            destructive=True,
            informative_text="文字稿、笔记、标记与纪要会完整保留；删除后无法回放录音，且不可撤销。",
        )
        try:
            with mp._quiet_tooltips(h):
                box.exec()
            confirmed_clear = box.clickedButton() == confirm_btn
        finally:
            retire_modal_dialog(box)
        if not confirmed_clear:
            return
        temp_wav_targets = h._audio_player.collect_temp_wavs_for_audio_paths(
            [item for item in (record.audio_path, resolved) if item]
        )
        with freeze_widget_updates(h):
            h._audio_player.unload_source()
            cleared_ok = h._ctrl.clear_meeting_audio(record.id)
            if not cleared_ok:
                h._set_status("录音删除失败，请重试。", tone="error")
                h._render_detail()
                return
            h._audio_player.remove_temp_wavs(temp_wav_targets)
            h._meeting_audio_paths.pop(record.id, None)
            h._recovery_audio_cache.pop(record.id, None)
            no_audio = getattr(h, "_no_audio_meeting_ids", None)
            if isinstance(no_audio, set):
                no_audio.add(record.id)
            h._render_detail()
            h._set_status("已删除本场录音，文字稿与纪要已保留。")

    def delete(self) -> None:
        h = self._host
        record = h._store.get_meeting(h._detail_id) if h._detail_id else None
        if record is None:
            return
        from sayink.ui import meeting_page as mp
        if record.status == STATUS_LIVE and h._ctrl.current_id == record.id:
            box = mp.QMessageBox(h)
            box.setWindowTitle("会议进行中")
            box.setIcon(QMessageBox.Icon.Information)
            box.setText("请先结束会议，再删除记录。")
            box.addButton("确定", QMessageBox.ButtonRole.AcceptRole)
            from sayink.ui.prompts import retire_modal_dialog

            mp._style_dialog_box(box)
            try:
                with mp._quiet_tooltips(h):
                    box.exec()
            finally:
                retire_modal_dialog(box)
            return
        from sayink.ui.prompts import confirm_box, retire_modal_dialog

        box, delete = confirm_box(
            h,
            "删除会议",
            f"删除「{record.display_title}」？",
            accept="删除",
            cancel="取消",
            destructive=True,
            informative_text="文字稿、笔记、标记与纪要会一起删除，无法撤销。",
        )
        try:
            with mp._quiet_tooltips(h):
                box.exec()
            confirmed_del = box.clickedButton() == delete
        finally:
            retire_modal_dialog(box)
        if not confirmed_del:
            return
        temp_wav_targets = h._audio_player.collect_temp_wavs_for_audio_paths(
            [record.audio_path] if record.audio_path else ()
        )
        with freeze_widget_updates(h):
            h._audio_player.unload_source()
            deleted_ok = h._ctrl.delete_meeting(record.id) is not False
            h._refresh_timer.stop()
            h._pending_refresh_id = ""
            if not deleted_ok:
                h._set_status("会议删除失败，请重试。", tone="error")
                h.refresh()
                return
            h._audio_player.remove_temp_wavs(temp_wav_targets)
            h._editing_notes = False
            h._detail_id = ""
            h._drafts.title_meeting_id = ""
            h.refresh()

    def on_transcript_link(self, url) -> None:
        h = self._host
        if url.scheme() == "seek-ms" and url.path().isdigit():
            offset_ms = int(url.path())
            if h._audio_player.audio_path:
                h._audio_player.show()
                h._audio_player.seek_ms(offset_ms, autoplay=True)
        elif url.scheme() == "speaker" and url.path().isdigit():
            h._prompt_rename_speaker(int(url.path()))
        elif (url.scheme() == "review" and url.path().isdigit() and h._transcript_editable) or (url.scheme() == "segment" and url.path().isdigit() and h._correcting_speakers):
            h._prompt_segment_speaker(int(url.path()))
        elif url.scheme() == "edit-segment" and url.path().isdigit():
            h._prompt_segment_text(int(url.path()))
        elif url.scheme() in ("edited-segment", "details-segment") and url.path().isdigit():
            h._prompt_segment_text(int(url.path()), details=True)

    def undo_merge(self) -> None:
        h = self._host
        mid = h._detail_id
        if not mid or not h._save_notes_draft() or mid != h._detail_id:
            return
        if not h._ctrl.undo_merge(mid):
            h._set_status("合并后的内容已变化或无法写入。请核对当前会议，未覆盖后续修改。", tone="error")
            return
        h._live_ui.invalidate_speaker_undo(mid)
        h._render_detail()
        h._set_status("已撤销合并，恢复两组发言、姓名和原纪要。")

    def undo_split(self) -> None:
        h = self._host
        mid = h._detail_id
        if not mid or not h._save_notes_draft():
            return
        if not h._ctrl.undo_split(mid):
            h._set_status("拆分后的内容已变化或无法写入。请核对两段，未覆盖后续修改。", tone="error")
            return
        h._live_ui.invalidate_speaker_undo(mid)
        h._render_detail()
        h._set_status("已撤销拆分，恢复原文和发言人。")

    def prompt_segment_text(self, seq: int, *, details: bool = False, meeting_id: str | None = None) -> None:
        h = self._host
        meeting_id = meeting_id or h._detail_id
        record = h._store.get_meeting(meeting_id) if meeting_id else None
        if record is None:
            return
        generating = h._ctrl.generating_for == record.id
        live_session = record.status == STATUS_LIVE and h._ctrl.current_id == record.id
        draining = live_session and h._ctrl.state is MeetingState.DRAINING
        live_editable = live_session and h._ctrl.state in (MeetingState.LIVE, MeetingState.PAUSED) and not generating
        read_only = generating or draining or (record.status == STATUS_LIVE and (details or not live_editable))
        if read_only and not details:
            return
        if not read_only and not h._save_notes_draft():
            return
        get_seg = getattr(h._store, "get_segment", None)
        segment = (
            get_seg(record.id, seq)
            if callable(get_seg)
            else next((s for s in h._store.get_segments(record.id) if s.seq == seq), None)
        )
        if segment is None:
            return
        names = h._ctrl.speaker_names(record.id)
        line = transcript_lines([segment], record.started_at)
        if not line:
            return
        speaker = ((names.get(line[0].speaker_id) or f"说话人{line[0].speaker_id}")
                   if line[0].speaker_id > 0 else "说话人待确认")
        position = _position_label(line[0].offset_ms)
        if record.source == IMPORT_SOURCE and record.ended_at is None:
            position = ""
            if line[0].speaker_id <= 0:
                speaker = "本段"
        detail_text = ""
        if details:
            auto_names = {s.speaker_id for s in h._store.get_speakers(record.id)
                          if s.suggested_name and not s.display_name and not s.name_locked}
            detail_text = "姓名来源：" + _speaker_source(segment.speaker_id, names, auto_names)
            if segment.speaker_locked:
                detail_text += "\n发言归属：已手动更正，仅作用于本段。"
            if segment.corrected_text:
                detail_text += "\n正文：已编辑，修改前的原文保留如下。"
        before_text = (segment.corrected_text or segment.polished_text or segment.raw_text or "").strip()
        split_options = {}
        if not read_only and record.status in (STATUS_ENDED, STATUS_INTERRUPTED):
            ids = h._store.speaker_ids_in_segments(record.id)
            split_options = {
                "split_at": lambda cut, a, b: h._ctrl.split_segment(segment, cut, a, b),
                "split_choices": h._live_ui._speaker_choices(record.id, ids, names, live=False),
            }
        from sayink.ui.prompts import retire_modal_dialog

        from sayink.ui import meeting_page as mp
        dialog = mp._SegmentTextDialog(
            segment, position=position, speaker=speaker, **split_options,
            save_text=lambda text: h._ctrl.save_segment_text(record.id, seq, text), parent=h,
            details=detail_text, read_only=read_only,
        )
        try:
            with mp._quiet_tooltips(h):
                accepted = dialog.exec() == QDialog.DialogCode.Accepted
            did_split = bool(getattr(dialog, "did_split", False))
            corrected_val = dialog.corrected_text
        finally:
            retire_modal_dialog(dialog)
        if accepted and did_split:
            h._live_ui.invalidate_speaker_undo(record.id)
            h._render_detail()
            h._set_status("已拆为两段。分界时间按字数估算，可撤销拆分。")
        elif accepted:
            h._post_segment_text_saved(
                record,
                seq,
                before_text=before_text,
                corrected_text=corrected_val,
            )

    def toggle_speaker_correction(self, enabled: bool) -> None:
        h = self._host
        h._correcting_speakers = enabled
        h._render_detail()

    def prompt_segment_speaker(self, seq: int, *, meeting_id: str | None = None) -> None:
        h = self._host
        h._live_ui.prompt_segment_speaker(seq, meeting_id=meeting_id)

    def remember_speaker_undo(self, meeting_id: str, seq: int, before: tuple) -> None:
        h = self._host
        h._live_ui.remember_speaker_undo(meeting_id, seq, before)

    def undo_speaker_correction(self) -> None:
        h = self._host
        h._live_ui.undo_speaker_correction()

    def prompt_rename_speaker(self, speaker_id: int, *, meeting_id: str | None = None) -> None:
        h = self._host
        meeting_id = meeting_id or h._detail_id
        if not meeting_id:
            return
        record = h._store.get_meeting(meeting_id)
        if record is None:
            return
        live = record.status == STATUS_LIVE
        if h._ctrl.generating_for == meeting_id:
            h._speaker_edit_status(meeting_id, "纪要生成中，请在完成后为说话人命名。")
            return
        if live and (h._ctrl.current_id != meeting_id or h._ctrl.state is MeetingState.DRAINING):
            return
        current = h._ctrl.speaker_names(meeting_id).get(speaker_id, "")
        prefill = current
        scope = ("这组已有发言和后续归入本组的发言都会使用该姓名；留空恢复编号。" if live else
                 "会更新这一组发言的名称和纪要中的称呼；留空恢复编号。")
        from sayink.ui.prompts import prompt_text
        row = next((r for r in h._store.get_speakers(meeting_id) if r.speaker_id == speaker_id), None)
        suggested = bool(row and row.suggested_name and not row.display_name and not row.name_locked)
        locked = bool(row and row.name_locked)
        if not live:
            from sayink.speaker_naming import introduction_candidates, speaker_intro_conflict

            spoken = transcript_lines(h._store.get_segments(meeting_id), record.started_at, prefer_polished=False)
            conflict = speaker_intro_conflict(spoken, speaker_id, current)
            if conflict and locked:
                scope += f"\n自报姓名已变为{conflict}，当前锁定的是{current}。确认将保留这个姓名。"
            elif conflict:
                scope += f"\n自报姓名已变为{conflict}，当前建议仍是{current or '编号'}。确认将改用自报姓名。"
                prefill = conflict
            else:
                candidates = introduction_candidates(spoken).get(speaker_id, ())
                if candidates and not current:
                    scope += "\n待确认候选：" + "、".join(candidates) + "。确认后才会用作这组姓名。"
                    if len(candidates) == 1:
                        prefill = candidates[0]
        if suggested:
            from sayink.speaker_naming import infer_speaker_names

            evidence: dict[int, list[str]] = {}
            lines = transcript_lines(h._store.get_segments(meeting_id), record.started_at, prefer_polished=False)
            infer_speaker_names(lines, evidence=evidence)
            scope += "\n姓名来自原文自报。"
            for source in evidence.get(speaker_id, ())[:3]:
                scope += f"\n「{source}」"
        key = (meeting_id, speaker_id)
        name = prompt_text(
            h, "为整组说话人命名",
            f"「说话人{speaker_id}」的显示名称\n{scope}",
            h._speaker_name_drafts.get(key, prefill),
            suggested_name=suggested,
        )
        if name is not None:
            h._speaker_name_drafts[key] = name
            if live and (h._ctrl.current_id != meeting_id or h._ctrl.state is MeetingState.DRAINING):
                h._speaker_edit_status(meeting_id, "会议已结束或正在整理，姓名尚未保存，请在会后重新命名。")
                return
            if h._rename_speaker(speaker_id, name, meeting_id=meeting_id, confirm_duplicate=True):
                h._speaker_name_drafts.pop(key, None)
        else:
            h._speaker_name_drafts.pop(key, None)

    def confirm_speaker_merge(
        self, speaker_id: int, name: str, *, meeting_id: str, scope: MergeScope,
    ) -> str:
        h = self._host
        from sayink.ui.prompts import confirm_box, retire_modal_dialog

        from sayink.ui import meeting_page as mp
        moving = sum(1 for _, sid, _, _ in scope.members if sid == speaker_id)
        source_name = h._ctrl.speaker_names(meeting_id).get(speaker_id) or f"说话人{speaker_id}"
        live = scope.status == STATUS_LIVE
        accept = "永久并入" if live else "确认合并"
        undo_hint = "之后不能自动拆开。" if live else "本次打开应用期间，继续编辑前可撤销合并。"
        box, merge_btn = confirm_box(
            h,
            "合并说话人",
            f"「{name}」已经是另一组发言的姓名。",
            accept=accept,
            cancel="取消",
            destructive=True,
            informative_text=(
                f"「{source_name}」（说话人{speaker_id}）的 {moving} 段发言会并入「{name}」（说话人{scope.target}）。{undo_hint}"
                f"合并后的姓名是「{name}」。也可以保留两组，并为当前组加上区分称呼。"
            ),
        )
        keep_btn = box.addButton("保留两组并区分", QMessageBox.ButtonRole.ActionRole)
        try:
            with mp._quiet_tooltips(h):
                box.exec()
            clicked = box.clickedButton()
            label = clicked.text() if clicked is not None else ""
        finally:
            retire_modal_dialog(box)
        if clicked == keep_btn or label == "保留两组并区分":
            return "distinguish"
        if clicked == merge_btn or label == accept:
            return "merge"
        return "cancel"

    def rename_speaker(
        self,
        speaker_id: int,
        name: str,
        *,
        meeting_id: str | None = None,
        confirm_duplicate: bool = False,
    ) -> bool:
        h = self._host
        meeting_id = meeting_id or h._detail_id
        if not meeting_id:
            return False
        if meeting_id == h._detail_id and not h._save_notes_draft():
            return False
        name = name.strip()
        if name:
            existing_names = h._ctrl.speaker_names(meeting_id)
            duplicate_sids = sorted(
                sid for sid, existing in existing_names.items()
                if sid != speaker_id and (existing or "").strip() == name
            )
            if duplicate_sids:
                choice = "merge"
                scope = None
                if confirm_duplicate:
                    scope = h._store.merge_scope(meeting_id, speaker_id, duplicate_sids[0])
                    if not scope:
                        h._speaker_edit_status(meeting_id, "无法核对合并范围，请重试。")
                        return False
                    choice = h._confirm_speaker_merge(speaker_id, name, meeting_id=meeting_id, scope=scope)
                if choice == "distinguish":
                    name = f"{name}（说话人{speaker_id}）"
                elif choice in ("merge", True):
                    target_sid = duplicate_sids[0]
                    merge_fn = getattr(h._ctrl, "merge_speakers", None)
                    if callable(merge_fn):
                        guard = {"expected_scope": scope} if scope else {}
                        merged = bool(merge_fn(meeting_id, speaker_id, target_sid, confirmed_name=name, **guard))
                    else:
                        segments = [
                            s for s in h._store.get_segments(meeting_id)
                            if int(s.speaker_id) == int(speaker_id)
                        ]
                        merged = True
                        for seg in segments:
                            if not h._ctrl.correct_segment_speaker(meeting_id, seg.seq, target_sid):
                                merged = False
                                break
                        if merged:
                            cleared = h._ctrl.rename_speaker(meeting_id, speaker_id, "")
                            renamed = h._ctrl.rename_speaker(meeting_id, target_sid, name)
                            merged = cleared is not None and renamed is not None
                    if not merged:
                        if scope and h._store.merge_scope(meeting_id, speaker_id, target_sid) != scope:
                            h._speaker_edit_status(meeting_id, "发言或姓名已变化，合并未执行。请重新核对段数和目标。")
                            return False
                        h._speaker_edit_status(meeting_id, "姓名尚未保存，请在整理完成后重试。")
                        return False
                    h._live_ui.invalidate_speaker_undo(meeting_id)
                    saved_name = h._ctrl.speaker_names(meeting_id).get(target_sid) or name
                    h._speaker_edit_status(
                        meeting_id,
                        f"已将说话人{speaker_id}并入「{saved_name}」",
                        transient=True,
                    )
                    return True
                else:
                    return False
        if h._ctrl.rename_speaker(meeting_id, speaker_id, name) is None:
            h._speaker_edit_status(meeting_id, "姓名尚未保存，请在整理完成后重试。")
            return False
        h._speaker_edit_status(meeting_id, f"已将说话人{speaker_id}改为「{name}」" if name else
                                  f"已恢复「说话人{speaker_id}」", transient=True)
        return True

    def speaker_edit_status(self, meeting_id: str, text: str, *, transient: bool = False) -> None:
        h = self._host
        if h._stack.currentIndex() == PAGE_LIVE and h._drafts.live_meeting_id == meeting_id:
            h._live_feedback_timer.stop()
            h._render_live()
            h._live_speaker_feedback.setText(text)
            h._live_speaker_feedback.show()
            if transient:
                h._live_feedback_timer.start(4000)
        elif h._detail_id == meeting_id:
            h._render_detail()
            h._set_status(text, transient=transient)

    def populate_live_speaker_menu(self) -> None:
        h = self._host
        meeting_id = h._ctrl.current_id
        h._live_speaker_menu.clear()
        if not meeting_id or h._ctrl.state is MeetingState.DRAINING:
            return
        names = h._ctrl.speaker_names(meeting_id)
        speaker_ids_fn = getattr(h._store, "speaker_ids_in_segments", None)
        raw_ids = (
            speaker_ids_fn(meeting_id)
            if callable(speaker_ids_fn)
            else {s.speaker_id for s in h._store.get_segments(meeting_id)}
        )
        for sid in sorted({int(sid) for sid in raw_ids if sid and int(sid) > 0}):
            action = h._live_speaker_menu.addAction(names.get(sid) or f"说话人{sid}")
            action.triggered.connect(lambda _=False, sid=sid, mid=meeting_id:
                                     h._prompt_rename_speaker(sid, meeting_id=mid))

    def toggle_live_speaker_correction(self, enabled: bool) -> None:
        h = self._host
        h._live_correcting_speakers = enabled
        h._render_live()

    def on_live_transcript_link(self, url) -> None:
        h = self._host
        meeting_id = h._ctrl.current_id
        if not meeting_id or h._ctrl.state is MeetingState.DRAINING or not url.path().isdigit():
            return
        if url.scheme() == "live-speaker":
            h._prompt_rename_speaker(int(url.path()), meeting_id=meeting_id)
        elif url.scheme() == "live-review" or (url.scheme() == "live-segment" and h._live_correcting_speakers):
            h._prompt_segment_speaker(int(url.path()), meeting_id=meeting_id)
        elif url.scheme() == "live-edit":
            h._prompt_segment_text(int(url.path()), meeting_id=meeting_id)
        elif url.scheme() == "live-details":
            h._prompt_segment_text(int(url.path()), details=True, meeting_id=meeting_id)
