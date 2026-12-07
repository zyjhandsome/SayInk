import sys,os,time,json,traceback
from pathlib import Path
from unittest.mock import MagicMock
os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
sys.path.insert(0,str(Path.cwd()))
from PyQt6.QtCore import QUrl,QTimer
from PyQt6.QtWidgets import QApplication,QMessageBox
from PyQt6.QtGui import QFontDatabase,QFont
from PyQt6.QtMultimedia import QAudioOutput,QMediaDevices,QMediaPlayer,QVideoSink
from sayink.config import Config
from sayink.history_store import HistoryStore
from sayink.app import App
from sayink.audio_recorder import AudioRecorder
from sayink import speech_recognizer as sr
from sayink.recognition_settings import aux_model_path
from sayink.ui.meeting_page import MeetingPage
from sayink.ui.theme import apply_theme
def log(*v):print(*v,flush=True)
def hook(t,e,tb):log("FAIL",''.join(traceback.format_exception(t,e,tb)));os._exit(6)
sys.excepthook=hook
root=Path(__file__).parent
run_dir=root/("run-"+str(time.time_ns()));run_dir.mkdir()
log("Evidence",run_dir)
q=QApplication([]);q.setQuitOnLastWindowClosed(False)
for font in ("msyh.ttc","msyhbd.ttc","segoeui.ttf","consola.ttf"):
    QFontDatabase.addApplicationFont(str(Path(os.environ['WINDIR'])/'Fonts'/font))
q.setFont(QFont("Microsoft YaHei UI",10))
def wait(pred,limit):
    finish=time.monotonic()+limit
    while not pred() and time.monotonic()<finish:
        q.processEvents(); time.sleep(.012)
    q.processEvents()
    return bool(pred())
def delay(t): wait(lambda:False,t)
cfg=Config(config_dir=run_dir/"profile",sync_auto_start=False,cleanup_retired_models=False)
for k,v in {"stt.model_id":sr.DEFAULT_MODEL_ID,"stt.models_dir":str(Path.cwd()/"models"),"stt.num_threads":4,"meeting.model_id":sr.DEFAULT_MODEL_ID,"meeting.language":"auto","stt.language":"auto","meeting.save_audio":False,"meeting.show_start_card":True,"sound_enabled":False,"meeting.auto_generate":False}.items():cfg.set(k,v)
sr.set_models_dir(Path.cwd()/"models")
history=HistoryStore(db_path=run_dir/"meetings.db")
rec=AudioRecorder(); stt=sr.SpeechRecognizer()
app=App.create_headless(cfg,recorder=rec,recognizer=stt,history=history,aux_model_path_fn=aux_model_path,is_model_downloaded_fn=sr.is_model_downloaded,set_models_dir_fn=sr.set_models_dir)
page=MeetingPage(cfg,app.meeting)
page.start_requested.connect(app.start_meeting);page.end_requested.connect(app._end_meeting)
page.resize(1050,720);page.show();apply_theme(q,mode="light",surfaces=[page]);q.processEvents()
log("Initial model",sr.DEFAULT_MODEL_ID,"playback endpoint",QMediaDevices.defaultAudioOutput().description(), "other",[(o.description(),o.isDefault()) for o in QMediaDevices.audioOutputs()])
assert wait(lambda:stt.is_ready,120),"ASR startup"
video=Path(sys.argv[1]) if len(sys.argv)>1 else None
if not video:
    log("Waiting for video location")
    assert wait(lambda:(root/'video.txt').is_file(),240)
    video=Path((root/'video.txt').read_text(encoding="utf-8-sig").strip())
assert video.is_file(),video
played=[]
def run(source):
    warnings=[];levels=[];frames=[0];modal=[];errors=[]
    rec.lane_levels_changed.connect(lambda m,s:levels.append((m,s)))
    rec.warning.connect(warnings.append);rec.error.connect(warnings.append);rec.system_silent_warning.connect(warnings.append)
    player=QMediaPlayer();output=QAudioOutput(QMediaDevices.defaultAudioOutput());output.setVolume(.48)
    player.setAudioOutput(output); sink=QVideoSink();player.setVideoSink(sink)
    sink.videoFrameChanged.connect(lambda f:frames.__setitem__(0,frames[0]+int(f.isValid())))
    player.errorOccurred.connect(lambda e,m:errors.append(str(m)))
    player.setSource(QUrl.fromLocalFile(str(video))); assert wait(lambda:player.duration()>0 or errors,18),(errors,player.mediaStatus())
    page._start_btn.click();q.processEvents()
    page._opt_source.setCurrentIndex(page._opt_source.findData(source))
    page._opt_title.setText('视频播放 · '+page._opt_source.currentText())
    log("Starting",source, page._opt_source.currentText(),page._opt_loopback_hint.text(), "video duration",player.duration())
    page._card_start.click();q.processEvents()
    assert wait(lambda:rec.is_continuous,10),(app._last_meeting_refusal, warnings, app.meeting.state)
    mid=app.meeting.current_id
    endpoints=tuple(rec.capture_device_labels)
    routes=[x.endpoint.role for x in rec._lanes]
    log("Opened",source,endpoints,routes,"enhanced",app.meeting.capabilities.speaker_model_available)
    timeline=[]
    def inspect_rows():
        snap=[(r.seq,r.speaker_id,r.speaker_route) for r in app.meeting.store.get_segments(mid)]
        if snap and (not timeline or snap!=timeline[-1][1]):
            timeline.append((app.meeting.state.name,snap))
    sample_timer=QTimer();sample_timer.timeout.connect(inspect_rows);sample_timer.start(750)
    log("Embedder",source,type(app.meeting.embedder).__name__)
    delay(.4); player.play()
    ok=wait(lambda:player.mediaStatus()==QMediaPlayer.MediaStatus.EndOfMedia or errors,player.duration()/1000+24)
    log("Played",source,ok,frames[0],player.position(),player.mediaStatus().name,errors)
    delay(2.0); player.stop()
    if not ok or errors:log("Playback failure",errors)
    if page._end_btn.isVisible():
        def endit():
            b=q.activeModalWidget()
            if isinstance(b,QMessageBox):
                for button in b.buttons():
                    if button.text()=="结束会议": button.click();return
            QTimer.singleShot(80,endit)
        QTimer.singleShot(80,endit);page._end_btn.click()
    else:app._end_meeting()
    assert wait(lambda:not app.meeting.is_active,160),(app.meeting.state,app._pending_segment_count())
    app.meeting.store.flush()
    page.show_meeting(mid);page._tab_transcript.click();q.processEvents()
    result=app.meeting.store.get_meeting(mid)
    rows=app.meeting.store.get_segments(mid)
    names=app.meeting.speaker_names(mid)
    import numpy as np
    peaks=[round(float(n),4) for n in np.max(levels,axis=0)] if levels else None
    result_info=dict(source=source,endpoints=endpoints,routes=routes,frames=frames[0],status=result.status, names=names, levels=peaks, warnings=warnings,player_errors=errors,segments=[dict(seq=r.seq,speaker=r.speaker_id, route=r.speaker_route,source=r.source,text=r.raw_text) for r in rows])
    sample_timer.stop();inspect_rows()
    log("Timeline",source,timeline)
    result_info["assignment_timeline"]=timeline
    log("Result",source,json.dumps(result_info,ensure_ascii=False))
    (run_dir/(source+".json")).write_text(json.dumps(result_info,ensure_ascii=False,indent=2),encoding="utf-8")
    page.grab().save(str(run_dir/(source+".png")))
    assert page.export_meeting_to_path(mid,run_dir/(source+".md"),scope="transcript")
    played.append(result_info)
for source in sys.argv[2:] or ("system","mixed"):
    run(source);delay(.6)
page.hide(); app.meeting.shutdown(); history.close(timeout=2);log("FINISHED")


