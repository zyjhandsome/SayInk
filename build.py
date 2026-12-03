"""
Build script for packaging SayInk as a standalone Windows application.

Output: dist/SayInk/ — SayInk.exe, _internal/, and models/.

The default **lite** package copies the meeting helpers (CAM++ speaker
embedding, Silero VAD, and the experimental speaker-activity model). Fun-ASR-Nano is not included; the app downloads it
on first start (设置 → 引擎). ``--with-model`` (or ``SAYINK_BUNDLE_MODEL=1``)
also copies Fun-ASR-Nano. Both flavors fail when a model they must ship is
missing. Fetch the files with
`python sayink_build/download_bundle_model_for_build.py` (writes to `./models/`).

Distribution:
- **Installer (recommended):** run `python build_release.py` — produces
  `dist/SayInk-Setup-<version>.exe` (lite: CAM++ + Silero + speaker-activity); add `--with-model`
  for `dist/SayInk-Setup-<version>-full.exe` (~740 MB, also Fun-ASR-Nano).
  Version from `sayink/version.py`; staging folder removed after Inno Setup.
- **Portable folder:** run this script only, then zip `dist/SayInk/` for
  users who should not run an installer.
- **Optional Authenticode signing:** set `SAYINK_SIGNTOOL_CMD` (e.g.
  `signtool sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 /a`)
  to sign `dist/SayInk/SayInk.exe` before Inno Setup bundles it.
"""

import importlib.util
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent.resolve()
BUILD_DIR = SCRIPT_DIR / "build"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

# Fun-ASR-Nano is copied only by a --with-model build. Meeting helpers
# (CAM++, Silero, speaker-activity) ship in both the lite and the full installer.
from sayink.speech_recognizer import DEFAULT_MODEL_ID

BUNDLE_REQUIRE_MODEL_ID = DEFAULT_MODEL_ID


def bundle_model_requested(argv: list[str] | None = None) -> bool:
    """``--with-model`` on the command line or SAYINK_BUNDLE_MODEL=1."""
    argv = sys.argv[1:] if argv is None else argv
    if "--with-model" in argv:
        return True
    return os.environ.get("SAYINK_BUNDLE_MODEL", "").strip().lower() in ("1", "true", "yes")


def bundle_aux_model_ids() -> list[str]:
    """Meeting helpers shipped in the lite installer as well as the full one.

    ``optional`` models are left out of the in-app required download, unless
    ``bundle`` is set. The experimental speaker-activity model is bundled that
    way: both installers carry the file so the internal on-demand overlap guard
    can use it automatically whenever CAM++ is active.
    """
    from sayink.speech_recognizer import AUX_MODEL_REGISTRY

    return [m["id"] for m in AUX_MODEL_REGISTRY if m.get("bundle") or not m.get("optional")]


def bundle_model_ids() -> list[str]:
    """Models a ``--with-model`` build must copy: ASR, then meeting helpers."""
    return [BUNDLE_REQUIRE_MODEL_ID, *bundle_aux_model_ids()]


def model_search_dirs() -> list[Path]:
    """Project tree first, then the per-user dirs the app itself downloads into."""
    return [
        SCRIPT_DIR / "models",
        Path.home() / ".sayink" / "models",
        Path.home() / ".voiceink" / "models",
    ]


def _find_model_sources(
    search_dirs: list[Path] | None = None,
    model_ids: list[str] | None = None,
) -> list[tuple[str, Path]]:
    """Return each requested bundle model found under ``search_dirs``."""
    try:
        from sayink.speech_recognizer import get_model_info
    except ImportError:
        return []

    dirs = model_search_dirs() if search_dirs is None else search_dirs
    wanted = bundle_model_ids() if model_ids is None else model_ids
    found: list[tuple[str, Path]] = []
    for model_id in wanted:
        info = get_model_info(model_id)
        if not info:
            continue
        for src_dir in dirs:
            candidate = src_dir / info["dir_name"]
            if candidate.is_dir() and all((candidate / name).is_file() for name in info["files"]):
                found.append((info["dir_name"], candidate))
                break
    return found


def _require_pinned_content(downloaded: list[tuple[str, Path]]) -> None:
    """The full installer ships exactly the model files pinned in the registry."""
    from sayink.speech_recognizer import get_model_info, mismatched_model_files

    infos = {info["dir_name"]: info for info in map(get_model_info, bundle_model_ids()) if info}
    bad = []
    for dir_name, src_path in downloaded:
        print(f"    verifying {dir_name} …")
        names = mismatched_model_files(infos[dir_name], src_path)
        if names:
            bad.append(f"{src_path}: {', '.join(names)}")
    if bad:
        print("\n[ERROR] Model files differ from the sha256 pinned in sayink/speech_recognizer.py:")
        for line in bad:
            print(f"  {line}")
        print("Delete them and run: python sayink_build/download_bundle_model_for_build.py")
        sys.exit(1)


def _require_bundle_model(
    downloaded: list[tuple[str, Path]],
    model_ids: list[str] | None = None,
) -> None:
    from sayink.speech_recognizer import get_model_info

    required = bundle_model_ids() if model_ids is None else model_ids
    present = {dirname for dirname, _ in downloaded}
    missing: list[dict] = []
    for model_id in required:
        info = get_model_info(model_id)
        if not info:
            print(f"\n[ERROR] Unknown bundle model id: {model_id!r}")
            sys.exit(1)
        if info["dir_name"] not in present:
            missing.append(info)
    if not missing:
        return
    flavor = "完整包" if BUNDLE_REQUIRE_MODEL_ID in required else "轻量包"
    print(f"\n[ERROR] {flavor}需要这些模型已在本地就绪：")
    for info in missing:
        print(f"  - {info['name']}（{info['dir_name']}）")
    print("  请在应用「设置 → 引擎」下载，或运行:")
    print("    python sayink_build/download_bundle_model_for_build.py")
    print("  目录可以是:")
    for src in model_search_dirs()[:2]:
        print(f"    {src}")
    sys.exit(1)


def _kill_running_sayink():
    if sys.platform != "win32":
        return
    subprocess.run(
        ["taskkill", "/IM", "SayInk.exe", "/F"],
        capture_output=True,
        text=True,
        check=False,
    )


def _prepare_dist_output_dir() -> tuple[Path, str]:
    """Return (dist_parent, pyinstaller --name) after trying to clear dist/SayInk."""
    dist_parent = SCRIPT_DIR / "dist"
    dist_parent.mkdir(parents=True, exist_ok=True)
    target = dist_parent / "SayInk"
    if not target.exists():
        return dist_parent, "SayInk"

    _kill_running_sayink()
    for attempt in range(4):
        try:
            shutil.rmtree(target)
            return dist_parent, "SayInk"
        except OSError as exc:
            print(f"[WARN] 无法删除 {target} (尝试 {attempt + 1}/4): {exc}")
            time.sleep(2)
            _kill_running_sayink()

    alt_name = f"SayInk_{int(time.time())}"
    print(f"[WARN] 将输出到备用目录 dist/{alt_name}/（请关闭占用 dist/SayInk 的程序后改回标准路径）")
    return dist_parent, alt_name


def _build_environment() -> dict[str, str]:
    env = os.environ.copy()
    if sys.platform == "win32":
        windows = Path(os.environ["SystemRoot"])
        prefix = Path(sys.prefix)
        base_prefix = Path(sys.base_prefix)
        # Qt imports Windows' ICU DLLs. A developer PATH can make PyInstaller
        # collect an incompatible same-name DLL from another application, while
        # venv and Conda environments still need Python's own DLL directories
        # (OpenSSL, SQLite, libffi, etc.).
        candidates = (
            windows / "System32",
            windows,
            prefix,
            prefix / "Scripts",
            prefix / "Library" / "bin",
            prefix / "DLLs",
            base_prefix,
            base_prefix / "Library" / "bin",
            base_prefix / "DLLs",
        )
        seen: set[str] = set()
        path_entries: list[str] = []
        for candidate in candidates:
            entry = str(candidate)
            norm = os.path.normcase(os.path.normpath(entry))
            if norm not in seen and candidate.is_dir():
                seen.add(norm)
                path_entries.append(entry)
        env["PATH"] = os.pathsep.join(path_entries)
    return env


def _smoke_test_environment(base_env: dict[str, str]) -> dict[str, str]:
    """Environment for running the packaged EXE as an end user's machine would.

    The build PATH still lists Python/Conda DLL directories; a DLL missing from
    the bundle would be found there and the startup check would falsely pass.
    """
    env = dict(base_env)
    if sys.platform == "win32":
        # os.environ.copy() upper-cases keys on Windows; match names case-insensitively.
        windows = next(
            (v for k, v in env.items() if k.upper() == "SYSTEMROOT" and v),
            os.environ.get("SystemRoot") or r"C:\Windows",
        )
        for key in [k for k in env if k.upper() == "PATH"]:
            del env[key]
        env["PATH"] = os.pathsep.join((str(Path(windows) / "System32"), str(windows)))
    return env


def build():
    """Package SayInk with PyInstaller."""
    from sayink_build.dependency_check import require_release_dependencies

    # Validate before killing a running app or clearing its previous build.
    require_release_dependencies()
    print("=" * 55)
    print("  SayInk Build Script")
    print("=" * 55)
    print()

    print("[1/3] Building SayInk with PyInstaller...")

    if importlib.util.find_spec("PyInstaller") is None:
        print("\n[ERROR] PyInstaller 未安装（它只在打包时需要）: pip install -r requirements-build.txt")
        sys.exit(1)

    dist_parent, app_name = _prepare_dist_output_dir()

    main_script = str(SCRIPT_DIR / "sayink" / "main.py")
    win_dll_rthook = SCRIPT_DIR / "sayink_build" / "pyi_rth_sayink_win_dll.py"
    if not win_dll_rthook.is_file():
        print(f"\n[ERROR] Missing runtime hook: {win_dll_rthook}")
        sys.exit(1)

    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    spin_icons = SCRIPT_DIR / "sayink" / "ui" / "icons"
    args = [
        main_script,
        f"--name={app_name}",
        f"--distpath={dist_parent}",
        f"--specpath={BUILD_DIR}",
        "--onedir",
        "--windowed",
        "--noconfirm",
        "--clean",
        "--noupx",
        f"--runtime-hook={win_dll_rthook}",
        f"--icon={SCRIPT_DIR / 'sayink' / 'icon.ico'}",
        # Non-imported PNG steppers used by settings QSS (Path(__file__).parent/icons).
        f"--add-data={spin_icons}{os.pathsep}sayink/ui/icons",
    ]

    if sys.platform == "win32":
        from sayink_build.pyinstaller_version_info import write_version_file

        vf = BUILD_DIR / "file_version_info.txt"
        write_version_file(vf)
        args.append(f"--version-file={vf}")

    args.extend([
        "--hidden-import=pynput.keyboard._win32",
        "--hidden-import=pynput.mouse._win32",
        "--hidden-import=sounddevice",
        "--hidden-import=numpy",
        "--hidden-import=httpx",
        "--hidden-import=httpcore",
        "--hidden-import=pyperclip",
        # Paste uses Win32 keybd_event. pyautogui pulls in Pillow, and the
        # frozen app dies decompressing that Pillow module from the PYZ archive.
        "--exclude-module=pyautogui",
        "--exclude-module=pyscreeze",
        "--exclude-module=PIL",
        "--exclude-module=mouseinfo",
        "--exclude-module=pytweening",
        "--hidden-import=win32gui",
        "--hidden-import=win32api",
        "--hidden-import=win32con",
        "--hidden-import=win32cred",
        # CredRead returns a pywintypes time, which imports win32timezone
        # lazily. Without this, the frozen app cannot read the saved API key.
        "--hidden-import=win32timezone",
        "--hidden-import=pyaudiowpatch",
        "--hidden-import=PyQt6.QtNetwork",
        "--hidden-import=PyQt6.QtMultimedia",
        "--hidden-import=sherpa_onnx",
        # The speaker-activity guard runs one small ONNX graph through
        # onnxruntime's inference API. onnxruntime/__init__.py also mentions
        # its transformers/training helpers, and PyInstaller follows those
        # into torch, scipy, pandas, sklearn and matplotlib (+200 MB that
        # the app never imports). Keep the installer at its lite size.
        "--hidden-import=onnxruntime",
        "--exclude-module=onnxruntime.transformers",
        "--exclude-module=onnxruntime.training",
        "--exclude-module=onnxruntime.quantization",
        "--exclude-module=onnxruntime.tools",
        "--exclude-module=onnxruntime.datasets",
        "--exclude-module=torch",
        "--exclude-module=torchvision",
        "--exclude-module=torchaudio",
        "--exclude-module=scipy",
        "--exclude-module=sklearn",
        "--exclude-module=pandas",
        "--exclude-module=matplotlib",
        "--exclude-module=sympy",
        "--exclude-module=tensorboard",
        "--exclude-module=IPython",
    ])

    build_env = _build_environment()
    result = subprocess.run([sys.executable, "-m", "PyInstaller", *args], env=build_env, check=False)
    if result.returncode:
        sys.exit(result.returncode)

    dist_dir = dist_parent / app_name
    exe_path = dist_dir / "SayInk.exe"
    if app_name != "SayInk":
        alt_exe = dist_dir / f"{app_name}.exe"
        if alt_exe.is_file() and not exe_path.exists():
            alt_exe.replace(exe_path)
        marker = dist_parent / "SAYINK_STAGING_DIR.txt"
        marker.write_text(app_name, encoding="utf-8")
    elif (dist_parent / "SAYINK_STAGING_DIR.txt").exists():
        (dist_parent / "SAYINK_STAGING_DIR.txt").unlink(missing_ok=True)

    if not exe_path.exists():
        print("\n[ERROR] Build failed — SayInk.exe not found.")
        sys.exit(1)

    if sys.platform == "win32":
        print("    Checking the packaged executable starts Qt ...")
        try:
            smoke = subprocess.run(
                [str(exe_path), "--startup-smoke-test"],
                cwd=dist_dir,
                env=_smoke_test_environment(build_env),
                timeout=30,
                check=False,
            )
        except subprocess.TimeoutExpired:
            print("[ERROR] Packaged Qt startup check timed out.")
            sys.exit(1)
        if smoke.returncode:
            print(f"[ERROR] Packaged Qt startup check failed (exit code {smoke.returncode}).")
            sys.exit(1)

    from sayink_build.release_signing import SigningError, sign_file_if_configured

    try:
        sign_file_if_configured(exe_path)
    except SigningError as exc:
        print(f"\n[ERROR] {exc}")
        sys.exit(1)

    print()
    with_model = bundle_model_requested()
    models_dst = dist_dir / "models"
    model_ids = bundle_model_ids() if with_model else bundle_aux_model_ids()
    if with_model:
        print(f"[2/3] Copying Fun-ASR-Nano, CAM++, Silero VAD and speaker-activity to {models_dst} ...")
    else:
        print(
            f"[2/3] Lite build: bundling CAM++, Silero VAD and speaker-activity into {models_dst} "
            "(Fun-ASR-Nano is downloaded on first start)."
        )
    downloaded = _find_model_sources(model_ids=model_ids)
    _require_bundle_model(downloaded, model_ids)
    _require_pinned_content(downloaded)

    models_dst.mkdir(parents=True, exist_ok=True)
    for dir_name, src_path in downloaded:
        dst_path = models_dst / dir_name
        if dst_path.exists():
            shutil.rmtree(dst_path)
        shutil.copytree(src_path, dst_path)
        print(f"    + {dir_name}")

    total_size = sum(
        f.stat().st_size for f in dist_dir.rglob("*") if f.is_file()
    )
    size_mb = total_size / (1024 * 1024)

    print()
    print("=" * 55)
    print("  [3/3] Build Complete!")
    print("=" * 55)
    print(f"  Output folder : {dist_dir}")
    print(f"  Executable    : {exe_path}")
    print(f"  Total size    : {size_mb:.0f} MB")
    print(f"  Models        : {len(downloaded)} models in models/ folder")
    print()
    print("  Distribution:")
    print("    Portable: zip this folder and share.")
    print("    Installer only: run python build_release.py — staging is removed after Setup.exe.")
    print("=" * 55)


if __name__ == "__main__":
    build()
