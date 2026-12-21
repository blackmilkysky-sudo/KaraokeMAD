"""Pure-function pre-flight audit of a portable Windows release manifest.

Audits an in-memory ``(relative_path, byte_size)`` inventory against a sequence
of required relative file paths using only the Python standard library. Never
scans the filesystem, runs git, builds archives, or extracts ZIP files.

Detects missing or zero-byte required files, duplicate entries, Windows case
and path-separator conflicts, absolute or path-traversal entries (with private
absolute paths redacted), and leaked personal projects, test artifacts, caches,
private keys, or local machine configuration while respecting legitimate files
inside third-party runtime trees (such as ``tests/``, CA certificate bundles,
sample data, and ``tokenizer.json``).
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
import posixpath
import re
from typing import Any

SCHEMA_VERSION = 1

RUNTIME_TREES: tuple[str, ...] = (
    "runtime",
    "vendor",
    "audio_vendor",
    "ui_vendor",
    "gpu_vendor",
)
_RUNTIME_TREE_MAP: dict[str, str] = {name.casefold(): name for name in RUNTIME_TREES}

ALLOWED_GUIDE_DOCS: frozenset[str] = frozenset(
    {"AGENT_WORKFLOW.md", "MAD_VISION.md", "MAD_FOLDER_AGENT.md", "ROADMAP.md"}
)

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f]")

_CACHE_DIRS: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        ".idea",
        ".vscode",
        "htmlcov",
    }
)
_CACHE_EXTS: tuple[str, ...] = (
    ".pyc",
    ".pyo",
    ".tmp",
    ".temp",
    ".bak",
    ".orig",
    ".swp",
    ".swo",
    ".log",
    ".lock",
    ".partial",
    ".download",
)
_CACHE_FILENAMES: frozenset[str] = frozenset(
    {"thumbs.db", ".ds_store", "desktop.ini", ".coverage", "coverage.xml"}
)

_PRIVATE_KEY_EXTS: tuple[str, ...] = (".key", ".p12", ".pfx", ".jks", ".keystore", ".ppk")
_PRIVATE_KEY_FILENAMES: frozenset[str] = frozenset(
    {
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "credentials.json",
        "secrets.json",
        "token.json",
        "auth.json",
        ".netrc",
        ".pypirc",
        ".npmrc",
    }
)
_PRIVATE_PEM_HINT_RE = re.compile(r"(?:^|[._-])(priv|private|secret|key|id_rsa|id_ed25519|id_ecdsa|id_dsa)(?:[._-]|$)", re.I)

_LOCAL_CONFIG_FILENAMES: frozenset[str] = frozenset(
    {
        "settings.json",
        "preferences.json",
        "direct_url.json",
        "config.local.json",
        "local_settings.json",
        "user_dict.json",
        "personal_dict.json",
    }
)

_PERSONAL_PROJECT_FILENAMES: frozenset[str] = frozenset(
    {
        "mad_project.json",
        "project.utatsumugi.json",
        "utatsumugi.project.json",
        "karaokemad.project.json",
        "timeline.json",
        "library.json",
    }
)
_PERSONAL_PROJECT_EXTS: tuple[str, ...] = (".n3proj",)
_PERSONAL_PROJECT_DIRS: frozenset[str] = frozenset(
    {"projects", "exports", "dist", "output", "outputs", "songs", "deliveries", "work", "workspace"}
)
_PERSONAL_MEDIA_EXTS: tuple[str, ...] = (
    ".lrc",
    ".krc",
    ".yrc",
    ".ass",
    ".ssa",
    ".srt",
    ".mp4",
    ".mkv",
    ".mov",
    ".avi",
    ".wav",
    ".flac",
    ".mp3",
    ".m4a",
    ".ogg",
)

_PROJECT_TEST_DIRS: frozenset[str] = frozenset(
    {"tests", "test", "e2e", "demo_walkthrough", "karaokemad-tests"}
)
_SOURCE_TOP_DIRS: frozenset[str] = frozenset({"mad", "qt_ui"})
_SOURCE_EXTS: tuple[str, ...] = (".py", ".pyw", ".pyi", ".jsx")


def _is_absolute_path(raw: str) -> bool:
    if not raw:
        return False
    if raw.startswith(("/", "\\", "~/", "~\\")):
        return True
    if _WINDOWS_DRIVE_RE.match(raw):
        return True
    return False


def _has_traversal(raw: str) -> bool:
    parts = re.split(r"[\\/]+", raw)
    return any(part == ".." for part in parts)


def _safe_basename(raw: str) -> str:
    cleaned = raw.rstrip("/\\")
    if not cleaned:
        return ""
    parts = [p for p in re.split(r"[\\/]+", cleaned) if p]
    if not parts:
        return ""
    base = parts[-1]
    if base in ("", ".", "..") or _WINDOWS_DRIVE_RE.match(base):
        return ""
    parent = parts[-2].casefold() if len(parts) >= 2 else ""
    if parent in {"users", "home"} and "." not in base:
        return ""
    return base


def _redact_unsafe_path(raw: str, *, kind: str) -> str:
    tag = "<REDACTED_ABS>" if kind == "abs" else "<REDACTED_TRAVERSAL>"
    base = _safe_basename(raw)
    return f"{tag}/{base}" if base else tag


def _normalize_rel_posix(raw: str) -> str:
    replaced = raw.replace("\\", "/")
    norm = posixpath.normpath(replaced)
    if norm == ".":
        return ""
    return norm.lstrip("/")


def _add_issue(bucket: list[dict[str, str]], path: str, code: str, message: str) -> None:
    bucket.append({"path": path, "code": code, "message": message})


def _classify_zone(rel_posix: str) -> tuple[str, str]:
    """Return ``(zone, runtime_tree_name)`` where zone is 'runtime' | 'models' | 'project'."""
    top = rel_posix.split("/", 1)[0]
    top_cf = top.casefold()
    if top_cf in _RUNTIME_TREE_MAP:
        return "runtime", _RUNTIME_TREE_MAP[top_cf]
    if top_cf == "models":
        return "models", ""
    return "project", ""


def _classify_size_bucket(rel_posix: str) -> tuple[str, str]:
    """Return ``(bucket, runtime_tree_name)`` for volume aggregation."""
    zone, tree_name = _classify_zone(rel_posix)
    if zone == "runtime":
        return "runtime", tree_name
    if zone == "models":
        return "models", ""
    parts = rel_posix.split("/")
    top_cf = parts[0].casefold()
    lower = rel_posix.lower()
    if top_cf in _SOURCE_TOP_DIRS or (len(parts) == 1 and lower.endswith(_SOURCE_EXTS)):
        return "source", ""
    if lower.endswith(_SOURCE_EXTS) and top_cf not in {"ui_assets", "docs"}:
        return "source", ""
    return "other", ""


def _audit_entry_policy(
    rel_posix: str,
    size: int,
    *,
    is_required: bool,
    errors: list[dict[str, str]],
    warnings: list[dict[str, str]],
) -> None:
    """Apply context-aware hygiene checks distinguishing project dirs from runtime trees."""
    zone, _tree = _classify_zone(rel_posix)
    parts = rel_posix.split("/")
    parts_cf = [p.casefold() for p in parts]
    dir_parts_cf = parts_cf[:-1]
    filename = parts[-1]
    filename_cf = filename.casefold()

    # 1. Caches / VCS / temp artifacts are never allowed anywhere (unless explicitly required).
    if not is_required:
        # The stdlib's venv package is source code, not a virtual environment.
        dirs = dir_parts_cf[3:] if dir_parts_cf[:3] == ["runtime", "lib", "venv"] else dir_parts_cf
        if any(d in _CACHE_DIRS for d in dirs):
            _add_issue(
                errors,
                rel_posix,
                "cache_or_temp_artifact",
                f"发布包不应包含缓存或版本控制目录：{rel_posix}",
            )
            return
        if filename_cf in _CACHE_FILENAMES or filename_cf.endswith(_CACHE_EXTS):
            _add_issue(
                errors,
                rel_posix,
                "cache_or_temp_artifact",
                f"发布包不应包含缓存、日志或临时文件：{rel_posix}",
            )
            return

    # 2. Private keys, secrets, and local machine config.
    if not is_required:
        if (
            filename_cf in _PRIVATE_KEY_FILENAMES
            or filename_cf.startswith(("id_rsa.", "id_ed25519.", "id_ecdsa.", "id_dsa.", ".env"))
            or filename_cf.endswith(_PRIVATE_KEY_EXTS)
            or (filename_cf.startswith("service_account") and filename_cf.endswith(".json"))
        ):
            _add_issue(
                errors,
                rel_posix,
                "private_key_or_secret",
                f"检测到疑似私钥、凭据或环境密钥文件：{rel_posix}",
            )
            return
        if filename_cf.endswith(".pem"):
            # Inside third-party runtime trees, allow standard CA certificate bundles
            # (e.g. certifi/cacert.pem, ssl/cert.pem) while rejecting private-key PEM names.
            if zone != "runtime" or _PRIVATE_PEM_HINT_RE.search(filename):
                _add_issue(
                    errors,
                    rel_posix,
                    "private_key_or_secret",
                    f"检测到意外混入的 PEM 密钥/证书文件：{rel_posix}",
                )
                return
        if filename_cf in _LOCAL_CONFIG_FILENAMES or filename_cf.endswith(".user"):
            _add_issue(
                errors,
                rel_posix,
                "local_config",
                f"检测到本机配置或本地安装记录文件：{rel_posix}",
            )
            return

    # 3. Personal project files are disallowed everywhere (unless explicitly required).
    if not is_required:
        if (
            filename_cf in _PERSONAL_PROJECT_FILENAMES
            or filename_cf.endswith(_PERSONAL_PROJECT_EXTS)
            or filename_cf.endswith(".reference.json")
        ):
            _add_issue(
                errors,
                rel_posix,
                "personal_project_file",
                f"检测到个人工程或单曲参考文件：{rel_posix}",
            )
            return

    # Inside third-party runtime trees or models/, legitimate tests/, sample data,
    # CA certs, and tokenizer.json are expected and must not be false-flagged.
    if zone == "runtime":
        return

    if zone == "models":
        if not is_required and filename_cf.endswith(_PERSONAL_MEDIA_EXTS):
            _add_issue(
                errors,
                rel_posix,
                "personal_media_file",
                f"模型目录混入个人音视频或歌词文件：{rel_posix}",
            )
        return

    # 4. Project-zone-only checks (outside runtime trees and models/).
    if is_required:
        return

    top_cf = parts_cf[0]

    # Hidden dotfiles/dirs at project root (e.g. .gitignore, .env already caught above)
    if any(p.startswith(".") for p in parts):
        _add_issue(
            errors,
            rel_posix,
            "local_config",
            f"项目目录包含隐藏文件或本机配置：{rel_posix}",
        )
        return

    # Test files & test artifact directories
    if (
        any(d in _PROJECT_TEST_DIRS or d.startswith("v1-check-") for d in dir_parts_cf)
        or top_cf in _PROJECT_TEST_DIRS
        or (filename_cf.startswith("test_") and filename_cf.endswith(".py"))
        or filename_cf.endswith("_test.py")
        or filename_cf == "conftest.py"
    ):
        _add_issue(
            errors,
            rel_posix,
            "test_artifact",
            f"项目目录混入测试脚本或测试产物：{rel_posix}",
        )
        return

    # Personal project / output directories
    if top_cf in _PERSONAL_PROJECT_DIRS:
        _add_issue(
            errors,
            rel_posix,
            "personal_project_file",
            f"项目目录混入个人工程或输出目录：{rel_posix}",
        )
        return

    # Personal media / lyrics files in project dirs (outside ui_assets)
    if top_cf != "ui_assets" and filename_cf.endswith(_PERSONAL_MEDIA_EXTS):
        _add_issue(
            errors,
            rel_posix,
            "personal_media_file",
            f"项目目录混入个人歌词或音视频文件：{rel_posix}",
        )
        return

    # Internal docs & dev tools
    if top_cf == "docs" and not (len(parts) == 2 and filename in ALLOWED_GUIDE_DOCS):
        _add_issue(
            warnings,
            rel_posix,
            "internal_doc_included",
            f"docs/ 包含非发行指南文档（可能为内部交接或草稿）：{rel_posix}",
        )
    elif top_cf == "tools":
        _add_issue(
            warnings,
            rel_posix,
            "dev_tool_included",
            f"发布包包含开发/打包辅助工具目录文件：{rel_posix}",
        )

    # Suspicious 0-byte non-required Python module in project source (excluding __init__.py)
    if size == 0 and filename_cf.endswith(".py") and filename_cf != "__init__.py":
        _add_issue(
            warnings,
            rel_posix,
            "empty_source_module",
            f"项目源码模块为空（0 字节）：{rel_posix}",
        )


def audit_inventory(
    entries: Iterable[tuple[str, int]],
    required: Sequence[str] | Iterable[str],
) -> dict[str, Any]:
    """Audit a release package manifest ``(relative_path, byte_size)`` against ``required`` files.

    Pure function using only the Python standard library; never reads disk,
    invokes git, builds, or extracts archives.
    """
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    # Normalize required list
    required_items: list[tuple[str, str]] = []  # (posix_path, casefold_key)
    required_keys: set[str] = set()
    for req_raw in required:
        if not isinstance(req_raw, str) or not req_raw.strip():
            _add_issue(errors, "", "invalid_required_path", f"required 列表包含无效路径：{req_raw!r}")
            continue
        if _is_absolute_path(req_raw):
            redacted = _redact_unsafe_path(req_raw, kind="abs")
            _add_issue(errors, redacted, "absolute_path", f"required 列表包含绝对路径（已脱敏）：{redacted}")
            continue
        if _has_traversal(req_raw):
            redacted = _redact_unsafe_path(req_raw, kind="traversal")
            _add_issue(errors, redacted, "path_traversal", f"required 列表包含越级路径（已脱敏）：{redacted}")
            continue
        req_posix = _normalize_rel_posix(req_raw)
        req_cf = req_posix.casefold()
        if req_cf not in required_keys:
            required_keys.add(req_cf)
            required_items.append((req_posix, req_cf))

    sizes_source = {"files": 0, "bytes": 0}
    sizes_models = {"files": 0, "bytes": 0}
    sizes_runtimes = {tree: {"files": 0, "bytes": 0} for tree in RUNTIME_TREES}
    sizes_other = {"files": 0, "bytes": 0}
    total_files = 0
    total_bytes = 0

    # Tracking maps for duplicate / separator / Windows case / prefix conflicts
    seen_exact: set[str] = set()
    seen_posix: dict[str, str] = {}      # norm_posix -> first raw
    seen_casefold: dict[str, str] = {}   # norm_posix.casefold() -> first norm_posix
    found_sizes: dict[str, list[int]] = {}
    all_dir_prefixes: set[str] = set()
    valid_file_keys: dict[str, str] = {}  # casefold -> norm_posix

    for entry in entries:
        if not isinstance(entry, (tuple, list)) or len(entry) != 2:
            _add_issue(errors, "", "invalid_entry", f"清单项格式无效，预期 (文件名, 字节数)：{entry!r}")
            continue
        raw_path, raw_size = entry
        if not isinstance(raw_path, str):
            _add_issue(errors, "", "invalid_path", f"文件名必须是字符串，收到 {type(raw_path).__name__}")
            continue

        # Validate byte size first (strict int, non-negative)
        size_ok = type(raw_size) is int and raw_size >= 0
        size_val = raw_size if size_ok else 0

        if not raw_path.strip():
            _add_issue(errors, "", "empty_path", "清单包含空文件名。")
            continue
        if _CONTROL_CHARS_RE.search(raw_path):
            _add_issue(errors, "<REDACTED_INVALID>", "invalid_path", "文件名包含非法控制字符。")
            continue

        if _is_absolute_path(raw_path):
            redacted = _redact_unsafe_path(raw_path, kind="abs")
            _add_issue(
                errors,
                redacted,
                "absolute_path",
                f"发布包清单包含绝对私人路径（已脱敏）：{redacted}",
            )
            total_files += 1
            total_bytes += size_val
            sizes_other["files"] += 1
            sizes_other["bytes"] += size_val
            if not size_ok:
                _add_issue(errors, redacted, "invalid_size", f"字节数无效：{raw_size!r}")
            continue

        if _has_traversal(raw_path):
            redacted = _redact_unsafe_path(raw_path, kind="traversal")
            _add_issue(
                errors,
                redacted,
                "path_traversal",
                f"发布包清单包含越级路径（已脱敏）：{redacted}",
            )
            total_files += 1
            total_bytes += size_val
            sizes_other["files"] += 1
            sizes_other["bytes"] += size_val
            if not size_ok:
                _add_issue(errors, redacted, "invalid_size", f"字节数无效：{raw_size!r}")
            continue

        if raw_path.endswith(("/", "\\")):
            rel_dir = _normalize_rel_posix(raw_path)
            _add_issue(
                errors if size_val > 0 else warnings,
                rel_dir or raw_path,
                "directory_entry",
                f"清单包含目录占位项而非文件：{rel_dir or raw_path}",
            )
            continue

        rel_posix = _normalize_rel_posix(raw_path)
        if not rel_posix:
            _add_issue(errors, "", "empty_path", "规范化后的相对路径为空。")
            continue

        if not size_ok:
            _add_issue(
                errors,
                rel_posix,
                "invalid_size",
                f"文件字节数无效（须为非负整数），收到 {raw_size!r}：{rel_posix}",
            )

        # Accumulate volume metrics
        total_files += 1
        total_bytes += size_val
        bucket, tree_name = _classify_size_bucket(rel_posix)
        if bucket == "source":
            sizes_source["files"] += 1
            sizes_source["bytes"] += size_val
        elif bucket == "models":
            sizes_models["files"] += 1
            sizes_models["bytes"] += size_val
        elif bucket == "runtime":
            sizes_runtimes[tree_name]["files"] += 1
            sizes_runtimes[tree_name]["bytes"] += size_val
        else:
            sizes_other["files"] += 1
            sizes_other["bytes"] += size_val

        rel_cf = rel_posix.casefold()
        found_sizes.setdefault(rel_cf, []).append(size_val)

        # Record parent directory prefixes for file-vs-dir collision checks
        parts = rel_posix.split("/")
        for depth in range(1, len(parts)):
            all_dir_prefixes.add("/".join(parts[:depth]).casefold())

        # Conflict checks: exact duplicate, separator/normalization collision, Windows case collision
        if raw_path in seen_exact:
            _add_issue(
                errors,
                rel_posix,
                "duplicate_entry",
                f"发布包存在重复条目：{rel_posix}",
            )
        elif rel_posix in seen_posix:
            _add_issue(
                errors,
                rel_posix,
                "path_separator_conflict",
                f"发布包存在路径分隔符或等价拼写冲突：{seen_posix[rel_posix]!r} 与 {raw_path!r}",
            )
        elif rel_cf in seen_casefold:
            _add_issue(
                errors,
                rel_posix,
                "windows_case_conflict",
                f"发布包存在 Windows 大小写冲突：{seen_casefold[rel_cf]} 与 {rel_posix}",
            )
        else:
            seen_posix[rel_posix] = raw_path
            seen_casefold[rel_cf] = rel_posix
            valid_file_keys[rel_cf] = rel_posix
            if "\\" in raw_path:
                _add_issue(
                    warnings,
                    rel_posix,
                    "non_posix_separator",
                    f"条目使用了反斜杠路径分隔符，建议统一为 POSIX '/'：{rel_posix}",
                )
            _audit_entry_policy(
                rel_posix,
                size_val,
                is_required=(rel_cf in required_keys),
                errors=errors,
                warnings=warnings,
            )
        seen_exact.add(raw_path)

    # Check file-vs-directory prefix collisions (e.g. file "mad" and "mad/director.py")
    for file_cf, file_posix in valid_file_keys.items():
        if file_cf in all_dir_prefixes:
            _add_issue(
                errors,
                file_posix,
                "path_prefix_conflict",
                f"文件路径与同名目录前缀冲突：{file_posix}",
            )

    # Required files & zero-byte checks
    for req_posix, req_cf in required_items:
        sizes_list = found_sizes.get(req_cf)
        if not sizes_list:
            _add_issue(
                errors,
                req_posix,
                "missing_required",
                f"发布包缺少必需文件：{req_posix}",
            )
        elif any(sz == 0 for sz in sizes_list):
            _add_issue(
                errors,
                req_posix,
                "empty_required_file",
                f"必需文件大小为 0 字节：{req_posix}",
            )

    runtimes_total = {
        "files": sum(v["files"] for v in sizes_runtimes.values()),
        "bytes": sum(v["bytes"] for v in sizes_runtimes.values()),
    }

    return {
        "version": SCHEMA_VERSION,
        "ok": len(errors) == 0,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "sizes": {
            "source": sizes_source,
            "models": sizes_models,
            "runtimes": sizes_runtimes,
            "runtimes_total": runtimes_total,
            "other": sizes_other,
        },
        "errors": errors,
        "warnings": warnings,
    }
