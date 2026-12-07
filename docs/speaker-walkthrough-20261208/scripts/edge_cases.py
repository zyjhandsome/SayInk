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
audio=(Path(__file__).resolve().parent.parent/"media")/"two-speakers.wav"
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
model.configure(mid, num_threads=3)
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
from PyQt6.QtCore import QPoint,QPointF,QMimeData
from PyQt6.QtGui import QDragEnterEvent,QDropEvent
import numpy as np
def make_wav(filename, pcm):
    p=out/filename
    with wave.open(str(p),"wb") as f:
        f.setparams((1,2,16000,0,"NONE","not compressed"))
        f.writeframes((np.clip(pcm,-32768,32767)).astype("<i2").tobytes())
    return p
def turn(i):
    with wave.open(str(audio.parent/f"turn{i}.wav"),"rb") as f:
        assert f.getframerate()==16000 and f.getnchannels()==1
        return np.frombuffer(f.readframes(f.getnframes()),dtype="<i2").astype(float)
clips=[turn(i) for i in range(4)]
sil=np.zeros(16000)
over=clips[2].copy()*.6
n=min(len(over),len(clips[3])); over[:n]+=.6*clips[3][:n]
mixed=make_wav("overlap.wav",np.concatenate([clips[0],sil,clips[1],sil,over,sil,clips[3],sil]))
quiet=make_wav("silence.wav",sil.repeat(3))
print("OVERLAP_REGION_MS",round(1000*(len(clips[0])+len(clips[1])+32000)/16000),round(1000*n/16000),flush=True)
def drop(path,title):
    finished.clear(); fails.clear(); phases.clear(); previews.clear(); progress.clear()
    def confirm():
        dlg=app.activeModalWidget()
        if not isinstance(dlg,MediaImportDialog):
            QTimer.singleShot(60,confirm); return
        log("CONFIRM_DROP",dlg._ok_btn.text(),dlg._time_combo.currentText(),dlg._lang_combo.currentText())
        dlg._title_edit.setText(title); dlg._ok_btn.click()
    QTimer.singleShot(60,confirm)
    mime=QMimeData(); mime.setUrls([QUrl.fromLocalFile(str(path))])
    target=page._list.viewport()
    flags=(Qt.DropAction.CopyAction,mime,Qt.MouseButton.LeftButton,Qt.KeyboardModifier.NoModifier)
    app.sendEvent(target,QDragEnterEvent(QPoint(2,2),*flags))
    app.sendEvent(target,QDropEvent(QPointF(2,2),*flags))
    assert wait(lambda:finished or fails,300)
    log("RESULT",title,"finished",finished,"failed",fails,"message",page._status_label.text(),"previews",len(previews))
drop(mixed,"重叠发言走查")
mid_saved=finished[0]; page._tab_transcript.click();log("OVERLAP_SEGMENTS",ctrl.transcript_text(mid_saved))
shot("overlap")
drop(quiet,"全静音走查")
log("MEETINGS_AFTER_SILENCE",page.meeting_count(),"NOTICE",ctrl.media_import_notice)
page.hide(); ctrl.shutdown(); history.close(timeout=3)
