import os,sys,time,json,wave,logging
from pathlib import Path
from unittest.mock import patch
from contextlib import ExitStack
os.environ["QT_QPA_PLATFORM"]="offscreen"
sys.path.insert(0,str(Path.cwd()))
import numpy as np
from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import QTimer
from sayink.config import Config
from sayink.history_store import HistoryStore
from sayink.meeting_session import MeetingOptions
from sayink.audio_devices import StreamEndpoint,RecordingPlan,AudioDeviceInfo
from sayink import audio_recorder as ar
from sayink import speech_recognizer as sr
from sayink.app import App
from sayink.recognition_settings import aux_model_path
from sayink.ui.meeting_page import MeetingPage
root=Path(__file__).parent
logging.basicConfig(level=logging.INFO,filename=root/"engine.log",encoding="utf-8")
q=QApplication([]); q.setQuitOnLastWindowClosed(False)
def emit(*x): print(*x,flush=True)
def read(path):
    with wave.open(str(path),"rb") as w:
        assert w.getframerate()==16000 and w.getnchannels()==1 and w.getsampwidth()==2,w.getparams()
        return np.frombuffer(w.readframes(w.getnframes()),dtype="<i2").astype("float32")/32768
def wait(pred,timeout):
    end=time.monotonic()+timeout
    while not pred() and time.monotonic()<end:
        q.processEvents(); time.sleep(.012)
    q.processEvents()
    return bool(pred())
def plan(source, *_):
    roles=["system"] if source=="system" else ["microphone","system"]
    return RecordingPlan(source,tuple(StreamEndpoint(role,AudioDeviceInfo(i,"fixture-"+role,"test",16000,1,role=="system",False),False) for i,role in enumerate(roles)))
video=read((Path(__file__).resolve().parent.parent/"media")/"two-speakers.wav")
local=read((Path(__file__).resolve().parent.parent/"media")/"injected-local-mic.wav")
cfg=Config(config_dir=root/"profile",sync_auto_start=False,cleanup_retired_models=False)
cfg.set("stt.models_dir",str(Path.cwd()/"models"))
cfg.set("stt.num_threads",3)
cfg.set("meeting.save_audio",False)
cfg.set("audio.recovery_enabled",False)
cfg.set("llm.enabled",False)
cfg.set("meeting.auto_generate",False)
sr.set_models_dir(Path.cwd()/"models")
rec=ar.AudioRecorder(); asr=sr.SpeechRecognizer(); history=HistoryStore(db_path=root/"history.db")
with ExitStack() as stack:
    stack.enter_context(patch.object(ar,"build_recording_plan",side_effect=plan))
    stack.enter_context(patch.object(rec,"_open_lane_stream",side_effect=lambda lane:None))
    stack.enter_context(patch.object(rec,"_system_device_candidates",side_effect=lambda primary:[primary]))
    stack.enter_context(patch.object(ar,"preferred_windows_loopback_names",return_value=[]))
    stack.enter_context(patch.object(rec,"_remember_open_target",return_value=None))
    app=App.create_headless(cfg,recorder=rec,recognizer=asr,history=history,aux_model_path_fn=aux_model_path,is_model_downloaded_fn=sr.is_asr_model_downloaded,set_models_dir_fn=sr.set_models_dir)
    page=MeetingPage(cfg,app.meeting); page.show()
    asr.configure(sr.DEFAULT_MODEL_ID,3)
    assert wait(lambda:asr.is_ready,240), "waiting on ASR"
    results={}
    for source in ("system","mixed"):
        opts=MeetingOptions.from_config(cfg)
        opts.input_source=source; opts.title=source+" live injection"; opts.save_audio=False
        assert app.start_meeting(opts),app._last_meeting_refusal
        assert wait(lambda:rec.is_continuous and asr.is_ready,90)
        meeting=app.meeting.current_id
        callbacks={lane.endpoint.role:rec._make_callback(lane) for lane in rec._lanes}
        emit("STARTED",source,list(callbacks),type(app.meeting.embedder).__name__,len(video))
        sys_pcm=np.concatenate([video,np.zeros(48000 if source=="system" else len(local)+80000,dtype="float32")])
        mic_pcm=np.zeros_like(sys_pcm)
        if source=="mixed": mic_pcm[len(video)+32000:len(video)+32000+len(local)]=local
        snapshots=[]
        def levels(m,s):
            snapshots.append((m,s))
        rec.lane_levels_changed.connect(levels)
        # Drive the same capture timer callback as in production, after each pair of hardware blocks.
        rec._continuous_timer.stop()
        for pos in range(0,len(sys_pcm),1600):
            for role,cb in callbacks.items():
                buf=sys_pcm if role=="system" else mic_pcm
                frame=buf[pos:pos+1600]
                cb(frame[:,None],len(frame),None,None)
            rec._on_continuous_tick()
            q.processEvents()
            time.sleep(.012)
        rec.lane_levels_changed.disconnect(levels)
        app._end_meeting()
        assert wait(lambda:not app.meeting.is_active,240), ("drain",app.meeting.state,app._pending_segment_count())
        history.flush(); page.show_meeting(meeting)
        page._tab_transcript.click(); q.processEvents()
        rows=app.meeting.store.get_segments(meeting)
        data={"capture_roles":list(callbacks),"max_meter":[round(max(x[i] for x in snapshots),3) for i in (0,1)],"names":app.meeting.speaker_names(meeting),"rows":[{"id":r.speaker_id,"route":r.speaker_route,"source":r.source,"text":r.raw_text} for r in rows],"screen_text":page._transcript_view.toPlainText()}
        results[source]=data; (root/"results.json").write_text(json.dumps(results,indent=2,ensure_ascii=False),encoding="utf-8")
        emit("RESULT",source,json.dumps(data,ensure_ascii=False))
    page.hide();app.meeting.shutdown(); history.close(timeout=4)
    for t in app.findChildren(QTimer):t.stop()
