import os, sys, time, sqlite3, wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
os.environ["QT_QPA_PLATFORM"]="offscreen"
os.environ["QT_MEDIA_BACKEND"]="ffmpeg"
sys.path.insert(0, str(Path.cwd()))
from PyQt6.QtCore import QTimer, QUrl, Qt
from PyQt6.QtWidgets import QApplication, QPushButton, QDialog, QLineEdit, QFileDialog, QLabel
from sayink.config import Config
from sayink.history_store import HistoryStore
from sayink.meeting_session import MeetingController
from sayink.recognition_settings import RecognitionSettings, aux_model_path
from sayink import speech_recognizer as sr
from sayink.app import App
from sayink.ui.meeting_page import MeetingPage
from sayink.ui.media_import_dialog import MediaImportDialog
from sayink.ui.theme import apply_theme

out=Path(__file__).parent
audio=(Path(__file__).resolve().parent.parent/"media")/"two-speaker-interview.mp4"
import traceback
def hook(t,e,tb):
    print("ERROR", "".join(traceback.format_exception(t,e,tb)), file=sys.stdout, flush=True)
    sys.stdout.flush()
    os._exit(42)
sys.excepthook=hook
app=QApplication([])
from PyQt6.QtGui import QFontDatabase, QFont
for font in ("msyh.ttc","msyhbd.ttc","segoeui.ttf","consola.ttf"):
    QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"])/"Fonts"/font))
app.setFont(QFont("Microsoft YaHei UI",10))
def log(*v): print(*v,flush=True)
def wait(pred, secs=240):
    end=time.monotonic()+secs
    while not pred() and time.monotonic()<end:
        app.processEvents()
        time.sleep(.02)
    app.processEvents()
    return pred()
config=Config(config_dir=out/"profile",sync_auto_start=False,cleanup_retired_models=False)
mid=sr.DEFAULT_MODEL_ID
config.set("stt.model_id", mid)
config.set("stt.models_dir",str(Path.cwd()/"models"))
sr.set_models_dir(Path.cwd()/"models")
model=sr.SpeechRecognizer(); errors=[]
model.error.connect(lambda *v: (errors.append(str(v)), log("MODEL_ERR",v)))
model.configure(mid, num_threads=2)
history=HistoryStore(db_path=out/"meeting.db")
ctrl=MeetingController(config,history,pending_segments=lambda:0)
bridge=SimpleNamespace(_recognizer=model,_config=config,_resolve_media_import_model_id=lambda:mid,_aux_model_path=aux_model_path,_is_asr_model_downloaded=sr.is_asr_model_downloaded,applied_recognition_settings=RecognitionSettings.from_config(config,meeting=True))
def run(path,cancel,progress,preview=None,options=None,timeline=None):
    return App._run_media_import(bridge,path,cancel,progress,preview,options,timeline)
ctrl.set_media_runner(run)
page=MeetingPage(config,ctrl); page.resize(1020,730); page.show()
apply_theme(app,mode="light",surfaces=[page]); app.processEvents()
log("PATH",out,"MODEL",mid,"files",sr.is_asr_model_downloaded(mid),"INPUT",audio.stat().st_size)
def shot(name): app.processEvents(); page.grab().save(str(out/(name+".png")))
def visible(): return [(b.text(),b.isEnabled()) for b in page.findChildren(QPushButton) if b.isVisible() and b.text()]
log("ENTRY",visible());shot("entry")
ready=wait(lambda:model.is_ready or errors)
log("READY",model.is_ready,errors)
assert model.is_ready
finished=[]; fails=[]; progress=[]; previews=[]; phases=[]
ctrl.media_import_finished.connect(lambda x:(finished.append(x),log("FINISH",x)))
ctrl.media_import_failed.connect(lambda x:(fails.append(x),log("FAIL",x)))
ctrl.media_import_progress.connect(lambda m:progress.append(m))
ctrl.media_import_preview.connect(lambda m:previews.append(m))
ctrl.media_import_timeline.connect(lambda t:phases.append(t.phase))
def choose(ok):
    def actuate():
        dlg=app.activeModalWidget()
        if not isinstance(dlg,QFileDialog):
            QTimer.singleShot(80,actuate)
            return
        log("PICKER",dlg.fileMode().name)
        if ok:
            dlg.setDirectory(str(audio.parent))
            edit=dlg.findChild(QLineEdit,"fileNameEdit")
            edit.setText(str(audio).replace(chr(92),"/"))
            log("PICKED",dlg.selectedFiles())
            QTimer.singleShot(200, dlg.accept)
        else: dlg.reject()
    QTimer.singleShot(90,actuate)
    page._media_btn.click()
def confirm_drop_cancel():
    dlg=app.activeModalWidget()
    if not isinstance(dlg,MediaImportDialog):
        QTimer.singleShot(75,confirm_drop_cancel); return
    log("DROP_CONFIRM_CANCEL",dlg._ok_btn.text())
    dlg._cancel_btn.click()
QTimer.singleShot(90,confirm_drop_cancel)
page._confirm_and_begin_media_paths([audio])
log("DROP_CANCEL",ctrl.importing_media,page.meeting_count())
choose(False); log("PICKER_CANCEL",ctrl.importing_media,page.meeting_count())
choose(True); log("AFTER_CHOOSE",ctrl.importing_media,"modal",app.activeModalWidget())
assert wait(lambda:finished or fails,420)
log("PROGRESS",progress[0:2],progress[-2:],"PHASES",list(dict.fromkeys(phases)),"PREVIEW",len(previews))
assert finished and finished[0]
meeting_id=finished[0]; app.processEvents()
log("AFTER FINISH", page._content_stack.currentIndex(), page._status_label.text(), visible())
page._tab_transcript.click(); app.processEvents()
lines=ctrl.store.get_segments(meeting_id)
log("ROWS",[(s.speaker_id,s.seq,s.raw_text) for s in lines]); log("NAMES",ctrl.speaker_names(meeting_id)); log("TRANSCRIPT",page._transcript_view.toPlainText());shot("transcript")
if lines:
    sid=next((s.speaker_id for s in lines if s.speaker_id>0),None)
    if sid is not None:
        def rename():
            dlg=next((w for w in app.topLevelWidgets() if w.isVisible() and isinstance(w,QDialog)), app.activeModalWidget())
            dlg.findChild(QLineEdit).setText("主持人")
            dlg.accept()
        QTimer.singleShot(50,rename)
        page._on_transcript_link(QUrl(f"speaker:{sid}"))
    with patch("sayink.ui.meeting_page.copy_text",side_effect=lambda txt:(out.joinpath("copied.txt").write_text(txt,encoding="utf-8"),True)[1]):
        page._transcript_copy_btn.click()
    log("COPIED",(out/"copied.txt").read_text(encoding="utf-8"))
    target=out/"transcript.md"
    ok=page.export_meeting_to_path(meeting_id,target,scope="transcript")
    log("EXPORT",ok,target.read_text(encoding="utf-8"))
    log("PLAYER",page._audio_player.audio_path)
    shot("named")
page.hide();ctrl.shutdown();history.close(timeout=3)
history=HistoryStore(db_path=out/"meeting.db"); ctrl=MeetingController(config,history,pending_segments=lambda:0)
log("REOPEN",ctrl.store.get_meeting(meeting_id).title,ctrl.speaker_names(meeting_id),len(ctrl.store.get_segments(meeting_id)))
ctrl.shutdown(); history.close(timeout=3)




