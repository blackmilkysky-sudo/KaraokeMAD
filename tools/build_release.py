"""Build a portable Windows ZIP from tracked files, required modules and local runtimes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import zipfile
if __package__:
    from .release_inventory import audit_inventory
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from release_inventory import audit_inventory


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from atomic_files import publish_new_files

RUNTIME_TREES = ("runtime", "vendor", "audio_vendor", "ui_vendor", "gpu_vendor")
MODELS = (
    "model.int8.onnx", "Reverb_HQ_By_FoxJoy.onnx", "UVR_MDXNET_KARA_2.onnx",
    "UVR-MDX-NET-Inst_HQ_3.onnx", "mad/face.onnx", "mad/text_detect.onnx",
    "mad/text.onnx", "mad/tokenizer.json", "mad/vision.onnx",
)
OPTIONAL_ONNX = tuple(name for name in MODELS if name.endswith(".onnx"))
GUIDES = {"AGENT_WORKFLOW.md", "MAD_VISION.md", "MAD_FOLDER_AGENT.md", "ROADMAP.md"}
TOP_LEVEL_DOCS = ("README.md", "使用说明.md", "THIRD_PARTY_NOTICES.md")
REQUIRED_MODULES = {
    "atomic_files.py", "batch_projects.py", "kana_variants.py", "korean_review_state.py",
    "nico_style_transfer.py", "delivery_audit.py", "adobe_pcm.py", "qt_ui/adobe_pcm_dialog.py", "mad/project_compare.py", "qt_ui/mad_director.py",
    "mad/director.py", "mad/native_preview.py", "mad/transition_timing.py",
    "mad/vision_backend.py",
}


def release_files(*, lite=False):
    tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
    names = set(tracked.decode("utf8").split("\0")) | REQUIRED_MODULES
    if lite:
        names -= {"models/" + name for name in OPTIONAL_ONNX}
    for name in sorted(REQUIRED_MODULES):
        if not (ROOT / name).is_file():
            raise FileNotFoundError(name)
    for name in sorted(names):
        if not name or name.startswith((".", "test_", "tools/")) or Path(name).match("test_*.py"):
            continue
        if name.startswith("docs/") and Path(name).name not in GUIDES:
            continue
        yield Path(name)
    for name in MODELS:
        if not lite or name not in OPTIONAL_ONNX:
            yield Path("models", name)
    for tree in RUNTIME_TREES:
        base = ROOT / tree
        if not base.is_dir():
            raise FileNotFoundError(base)
        for folder, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in {"__pycache__", ".git", ".pytest_cache"}
                             and not (Path(folder) == base and d == "bin"))
            for name in sorted(files):
                if name.endswith((".pyc", ".pyo", ".log", ".tmp", ".key", ".pem", ".lock")):
                    continue
                if name.startswith(".env") or name in {"direct_url.json", "settings.json"}:
                    continue
                yield (Path(folder) / name).relative_to(ROOT)


def inspect_release(*, lite=False):
    """Inspect a single snapshot of archive member names before opening a ZIP."""
    members = list(release_files(lite=True) if lite else release_files())
    entries = []
    for rel in members:
        src = ROOT / rel
        if not src.is_file() or src.resolve() != src:
            raise ValueError(f"Missing or redirected input: {rel}")
        if rel.as_posix() == "docs/ROADMAP.md":
            _roadmap_bytes(src)
        entries.append((rel.as_posix(), src.stat().st_size))
    required = REQUIRED_MODULES | {"models/" + model for model in MODELS if not lite or model not in OPTIONAL_ONNX}
    for directory in ("", "mad", "qt_ui"):
        required.update(p.relative_to(ROOT).as_posix() for p in (ROOT/directory).glob("*.py")
                        if not p.name.startswith("test_"))
    required.update({"app.py", "runtime/python.exe", "启动歌紡ぎ.cmd", "models/vocab.json"})
    return members, audit_inventory(entries, sorted(required))


def _roadmap_bytes(src):
    """Never include engineering notes when a public section marker changes."""
    text = src.read_text(encoding="utf-8-sig")
    start = re.search(r"^## 12 项验收清单[ \t]*$", text, re.MULTILINE)
    end = re.search(r"^## 历史执行记录(?:[ \t].*)?$", text, re.MULTILINE)
    if not start or not end or start.end() >= end.start() or not text[start.end():end.start()].strip():
        raise ValueError("ROADMAP 发布范围无效，请检查「12 项验收清单」和「历史执行记录」标题及正文。")
    return text[start.start():end.start()].encode("utf8")


def _source_revision():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT).strip()
    return {"head": git("rev-parse", "HEAD").decode("ascii"),
            "dirty": bool(git("status", "--porcelain", "-z"))}


def _root_launcher_bytes():
    """Return a clean top-level Windows launcher pointing into the bundled app/ tree."""
    lines = [
        "@echo off",
        "setlocal",
        'set "PYTHONPATH="',
        'set "PYTHONHOME="',
        'set "PYTHONSTARTUP="',
        'set "PYTHONUSERBASE="',
        'set "PYTHONNOUSERSITE=1"',
        'set "VIRTUAL_ENV="',
        'set "CONDA_PREFIX="',
        'set "QT_PLUGIN_PATH="',
        'set "QT_QPA_PLATFORM_PLUGIN_PATH="',
        'set "IMAGEIO_FFMPEG_EXE="',
        'set "UTATSUMUGI_RELEASE_URL=https://github.com/blackmilkysky-sudo/KaraokeMAD/releases"',
        'if not exist "%~dp0app\\" goto :missing_runtime',
        'pushd "%~dp0app"',
        'if exist "%~dp0app\\runtime\\pythonw.exe" (',
        '    start "" "%~dp0app\\runtime\\pythonw.exe" -X utf8 "%~dp0app\\app.py" %*',
        "    popd",
        "    exit /b 0",
        ")",
        'if exist "%~dp0app\\runtime\\python.exe" goto :run_console',
        "popd",
        "goto :missing_runtime",
        "",
        ":run_console",
        '"%~dp0app\\runtime\\python.exe" -X utf8 "%~dp0app\\app.py" %*',
        'set "_rc=%ERRORLEVEL%"',
        'if not "%_rc%"=="0" pause',
        "popd",
        "exit /b %_rc%",
        "",
        ":missing_runtime",
        "chcp 65001 >nul 2>&1",
        "echo.",
        "echo ========================================================================",
        "echo  [歌紡ぎ / Utatsumugi] 未检测到内置便携运行环境 (app\\runtime\\python.exe)",
        "echo  Missing bundled portable Python runtime (app\\runtime\\python.exe).",
        "echo ========================================================================",
        "echo.",
        "echo  请从 GitHub Releases 下载完整便携压缩包（勿下载 Source code 源码包），",
        "echo  完整解压后再双击本启动脚本：",
        "echo  Please download the complete portable ZIP from Releases (not Source code),",
        "echo  extract all files, and launch again:",
        "echo.",
        "echo    %UTATSUMUGI_RELEASE_URL%",
        "echo.",
        'set "_open_dl="',
        'set /p "_open_dl=是否立即在浏览器中打开便携包下载页面？输入 Y 回车打开，直接回车退出 [Y/N]: "',
        'if /i "%_open_dl%"=="Y" start "" "%UTATSUMUGI_RELEASE_URL%"',
        "exit /b 1",
        "",
    ]
    return "\r\n".join(lines).encode("utf8")


def _top_level_doc_bytes(src):
    text = src.read_text(encoding="utf8")
    for prefix in ("docs/", "models/", "ui_assets/"):
        text = text.replace(f"]({prefix}", f"](app/{prefix}")
    return text.encode("utf8")


def _write_bytes_entry(archive, name, data, now_tuple):
    info = zipfile.ZipInfo(name, date_time=now_tuple)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.compress_level = 3
    archive.writestr(info, data)
    return {"path": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def build(tag, *, output_dir=None, lite=False):
    if not re.fullmatch(r"v[0-9]+(?:\.[0-9]+){2}(?:-[A-Za-z0-9.-]+)?", tag):
        raise ValueError("Expected a tag such as v2026.12.17")
    out = ROOT / "dist" if output_dir is None else Path(output_dir)
    out.mkdir(exist_ok=True)
    suffix = "-editing-lite" if lite else ""
    target = out / f"KaraokeMAD-{tag}-windows-x64{suffix}.zip"
    checksum = target.with_suffix(".zip.sha256")
    manifest = target.with_suffix(".manifest.json")
    companion = out / f"KaraokeMAD-{tag}-models.zip"
    companion_files = [companion.with_suffix(".zip.sha256"), companion.with_suffix(".manifest.json"), companion]
    for path in [target, checksum, manifest] + (companion_files if lite else []):
        if path.exists():
            raise FileExistsError(path)
    members, report = inspect_release(lite=True) if lite else inspect_release()
    if not report["ok"]:
        raise ValueError("发布清单预检失败：" + "；".join(i["message"] for i in report["errors"][:5]))
    revision = _source_revision()
    if lite and revision["dirty"]:
        raise ValueError("轻量包和模型补充包必须来自同一干净 Git 提交")
    entries = []
    now_tuple = time.localtime()[:6]
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        stage = Path(tmp)
        staged = stage / target.name
        with zipfile.ZipFile(staged, "x", zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
            # Expose only a clean launcher and key guides at the ZIP root; place all internals in app/.
            entries.append(_write_bytes_entry(archive, "KaraokeMAD/启动歌紡ぎ.cmd", _root_launcher_bytes(), now_tuple))
            for doc_name in TOP_LEVEL_DOCS:
                doc_src = ROOT / doc_name
                if doc_src.is_file() and doc_src.resolve() == doc_src:
                    entries.append(
                        _write_bytes_entry(archive, "KaraokeMAD/" + doc_name, _top_level_doc_bytes(doc_src), now_tuple)
                    )
            if lite:
                marker = dict(edition="editing-lite", version=tag, git=revision["head"],
                              optional_onnx=["models/" + name for name in OPTIONAL_ONNX])
                entries.append(_write_bytes_entry(archive, "KaraokeMAD/app/portable-edition.json",
                                                  json.dumps(marker).encode("utf8"), now_tuple))
                guide = ("Editing Lite omits optional ONNX models. No model is fetched automatically.\n"
                         "To add them, verify the archive SHA-256 and the corresponding release manifest, "
                         "including edition version, commit, and digest. Extract the model companion to "
                         "a separate directory. Check each model SHA-256 against its manifest and copy "
                         "only the listed model files into app/models preserving subdirectories. "
                         "Never replace an existing model. Run portable_check.py --verify-hashes.\n")
                entries.append(_write_bytes_entry(archive, "KaraokeMAD/EDITING-LITE.txt", guide.encode("utf8"), now_tuple))
            for rel in members:
                src = ROOT / rel
                if not src.is_file() or src.resolve() != src:
                    raise ValueError(f"Missing or redirected input: {rel}")
                name = "KaraokeMAD/app/" + rel.as_posix()
                sha = hashlib.sha256()
                if rel.as_posix() == "docs/ROADMAP.md":
                    # Keep historical engineering handoffs out of the binary distribution.
                    data = _roadmap_bytes(src)
                    entries.append(_write_bytes_entry(archive, name, data, now_tuple))
                else:
                    info = zipfile.ZipInfo.from_file(src, name)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.compress_level = 3
                    with src.open("rb") as source, archive.open(info, "w") as dest:
                        while block := source.read(1024 * 1024):
                            dest.write(block)
                            sha.update(block)
                    entries.append({"path": name, "bytes": archive.getinfo(name).file_size,
                                    "sha256": sha.hexdigest()})
        with staged.open("rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        with (stage / checksum.name).open("x", encoding="ascii", newline="\n") as f:
            f.write(f"{digest}  {target.name}\n")
        metadata = dict(version=tag, git=revision, archive=target.name, sha256=digest, files=entries)
        if lite:
            model_entries = []
            with zipfile.ZipFile(stage / companion.name, "x", zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
                for name in OPTIONAL_ONNX:
                    rel = Path("models", name)
                    src = ROOT / rel
                    if not src.is_file() or src.resolve() != src or not src.stat().st_size:
                        raise ValueError(f"Missing or redirected model: {rel}")
                    sha = hashlib.sha256()
                    arcname = rel.as_posix()
                    with src.open("rb") as source, archive.open(arcname, "w", force_zip64=True) as dest:
                        while block := source.read(1024 * 1024):
                            dest.write(block)
                            sha.update(block)
                    model_entries.append(dict(path=arcname, bytes=archive.getinfo(arcname).file_size,
                                              sha256=sha.hexdigest()))
            if _source_revision() != revision:
                raise ValueError("构建期间 Git 版本发生变化")
            with (stage / companion.name).open("rb") as f:
                model_digest = hashlib.file_digest(f, "sha256").hexdigest()
            model_manifest = dict(version=tag, git=revision, archive=companion.name, sha256=model_digest,
                                  editing_lite=dict(archive=target.name, sha256=digest), files=model_entries)
            (stage / companion_files[0].name).write_text(
                f"{model_digest}  {companion.name}\n", encoding="ascii")
            (stage / companion_files[1].name).write_text(
                json.dumps(model_manifest, ensure_ascii=False, indent=2), encoding="utf8")
            metadata.update(edition="editing-lite", model_companion=dict(archive=companion.name,
                                                                         sha256=model_digest))
        (stage / manifest.name).write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf8")
        # A late collision must leave the previous release untouched. Expose the ZIP last.
        publish_new_files(stage, out, [f.name for f in companion_files if lite] + [checksum.name, manifest.name, target.name])
    print(target, target.stat().st_size, digest)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", nargs="?")
    parser.add_argument("--check", action="store_true", help="只检查清单和输入体积，不创建发布包")
    parser.add_argument("--lite", action="store_true", help="同时构建轻量编辑包和匹配的 ONNX 补充包")
    args = parser.parse_args()
    if args.check:
        _, report = inspect_release(lite=args.lite)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        raise SystemExit(0 if report["ok"] else 1)
    if not args.tag:
        parser.error("请提供版本号，或使用 --check 预检")
    build(args.tag, lite=args.lite)
