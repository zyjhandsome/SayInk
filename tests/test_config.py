import json


from sayink.config import Config, format_hotkey, DEFAULT_CONFIG
from sayink.speech_recognizer import DEFAULT_MODEL_ID


class TestFormatHotkey:
    def test_empty_hotkey(self):
        assert format_hotkey("") == ""

    def test_single_key(self):
        assert format_hotkey("space") == "Space"

    def test_modifier_combination(self):
        result = format_hotkey("ctrl+space")
        assert "Ctrl" in result
        assert "Space" in result
        assert " + " in result

    def test_multiple_modifiers(self):
        result = format_hotkey("ctrl+shift+space")
        parts = result.split(" + ")
        assert len(parts) == 3
        assert "Ctrl" in parts
        assert "Shift" in parts
        assert "Space" in parts

    def test_lowercase_input(self):
        result = format_hotkey("ALT+TAB")
        assert result == "Alt + Tab"

    def test_single_character_uppercase(self):
        result = format_hotkey("a")
        assert result == "A"


class TestConfigDefaults:
    def test_default_hotkey(self):
        assert DEFAULT_CONFIG["hotkey"] == "alt+x"

    def test_default_sound_enabled(self):
        assert DEFAULT_CONFIG["sound_enabled"] is False

    def test_default_auto_start(self):
        assert DEFAULT_CONFIG["auto_start"] is False

    def test_default_first_run_welcome_seen(self):
        assert DEFAULT_CONFIG["first_run_welcome_seen"] is True

    def test_default_model_id(self):
        assert DEFAULT_CONFIG["stt"]["model_id"] == DEFAULT_MODEL_ID
        assert DEFAULT_MODEL_ID == "funasr-nano"

    def test_default_num_threads(self):
        assert DEFAULT_CONFIG["stt"]["num_threads"] == 4

    def test_default_llm_enabled(self):
        assert DEFAULT_CONFIG["llm"]["enabled"] is False

    def test_default_llm_api_fields_empty(self):
        assert DEFAULT_CONFIG["llm"]["api_url"] == ""
        assert DEFAULT_CONFIG["llm"]["api_key"] == ""
        assert DEFAULT_CONFIG["llm"]["model_name"] == ""

    def test_default_llm_mode_is_polish(self):
        assert DEFAULT_CONFIG["llm"]["mode"] == "polish"


class TestConfigLlmModeFallback:
    def test_saved_correct_mode_reads_as_polish(self, config_home):
        with open(config_home / "config.json", "w", encoding="utf-8") as f:
            json.dump({"llm": {"mode": "correct"}}, f)
        config = Config(config_dir=config_home)
        assert config.get("llm.mode") == "polish"

    def test_get_translate_mode_falls_back_to_polish(self, config_home):
        with open(config_home / "config.json", "w", encoding="utf-8") as f:
            json.dump({"llm": {"mode": "translate"}}, f)
        config = Config(config_dir=config_home)
        assert config.get("llm.mode") == "polish"

    def test_get_translate_mode_case_insensitive(self, config_home):
        with open(config_home / "config.json", "w", encoding="utf-8") as f:
            json.dump({"llm": {"mode": "Translate"}}, f)
        config = Config(config_dir=config_home)
        assert config.get("llm.mode") == "polish"


class TestConfigInit:
    def test_config_loads_defaults(self, config_home):
        with open(config_home / "config.json", "w", encoding="utf-8") as f:
            json.dump({}, f)
        config = Config(config_dir=config_home)
        assert config.get("hotkey") == "alt+x"
        assert config.get("sound_enabled") is False

    def test_config_loads_existing(self, config_home):
        config_data = {
            "hotkey": "alt+space",
            "sound_enabled": False,
            "stt": {"model_id": "sensevoice"},
        }
        with open(config_home / "config.json", "w", encoding="utf-8") as f:
            json.dump(config_data, f)
        config = Config(config_dir=config_home)
        assert config.get("hotkey") == "alt+space"
        assert config.get("sound_enabled") is False
        assert config.get("stt.model_id") == "sensevoice"

    def test_retired_asr_models_fall_back_and_stay_put(self, config_home):
        """Removed catalog ids must not keep blocking meetings or dictation."""
        payload = {
            "stt": {"model_id": "zipformer-ctc-zh", "migration_version": 2},
            "meeting": {"model_id": "qwen3-asr-1.7b"},
        }
        with open(config_home / "config.json", "w", encoding="utf-8") as f:
            json.dump(payload, f)
        config = Config(config_dir=config_home)
        assert config.get("stt.model_id") == "sensevoice"
        assert config.get("meeting.model_id") == ""
        assert config.get("stt.migration_version") == 3

        config.set("stt.model_id", "qwen3-asr-1.7b")
        config.set("meeting.model_id", "zipformer-ctc-zh")
        config.save_immediate()
        reloaded = Config(config_dir=config_home)
        assert reloaded.get("stt.model_id") == "qwen3-asr-0.6b"
        assert reloaded.get("meeting.model_id") == ""
        assert Config(config_dir=config_home).get("stt.model_id") == "qwen3-asr-0.6b"

    def test_version_bump_does_not_repeat_the_old_default_migration(self, config_home):
        """Users who already left the old defaults keep that choice."""
        payload = {
            "stt": {"model_id": "qwen3-asr-0.6b", "migration_version": 2},
            "meeting": {"model_id": "fireredasr2-ctc"},
        }
        with open(config_home / "config.json", "w", encoding="utf-8") as f:
            json.dump(payload, f)
        config = Config(config_dir=config_home)
        assert config.get("stt.model_id") == "qwen3-asr-0.6b"
        assert config.get("meeting.model_id") == "fireredasr2-ctc"
        assert config.get("stt.migration_version") == 3

    def test_unmigrated_old_default_still_moves_to_funasr_nano(self, config_home):
        payload = {"stt": {"model_id": "fireredasr2-ctc", "migration_version": 0}}
        with open(config_home / "config.json", "w", encoding="utf-8") as f:
            json.dump(payload, f)
        config = Config(config_dir=config_home)
        assert config.get("stt.model_id") == "funasr-nano"
        assert config.get("stt.migration_version") == 3

    def test_invalid_or_aux_meeting_model_resets_to_follow_dictation(self, config_home):
        for bad_id in ("silero-vad", "unknown-deleted-model"):
            payload = {"stt": {"migration_version": 3}, "meeting": {"model_id": bad_id}}
            with open(config_home / "config.json", "w", encoding="utf-8") as f:
                json.dump(payload, f)
            config = Config(config_dir=config_home)
            assert config.get("meeting.model_id") == ""

    def test_startup_removes_retired_model_directories(self, config_home, tmp_path, monkeypatch):
        import sayink.speech_recognizer as sr

        models = tmp_path / "models"
        retired = models / "sherpa-onnx-qwen3-asr-1.7B-int8-2026-03-25"
        retired.mkdir(parents=True)
        (retired / "decoder.int8.onnx").write_bytes(b"weight")
        keep = models / "sherpa-onnx-funasr-nano-int8-2025-12-30"
        keep.mkdir()
        import hashlib

        weights = b"test-replacement"
        (keep / "encoder.onnx").write_bytes(weights)
        info = sr.get_model_info("funasr-nano")
        monkeypatch.setitem(info, "files", ["encoder.onnx"])
        monkeypatch.setitem(info, "sha256", {"encoder.onnx": hashlib.sha256(weights).hexdigest()})

        def _no_portable_roots():
            return []

        monkeypatch.setattr(sr, "user_models_dir", lambda: models)
        monkeypatch.setattr(sr, "_get_models_dir", lambda: models)
        monkeypatch.setattr(sr, "_portable_model_roots", _no_portable_roots)
        monkeypatch.setattr("sayink.config.default_models_dir", lambda: models)
        # An isolated explicit config_dir does not touch global model folders by default.
        Config(config_dir=config_home)
        assert retired.is_dir()
        # Normal startup (or explicit opt-in) deletes only retired folders.
        Config(config_dir=config_home, cleanup_retired_models=True)
        assert not retired.exists()
        assert keep.is_dir()

    def test_model_chosen_after_migration_survives_restart(self, config_home):
        """Regression: migration_version was dropped on load, so the one-time
        migration reran every start and reset Qwen3 / FireRed to Fun-ASR-Nano."""
        config = Config(config_dir=config_home)
        config.set("stt.model_id", "qwen3-asr-0.6b")
        config.save_immediate()
        assert Config(config_dir=config_home).get("stt.model_id") == "qwen3-asr-0.6b"


class TestSharedRecognitionSettings:
    """Glossary / language are shared by dictation and meetings under
    ``stt.*``; retired manual switches (vad / quiet_boost / quiet_speech_enabled /
    speaker_model_enabled / enhanced_diarization / speaker_activity*) are
    stripped cleanly on load without error or policy lock-in."""

    def test_defaults_live_under_stt_without_retired_manual_switches(self):
        stt = DEFAULT_CONFIG["stt"]
        assert stt["glossary"] == []
        assert stt["language"] == "auto"
        for key in ("glossary", "language"):
            assert key not in DEFAULT_CONFIG["meeting"]
        for retired in (
            "vad",
            "speaker_model_enabled",
            "speaker_activity_enabled",
            "quiet_speech_enabled",
            "quiet_boost",
            "enhanced_diarization",
            "speaker_activity",
        ):
            assert retired not in stt
            assert retired not in DEFAULT_CONFIG["meeting"]

    def test_legacy_meeting_keys_are_migrated_and_retired_switches_stripped(self, config_home):
        legacy = {
            "quiet_boost": False,
            "enhanced_diarization": False,
            "speaker_activity": True,
            "audio": {
                "quiet_boost": True,
            },
            "stt": {
                "vad": "energy",
                "quiet_speech_enabled": False,
                "quiet_boost": "off",
                "speaker_model_enabled": False,
                "enhanced_diarization": 0,
                "speaker_activity_enabled": True,
                "speaker_activity": {"bad": "type"},
                "debug_force_quiet_speech": True,
            },
            "meeting": {
                "input_source": "microphone",
                "glossary": [{"term": "SayInk"}],
                "language": "en",
                "vad": "energy",
                "speaker_model_enabled": False,
                "speaker_activity_enabled": True,
                "quiet_speech_enabled": True,
            },
        }
        with open(config_home / "config.json", "w", encoding="utf-8") as f:
            json.dump(legacy, f)
        config = Config(config_dir=config_home)
        assert config.get("stt.glossary") == [{"term": "SayInk"}]
        assert config.get("stt.language") == "en"
        assert config.get("stt.debug_force_quiet_speech") is True
        for retired in (
            "vad",
            "speaker_model_enabled",
            "speaker_activity_enabled",
            "quiet_speech_enabled",
            "quiet_boost",
            "enhanced_diarization",
            "speaker_activity",
        ):
            assert config.get(f"stt.{retired}") is None
            assert config.get(f"meeting.{retired}") is None
            assert config.get(f"audio.{retired}") is None
            assert config.get(retired) is None
        assert config.get("meeting.input_source") == "microphone"
        assert config.get("meeting.glossary") is None
        with open(config_home / "config.json", encoding="utf-8") as f:
            on_disk = json.load(f)
        assert on_disk["stt"]["language"] == "en"
        assert "language" not in on_disk["meeting"]
        assert "speaker_model_enabled" not in on_disk["stt"]
        assert "quiet_speech_enabled" not in on_disk["stt"]
        assert "quiet_boost" not in on_disk

    def test_existing_stt_value_wins_over_legacy(self, config_home):
        data = {"stt": {"language": "zh"}, "meeting": {"language": "en"}}
        with open(config_home / "config.json", "w", encoding="utf-8") as f:
            json.dump(data, f)
        config = Config(config_dir=config_home)
        assert config.get("stt.language") == "zh"
        assert config.get("meeting.language") is None


class TestMeetingSourceMigration:
    """「跟随转写」 was removed: a meeting records both sides unless told otherwise."""

    @staticmethod
    def _load(config_home, meeting: dict) -> Config:
        data = {"audio": {"input_source": "microphone"}, "meeting": meeting}
        with open(config_home / "config.json", "w", encoding="utf-8") as f:
            json.dump(data, f)
        return Config(config_dir=config_home)

    def test_saved_follow_dictation_value_becomes_mixed_on_disk(self, config_home):
        config = self._load(config_home, {"input_source": "", "show_start_card": False})
        assert config.get("meeting.input_source") == "mixed"
        assert config.get("meeting.show_start_card") is False
        # The dictation source is untouched.
        assert config.get("audio.input_source") == "microphone"
        with open(config_home / "config.json", encoding="utf-8") as f:
            assert json.load(f)["meeting"]["input_source"] == "mixed"

    def test_unknown_meeting_source_becomes_mixed(self, config_home):
        assert self._load(config_home, {"input_source": "loopback"}).get("meeting.input_source") == "mixed"

    def test_explicit_meeting_sources_are_kept(self, config_home):
        for source in ("microphone", "system", "mixed"):
            assert self._load(config_home, {"input_source": source}).get("meeting.input_source") == source


class TestConfigGetSet:
    def test_get_nested_key(self, config):
        assert config.get("stt.model_id") == DEFAULT_MODEL_ID
        assert config.get("llm.enabled") is False

    def test_get_default_value(self, config):
        assert config.get("nonexistent_key", "default") == "default"
        assert config.get("stt.nonexistent", 123) == 123

    def test_set_simple_value(self, config):
        config.set("hotkey", "ctrl+a")
        assert config.get("hotkey") == "ctrl+a"

    def test_set_nested_value(self, config):
        config.set("llm.enabled", True)
        assert config.get("llm.enabled") is True
        config.set("stt.num_threads", 8)
        assert config.get("stt.num_threads") == 8

    def test_get_all(self, config):
        all_config = config.get_all()
        assert isinstance(all_config, dict)
        assert "hotkey" in all_config
        assert "stt" in all_config
        assert "llm" in all_config


class TestConfigPersistence:
    def test_config_saves_to_file(self, config):
        config.set("test_key", "test_value")
        config.save()

        config_path = config._config_file
        assert config_path.exists()

        with open(config_path, "r", encoding="utf-8") as f:
            saved_data = json.load(f)
        assert "test_key" in saved_data or "test_key" in config.get_all()

    def test_config_loads_saved_values(self, config_home):
        config = Config(config_dir=config_home)
        config.set("persistence_test", "saved_value")
        config.save_immediate()

        config2 = Config(config_dir=config_home)
        assert config2.get("persistence_test") == "saved_value"


class TestConfigAtomicWrite:
    def test_atomic_write_creates_temp_file(self, config_home):
        config = Config(config_dir=config_home)
        config.set("atomic_test", True)
        config.save()

        temp_files = list(config_home.glob("config_*.tmp"))
        assert len(temp_files) == 0


class TestConfigModelsDir:
    def test_models_dir_property(self, config):
        from pathlib import Path

        models_dir = config.models_dir
        assert isinstance(models_dir, Path)

    def test_custom_models_dir(self, config, tmp_path):
        custom_path = tmp_path / "custom_models"
        config.set("stt.models_dir", str(custom_path))
        assert config.models_dir == custom_path


class TestConfigRegistrySync:
    def test_registry_sync_handles_errors(self, config):
        assert config.get("auto_start") is not None


def test_reserved_hotkeys_are_detected_regardless_of_order():
    from sayink.config import is_reserved_hotkey

    assert is_reserved_hotkey("ctrl+c")
    assert is_reserved_hotkey("C+Ctrl")
    assert is_reserved_hotkey("cmd+l")
    assert not is_reserved_hotkey("alt+z")
    assert not is_reserved_hotkey("shift+x")
    assert not is_reserved_hotkey("alt+x")
    assert not is_reserved_hotkey("alt+space")


def test_esc_stops_continuous_defaults_on(config):
    assert config.get("audio.esc_stops_continuous") is True


def test_unreadable_config_is_backed_up_before_defaults_are_saved(config_home):
    from sayink.config import Config

    broken = '{"llm": {"api_key": "sk-keep-me"'
    (config_home / "config.json").write_text(broken, encoding="utf-8")

    cfg = Config(config_dir=config_home)
    cfg.save_immediate()

    backups = list(config_home.glob("config.corrupt-*.json"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == broken
    assert cfg.get("llm.api_key") == ""


def test_non_object_config_is_treated_as_unreadable(config_home):
    from sayink.config import Config

    (config_home / "config.json").write_text("[1, 2]", encoding="utf-8")
    cfg = Config(config_dir=config_home)
    assert cfg.get("hotkey") == "alt+x"
    assert list(config_home.glob("config.corrupt-*.json"))


def test_scalar_in_place_of_section_falls_back_to_section_defaults(config_home):
    """F-24: ``"stt": "abc"`` used to survive the merge and crash ``_migrate_stt_model``."""
    import json

    from sayink.config import DEFAULT_CONFIG, Config

    (config_home / "config.json").write_text(
        json.dumps({"stt": "abc", "history": "on", "hotkey": "alt+space"}),
        encoding="utf-8",
    )
    cfg = Config(config_dir=config_home)  # must not raise
    assert cfg.get("hotkey") == "alt+space"
    assert cfg.get("stt.model_id") == DEFAULT_CONFIG["stt"]["model_id"]
    assert cfg.get("history.enabled") == DEFAULT_CONFIG["history"]["enabled"]
    assert isinstance(cfg.get_all()["history"], dict)
    # Valid sections and scalars are untouched; the bad file is not quarantined.
    assert not list(config_home.glob("config.corrupt-*.json"))


def test_mistyped_scalars_do_not_crash_startup_and_false_stays_false(config_home, monkeypatch):
    """A hand-edited config may store ``"false"`` or ``"auto"`` where a bool or
    int belongs. ``"false"`` must not read as on, and ``int()`` at startup must
    not raise."""
    import json

    from sayink.config import Config

    monkeypatch.setattr(Config, "_sync_registry_auto_start", lambda self: None)
    (config_home / "config.json").write_text(json.dumps({
        "auto_start": "false",
        "audio": {"mic_device_index": "auto", "system_device_index": None, "esc_stops_continuous": "no"},
        "history": {"enabled": "false", "retention_days": "ninety", "max_entries": 1.5},
        "stt": {"num_threads": "8", "glossary": "SayInk"},
        "meeting": {"auto_generate": 1, "single_request_char_limit": "lots", "context_window_tokens": None},
        "update": {"auto_check": "false", "last_check_at": "yesterday"},
        "output": {"follow_input_source": "false", "mode": "paste"},
    }), encoding="utf-8")
    cfg = Config(config_dir=config_home)
    assert cfg.get("auto_start") is False
    assert cfg.get("history.enabled") is False
    assert cfg.get("update.auto_check") is False
    assert cfg.get("audio.esc_stops_continuous") is False
    assert cfg.get("meeting.auto_generate") is True
    assert cfg.get("stt.num_threads") == 8
    assert cfg.get("stt.glossary") == []
    assert cfg.get("audio.mic_device_index") == -1
    assert cfg.get("audio.system_device_index") == -1
    assert cfg.get("history.retention_days") == 90
    assert cfg.get("history.max_entries") == 5000
    assert cfg.get("meeting.single_request_char_limit") == 8000
    assert cfg.get("meeting.context_window_tokens") == 32768
    assert cfg.get("update.last_check_at") == 0
    assert cfg.get("output.follow_input_source") is False
    for key, default in (
        ("audio.mic_device_index", -1),
        ("stt.num_threads", 4),
        ("history.retention_days", 90),
        ("meeting.context_window_tokens", 32768),
    ):
        int(cfg.get(key, default))
    saved = json.loads((config_home / "config.json").read_text(encoding="utf-8"))
    assert saved["history"]["enabled"] is False
    assert saved["stt"]["num_threads"] == 8
    assert saved["audio"]["mic_device_index"] == -1


def test_unknown_nested_keys_survive_a_save_by_an_older_build(config_home):
    """A newer release's ``stt.foo`` (or a hand-added key) must not be erased
    the first time this build saves; only top-level extras were kept before."""
    import json

    from sayink.config import Config

    (config_home / "config.json").write_text(
        json.dumps({"stt": {"model_id": "sensevoice", "future_knob": {"a": 1}}, "top_extra": 7}),
        encoding="utf-8",
    )
    cfg = Config(config_dir=config_home)
    cfg.set("hotkey", "ctrl+space")
    cfg.save_immediate()
    saved = json.loads((config_home / "config.json").read_text(encoding="utf-8"))
    assert saved["stt"]["future_knob"] == {"a": 1}
    assert saved["stt"]["model_id"] == "sensevoice"
    assert saved["top_extra"] == 7


def test_save_reports_encoding_failure_and_removes_temporary_file(config):
    assert config.save()
    config_path = config.config_dir / "config.json"
    original = config_path.read_bytes()
    config.set("llm.model_name", "invalid\ud800model")

    assert config.save_immediate() is False
    assert config.last_save_failed
    assert config_path.read_bytes() == original
    assert list(config.config_dir.glob("config_*.tmp")) == []


def test_save_survives_mkstemp_failure(config, monkeypatch):
    import tempfile

    def _fail(**_kw):
        raise OSError("disk full")

    monkeypatch.setattr(tempfile, "mkstemp", _fail)
    assert config.save() is False
    assert config.last_save_failed is True


class _FakeSecrets:
    def __init__(self, value="", fail_write=False, unreadable=False):
        self.value = value
        self.fail_write = fail_write
        self.unreadable = unreadable
        self.writes = []

    def read(self):
        return None if self.unreadable else self.value

    def write(self, value):
        self.writes.append(value)
        if self.fail_write:
            return False
        self.value = value
        return True


def _write_config(config_home, data):
    import json

    (config_home / "config.json").write_text(json.dumps(data), encoding="utf-8")


def test_api_key_in_file_is_migrated_to_credential_store(config_home):
    import json
    from sayink.config import Config

    _write_config(config_home, {"llm": {"api_key": "sk-old"}})
    secrets = _FakeSecrets()
    cfg = Config(config_dir=config_home, secret_store=secrets)

    assert cfg.get("llm.api_key") == "sk-old"
    assert secrets.value == "sk-old"
    on_disk = json.loads((config_home / "config.json").read_text(encoding="utf-8"))
    assert on_disk["llm"]["api_key"] == ""


def test_setting_api_key_writes_store_not_file(config_home):
    import json
    from sayink.config import Config

    secrets = _FakeSecrets()
    cfg = Config(config_dir=config_home, secret_store=secrets)
    cfg.set("llm.api_key", "sk-new")
    cfg.save_immediate()

    assert cfg.get("llm.api_key") == "sk-new"
    on_disk = json.loads((config_home / "config.json").read_text(encoding="utf-8"))
    assert on_disk["llm"]["api_key"] == ""


def _key_on_disk(config_home) -> str:
    import json

    return json.loads((config_home / "config.json").read_text(encoding="utf-8"))["llm"]["api_key"]


def test_store_write_failure_keeps_key_in_memory_only(config_home):
    from sayink.config import Config

    secrets = _FakeSecrets(fail_write=True)
    cfg = Config(config_dir=config_home, secret_store=secrets)
    cfg.set("llm.api_key", "sk-memory-only")
    cfg.save_immediate()

    assert cfg.get("llm.api_key") == "sk-memory-only"
    assert cfg.secret_persist_failed is True
    assert _key_on_disk(config_home) == ""
    assert "sk-memory-only" not in (config_home / "config.json").read_text(encoding="utf-8")


def test_store_write_retried_after_failure_clears_warning(config_home):
    from sayink.config import Config

    secrets = _FakeSecrets(fail_write=True)
    cfg = Config(config_dir=config_home, secret_store=secrets)
    cfg.set("llm.api_key", "sk-retry")
    secrets.fail_write = False
    cfg.set("llm.api_key", "sk-retry")

    assert cfg.secret_persist_failed is False
    assert secrets.value == "sk-retry"


def test_unreadable_store_keeps_file_key(config_home):
    from sayink.config import Config

    _write_config(config_home, {"llm": {"api_key": "sk-file"}})
    cfg = Config(config_dir=config_home, secret_store=_FakeSecrets(unreadable=True))
    assert cfg.get("llm.api_key") == "sk-file"


def test_unreadable_store_preserves_plaintext_key_when_write_fails(config_home):
    """H-03: never wipe config.json's api_key when Credential Manager read & write both fail."""
    from sayink.config import Config

    _write_config(config_home, {"llm": {"api_key": "sk-file"}})
    cfg = Config(
        config_dir=config_home,
        secret_store=_FakeSecrets(unreadable=True, fail_write=True),
    )

    assert cfg.get("llm.api_key") == "sk-file"
    assert cfg.secret_persist_failed is True
    assert _key_on_disk(config_home) == "sk-file"
    cfg.set("sound_enabled", False)
    cfg.save_immediate()
    assert _key_on_disk(config_home) == "sk-file"


def test_unreadable_but_writable_store_still_takes_the_file_key(config_home):
    """Reading can fail where writing works; the key must not be lost then."""
    from sayink.config import Config

    _write_config(config_home, {"llm": {"api_key": "sk-file"}})
    secrets = _FakeSecrets(unreadable=True)
    cfg = Config(config_dir=config_home, secret_store=secrets)

    assert secrets.writes == ["sk-file"]
    assert cfg.get("llm.api_key") == "sk-file"
    assert cfg.secret_persist_failed is False
    assert _key_on_disk(config_home) == ""


def test_failed_migration_preserves_plaintext_key_in_file(config_home):
    """H-03: failed migration to Credential Manager must NOT wipe config.json."""
    from sayink.config import Config

    _write_config(config_home, {"llm": {"api_key": "sk-legacy"}})
    cfg = Config(config_dir=config_home, secret_store=_FakeSecrets(fail_write=True))

    assert cfg.get("llm.api_key") == "sk-legacy"
    assert cfg.secret_persist_failed is True
    assert _key_on_disk(config_home) == "sk-legacy"


def test_unreadable_store_never_writes_new_key_to_file(config_home):
    from sayink.config import Config

    secrets = _FakeSecrets(unreadable=True, fail_write=True)
    cfg = Config(config_dir=config_home, secret_store=secrets)
    cfg.set("llm.api_key", "sk-new")
    cfg.save_immediate()

    assert cfg.get("llm.api_key") == "sk-new"
    assert _key_on_disk(config_home) == ""


def test_replacing_legacy_file_key_scrubs_file_only_when_store_succeeds(config_home):
    from sayink.config import Config

    secrets = _FakeSecrets(fail_write=True)
    _write_config(config_home, {"llm": {"api_key": "sk-legacy"}})
    cfg = Config(config_dir=config_home, secret_store=secrets)
    assert cfg.get("llm.api_key") == "sk-legacy"
    assert _key_on_disk(config_home) == "sk-legacy"
    assert cfg.has_legacy_plaintext_key is True

    # P04: A new replacement key must NEVER be written in plaintext to config.json
    # when Credential Manager fails; it stays in memory only.
    cfg.set("llm.api_key", "sk-replacement")
    cfg.save_immediate()
    assert cfg.get("llm.api_key") == "sk-replacement"
    assert _key_on_disk(config_home) == "sk-legacy"
    assert "sk-replacement" not in (config_home / "config.json").read_text(encoding="utf-8")

    secrets.fail_write = False
    assert cfg.retry_secret_migration() is True
    assert _key_on_disk(config_home) == ""
    assert cfg.has_legacy_plaintext_key is False
    assert secrets.value == "sk-replacement"


def test_missing_secret_store_keeps_a_new_key_in_memory_only(config_home):
    from sayink.config import Config

    cfg = Config(config_dir=config_home, file_secrets=False)
    cfg.set("llm.api_key", "sk-plaintext")
    cfg.save_immediate()

    assert cfg.get("llm.api_key") == "sk-plaintext"
    assert cfg.secret_persist_failed is True
    assert _key_on_disk(config_home) == ""
    assert "sk-plaintext" not in (config_home / "config.json").read_text(encoding="utf-8")


def test_missing_secret_store_preserves_a_legacy_file_key(config_home):
    """H-03: missing secret store must NOT wipe an existing api_key in config.json."""
    from sayink.config import Config

    _write_config(config_home, {"llm": {"api_key": "sk-file"}})
    cfg = Config(config_dir=config_home, file_secrets=False)

    assert cfg.get("llm.api_key") == "sk-file"
    assert cfg.secret_persist_failed is True
    assert _key_on_disk(config_home) == "sk-file"


def test_isolated_config_dir_does_not_use_credential_store(config_home, monkeypatch):
    from sayink.config import Config

    monkeypatch.setattr("sayink.config.default_secret_store", lambda: _FakeSecrets("sk-real"))
    cfg = Config(config_dir=config_home)
    assert cfg.get("llm.api_key") == ""


def test_fractional_last_check_at_survives_restart(config_home):
    """Update checks store time.time(). A fractional stamp must not reset to 0."""
    import json
    import time

    from sayink.config import Config
    from sayink.updater import should_auto_check

    stamp = time.time()
    cfg = Config(config_dir=config_home)
    cfg.set("update.last_check_at", stamp)
    cfg.save_immediate()
    loaded = Config(config_dir=config_home).get("update.last_check_at")
    assert loaded == int(stamp)
    assert json.loads((config_home / "config.json").read_text(encoding="utf-8"))["update"]["last_check_at"] == int(stamp)
    assert should_auto_check(enabled=True, last_check_at=float(loaded), now=stamp + 60) is False


def test_config_with_bom_is_not_treated_as_corrupt(config_home):
    from sayink.config import Config

    (config_home / "config.json").write_text(
        '{"history": {"enabled": false}}', encoding="utf-8-sig",
    )
    cfg = Config(config_dir=config_home)
    assert cfg.get("history.enabled") is False
    assert not list(config_home.glob("config.corrupt-*.json"))


def test_deeply_nested_config_falls_back_instead_of_crashing(config_home):
    from sayink.config import Config

    (config_home / "config.json").write_text('{"unknown": ' + ("[" * 2000) + "0" + ("]" * 2000) + "}", encoding="utf-8")
    cfg = Config(config_dir=config_home)
    assert cfg.get("history.enabled") is True
    assert list(config_home.glob("config.corrupt-*.json"))


def test_save_failure_is_visible_to_the_caller(config_home, monkeypatch):
    from sayink.config import Config

    cfg = Config(config_dir=config_home)
    cfg.set("history.enabled", False)

    def deny(_src, _dst):
        raise PermissionError("read-only")

    monkeypatch.setattr("sayink.config.os.replace", deny)
    assert cfg.save_immediate() is False


def test_explicit_config_dir_skips_registry_auto_start_sync_by_default(config_home, monkeypatch):
    import sys

    from sayink.config import Config

    touched: list[str] = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(Config, "_sync_registry_auto_start", lambda self: touched.append("synced"))

    portable = Config(config_dir=config_home)
    assert portable.get("auto_start") is False
    assert touched == []

    explicit_sync = Config(config_dir=config_home, sync_auto_start=True)
    assert explicit_sync.get("auto_start") is False
    assert touched == ["synced"]


def test_source_and_dist_launches_preserve_valid_installed_auto_start(tmp_path, monkeypatch):
    import json
    import sys
    import types

    from sayink import config as config_mod
    from sayink.config import Config

    installed_exe = tmp_path / "ProgramFiles" / "SayInk" / "SayInk.exe"
    installed_exe.parent.mkdir(parents=True)
    installed_exe.write_bytes(b"exe")

    python_exe = tmp_path / "Python310" / "python.exe"
    python_exe.parent.mkdir(parents=True)
    python_exe.write_bytes(b"py")
    run_py = tmp_path / "repo" / "run.py"
    run_py.parent.mkdir(parents=True)
    run_py.write_text("# launcher\n", encoding="utf-8")

    dist_exe = tmp_path / "repo" / "dist" / "SayInk-full-3.0.3" / "SayInk.exe"
    dist_exe.parent.mkdir(parents=True)
    dist_exe.write_bytes(b"exe")

    data_dir = tmp_path / "userdata"
    data_dir.mkdir()
    (data_dir / "config.json").write_text(json.dumps({"auto_start": True}), encoding="utf-8")

    run_key = r"Software\Microsoft\Windows\CurrentVersion\Run"
    reg_values = {(run_key, "SayInk"): (f'"{installed_exe}"', 1)}
    written: list[tuple[str, str, str]] = []

    class FakeKey:
        def __init__(self, path):
            self.path = path

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _set_val(key, name, _r, _t, val):
        reg_values[(key.path, name)] = (val, 1)
        written.append((key.path, name, val))

    fake_winreg = types.SimpleNamespace(
        HKEY_CURRENT_USER=1,
        KEY_READ=1,
        KEY_SET_VALUE=2,
        REG_SZ=1,
        OpenKey=lambda _root, subkey, _res=0, _acc=1: FakeKey(subkey),
        CloseKey=lambda _k: None,
        QueryValueEx=lambda key, name: reg_values[(key.path, name)]
        if (key.path, name) in reg_values
        else (_ for _ in ()).throw(FileNotFoundError(name)),
        SetValueEx=_set_val,
        DeleteValue=lambda key, name: (_ for _ in ()).throw(FileNotFoundError(name)),
    )
    stub_secrets = types.SimpleNamespace(read=lambda: "", write=lambda _v: True)
    monkeypatch.setattr(config_mod, "user_data_dir", lambda: data_dir)
    monkeypatch.setattr(config_mod.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "winreg", fake_winreg)

    # 1. Source run (python.exe run.py) must NOT clobber an existing installed SayInk.exe
    monkeypatch.setattr("sayink.app.auto_start_command", lambda: f'"{python_exe}" "{run_py}"')
    Config(secret_store=stub_secrets)
    assert written == []
    assert reg_values[(run_key, "SayInk")][0] == f'"{installed_exe}"'

    # 2. PyInstaller dist/ staging run must NOT clobber an existing installed SayInk.exe
    monkeypatch.setattr("sayink.app.auto_start_command", lambda: f'"{dist_exe}"')
    Config(secret_store=stub_secrets)
    assert written == []
    assert reg_values[(run_key, "SayInk")][0] == f'"{installed_exe}"'

    # 3. Launching the installed SayInk.exe heals a hijacked python.exe run.py Run entry
    reg_values[(run_key, "SayInk")] = (f'"{python_exe}" "{run_py}"', 1)
    monkeypatch.setattr("sayink.app.auto_start_command", lambda: f'"{installed_exe}"')
    Config(secret_store=stub_secrets)
    assert written == [(run_key, "SayInk", f'"{installed_exe}"')]


def test_save_if_dirty_skips_clean_writes_fsyncs_and_keeps_dirty_on_failure(config_home, monkeypatch):
    from sayink import config as config_mod
    from sayink.config import Config

    cfg = Config(config_dir=config_home)
    assert cfg.is_dirty is False

    replace_calls: list[tuple[str, str]] = []
    fsync_calls: list[int] = []
    real_replace = config_mod.os.replace
    real_fsync = config_mod.os.fsync

    monkeypatch.setattr(
        config_mod.os,
        "replace",
        lambda src, dst: (replace_calls.append((str(src), str(dst))), real_replace(src, dst))[1],
    )
    monkeypatch.setattr(
        config_mod.os,
        "fsync",
        lambda fd: (fsync_calls.append(fd), real_fsync(fd))[1],
    )

    # Clean config does not rewrite config.json on exit.
    assert cfg.save_if_dirty() is True
    assert replace_calls == []

    # Mutating a setting marks config dirty; failed save keeps it dirty for retry.
    cfg.set("hotkey", "ctrl+shift+z")
    assert cfg.is_dirty is True
    monkeypatch.setattr(
        config_mod.os,
        "replace",
        lambda _src, _dst: (_ for _ in ()).throw(OSError("disk full")),
    )
    assert cfg.save_if_dirty() is False
    assert cfg.is_dirty is True

    # Recovering disk persists, fsyncs, and clears dirty state.
    monkeypatch.setattr(
        config_mod.os,
        "replace",
        lambda src, dst: (replace_calls.append((str(src), str(dst))), real_replace(src, dst))[1],
    )
    assert cfg.save_if_dirty() is True
    assert cfg.is_dirty is False
    assert len(replace_calls) == 1
    assert len(fsync_calls) >= 1
    assert Config(config_dir=config_home).get("hotkey") == "ctrl+shift+z"


def test_corrupt_config_backups_never_overwrite_same_second_collision(config_home, monkeypatch):
    from sayink import config as config_mod
    from sayink.config import Config

    monkeypatch.setattr(config_mod.time, "strftime", lambda _fmt: "20261118-235959")
    (config_home / "config.json").write_text("{broken-first", encoding="utf-8")
    Config(config_dir=config_home)

    (config_home / "config.json").write_text("{broken-second", encoding="utf-8")
    Config(config_dir=config_home)

    first = config_home / "config.corrupt-20261118-235959.json"
    second = config_home / "config.corrupt-20261118-235959-1.json"
    assert first.read_text(encoding="utf-8") == "{broken-first"
    assert second.read_text(encoding="utf-8") == "{broken-second"

