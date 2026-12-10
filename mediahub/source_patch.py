"""Shared, version-checked local upstream source repair primitives."""
import hashlib
import os
from pathlib import Path
import tempfile


def blob_sha(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()


def source_file(source, relative):
    target = Path(source).resolve() / relative
    if target.is_symlink() or not target.is_file() or target.resolve() != target:
        return None
    return target


def replace_source(target, original, changed):
    """Compile and atomically replace only an unchanged, regular source file."""
    compile(changed, str(target), "exec")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".mediahub-patch-", delete=False) as out:
            temporary = Path(out.name)
            out.write(changed)
        temporary.chmod(target.stat().st_mode & 0o777)
        if target.is_symlink() or target.resolve() != target or target.read_bytes() != original:
            return "skipped_changed_source"
        os.replace(temporary, target)
        return "applied"
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
