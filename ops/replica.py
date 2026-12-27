"""Replicate recent authenticated snapshots into an explicitly selected folder."""
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Callable


def snapshots(folder: Path) -> list[Path]:
    """Restrict retention to regular timestamped backup files."""
    return sorted(path for path in folder.glob('*.fernet')
                  if re.fullmatch(r'[0-9]{8}T[0-9]{6}Z\.fernet', path.name)
                  and not path.is_symlink() and path.is_file())


def replicate(source: Path, destination: Path, verify: Callable[[bytes], bytes],
              confirm: Callable[[list[Path]], None] | None = None) -> None:
    """Rotate only after local verification and optional cloud acknowledgement."""
    if destination.is_symlink() or destination.samefile(source):
        raise ValueError('Choose a separate backup directory')
    files = snapshots(source)
    if not files:
        raise FileNotFoundError('No local snapshot')
    targets = []
    for snapshot in files[-30:]:
        target = destination / snapshot.name
        publish(snapshot, target, verify)
        targets.append(target)
    if confirm:
        confirm(targets)
    for old in snapshots(destination)[:-30]:
        old.unlink()


def publish(snapshot: Path, target: Path, verify: Callable[[bytes], bytes]) -> None:
    """Never stage plaintext or overwrite a conflicting snapshot."""
    data = snapshot.read_bytes()
    verify(data)
    if target.is_symlink():
        raise ValueError('Invalid destination')
    if target.exists():
        if target.read_bytes() != data:
            raise ValueError('Existing replica differs')
        return
    with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        temporary.write_bytes(data)
        if temporary.read_bytes() != data:
            raise OSError('Replica mismatch')
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
