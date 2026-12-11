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


def transform_staged(raw, original_sha, stages, filename="<source-patch>"):
    """Recognize pristine or exact released stage boundaries, then upgrade.

    Never accept an arbitrary mixture of edits. Every recognized version
    must reverse to the pinned source and replay byte-for-byte.
    """
    lf=raw.replace(b"\r\n",b"\n")
    groups=[[(before.encode(),after.encode()) for before,after in stage]
            for stage in stages if stage]

    def apply(data,pairs):
        for before,after in pairs:
            if data.count(before)!=1:
                return None
            data=data.replace(before,after,1)
        return data

    for version in range(len(groups),-1,-1):
        canonical=lf
        for group in reversed(groups[:version]):
            canonical=apply(canonical,((after,before) for before,after in reversed(group)))
            if canonical is None:
                break
        if canonical is None or blob_sha(canonical)!=original_sha:
            continue
        changed=canonical
        for group in groups[:version]:
            changed=apply(changed,group)
            if changed is None:
                break
        if changed!=lf:
            continue
        for group in groups[version:]:
            changed=apply(changed,group)
            if changed is None:
                return None,"skipped_unrecognized_source"
        if changed==lf:
            return None,"already_fixed"
        if b"\r\n" in raw:
            changed=changed.replace(b"\n",b"\r\n")
        compile(changed,filename,"exec")
        return changed,"applied"
    return None,"skipped_unrecognized_source"
