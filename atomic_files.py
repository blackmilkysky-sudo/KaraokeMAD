"""Local file operations that tolerate brief Windows sharing violations."""
import json
import os
from pathlib import Path
import tempfile
import time


def retry_windows_lock(operation, *args, **kwargs):
    """Retry only a single file operation, never the surrounding workflow."""
    for delay in (.02, .04, .08, .16, .32, None):
        try:
            return operation(*args, **kwargs)
        except PermissionError as exc:
            if delay is None or getattr(exc, 'winerror', None) not in (5, 32, 33):
                raise
            time.sleep(delay)


def publish_new_files(stage: Path, folder: Path, names) -> None:
    """Publish staged siblings without replacing existing files on any platform."""
    published = []
    try:
        for name in names:
            src, dst = stage / name, folder / name
            identity = src.stat()
            if os.name == 'nt':
                retry_windows_lock(src.rename, dst)
            else:
                os.link(src, dst)
            published.append((dst, identity))
    except BaseException as error:
        for dst, identity in reversed(published):
            try:
                if os.path.samestat(dst.lstat(), identity):
                    retry_windows_lock(dst.unlink, missing_ok=True)
            except FileNotFoundError:
                pass
            except OSError as cleanup:
                error.add_note(f'无法撤回本次发布的文件 {dst}，请检查文件占用。{cleanup}')
        raise


def write_json_atomic(target: Path, data) -> None:
    write_text_atomic(target, json.dumps(data, ensure_ascii=False, indent=2))


def write_text_atomic(target: Path, payload: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(
        mode='w', encoding='utf-8', dir=target.parent, delete=False, suffix='.tmp'
    )
    pending = Path(stream.name)
    try:
        with stream:
            stream.write(payload)
        # Do not unlink the destination or fall back to a non-atomic copy.
        retry_windows_lock(pending.replace, target)
    finally:
        retry_windows_lock(pending.unlink, missing_ok=True)
