"""Expire signed downloads after a grace period for transfers."""
import os
import time
from contextlib import suppress
from pathlib import Path


def clean_exports(upload_dir: str | Path) -> None:
    """Only remove generated documents from the dedicated export tree."""
    root = Path(upload_dir) / "exports"
    if root.is_symlink():
        return
    cutoff = time.time() - 900
    for directory, _, files in os.walk(root, topdown=False):
        folder = Path(directory)
        for name in files:
            expire_document(folder / name, cutoff)
        if folder != root:
            remove_empty_folder(folder, cutoff, bool(files))


def remove_empty_folder(folder: Path, cutoff: float, had_files: bool) -> None:
    """Keep newly allocated empty directories until the renderer has had time to write."""
    with suppress(OSError):
        if had_files or folder.stat().st_mtime < cutoff:
            folder.rmdir()


def expire_document(path: Path, cutoff: float) -> None:
    """Ignore concurrent cleanup by another worker."""
    with suppress(FileNotFoundError):
        if path.suffix.lower() not in {".pdf", ".docx", ".html"} or path.is_symlink():
            return
        if path.stat().st_mtime < cutoff:
            path.unlink()
