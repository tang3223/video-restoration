"""R6 publication: copy a verified local deliverable next to its source through a separate, scoped publish view.

Every directory step is opened with O_NOFOLLOW relative to the previous descriptor, so a symlink anywhere in the
destination path (or swapped in mid-run) is rejected rather than followed. The copy goes to a hidden temp file, is re-read
and hash-verified, then hard-linked to the final name (link fails if it exists: no clobber, no partial final file). A
filesystem without hard links fails closed. The temp name is always removed.
"""
import errno
import hashlib
import os
import uuid
from pathlib import Path, PurePosixPath

from .adapter import output_name
from .media import MediaError

CHUNK = 1 << 20


class PublishError(MediaError):
    pass


def publish_name(src: Path, operation: str) -> str:
    """`<stem>-U.mp4` for successful restoration (restore/both); otherwise `<stem>.mp4` (input stem, no added suffix)."""
    return output_name(src, operation)


def check_not_source(src: Path, name: str) -> None:
    """The publish view may be misconfigured with the original absent, so the name check cannot rely on the filesystem."""
    if name.casefold() == src.name.casefold():
        raise PublishError(f"output name equals the source name, not overwriting: {name}", "output_conflict")


def _parts(rel_dir: str) -> tuple[str, ...]:
    if "\x00" in rel_dir or "\\" in rel_dir:
        raise PublishError("invalid destination path", "publish_failed")
    p = PurePosixPath(rel_dir or ".")
    if p.is_absolute() or ".." in p.parts:
        raise PublishError("destination must be relative without '..'", "publish_failed")
    return tuple(x for x in p.parts if x != ".")


def _sha(fd: int) -> tuple[str, int]:
    h, n = hashlib.sha256(), 0
    while b := os.read(fd, CHUNK):
        h.update(b)
        n += len(b)
    return h.hexdigest(), n


def publish(publish_root: Path, rel_dir: str, name: str, produced: Path) -> str:
    """Publish `produced` as `name` in `<publish_root>/<rel_dir>`. Returns the published path. Raises PublishError."""
    parts = _parts(rel_dir)
    if not name or "/" in name or "\x00" in name or name in (".", ".."):
        raise PublishError("invalid output name", "publish_failed")
    fds: list[int] = []
    tmp = f".{name}.{uuid.uuid4().hex}.tmp"
    made = False
    try:
        try:
            cur = os.open(publish_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            fds.append(cur)
            for part in parts:  # shortcut: destination dir must already exist; never created here
                cur = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur)
                fds.append(cur)
            src = os.open(produced, os.O_RDONLY | os.O_NOFOLLOW)
            fds.append(src)
            want, size = _sha(src)
            os.lseek(src, 0, os.SEEK_SET)
            dst = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=cur)
            made = True
            with os.fdopen(dst, "wb") as out:
                while b := os.read(src, CHUNK):
                    out.write(b)
                out.flush()
                os.fsync(out.fileno())
            chk = os.open(tmp, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=cur)
            try:
                got = _sha(chk)
            finally:
                os.close(chk)
            if got != (want, size):
                raise PublishError("copied file failed hash verification; not published", "verify_failed")
            try:
                os.link(tmp, name, src_dir_fd=cur, dst_dir_fd=cur, follow_symlinks=False)
            except FileExistsError:
                raise PublishError(f"output already exists, not overwriting: {name}", "output_conflict")
            os.fsync(cur)
        except PublishError:
            raise
        except OSError as e:  # ELOOP/ENOTDIR (symlink), ENOENT, EACCES/EROFS, EPERM/ENOTSUP (no hard links), ...
            why = "symlink or non-directory in destination" if e.errno in (errno.ELOOP, errno.ENOTDIR) else e.strerror
            raise PublishError(f"publish failed (failing closed): {why}", "publish_failed")
        finally:
            if made:
                try:
                    os.unlink(tmp, dir_fd=cur)
                except OSError:
                    pass
    finally:
        for fd in fds:
            os.close(fd)
    return str(publish_root.joinpath(*parts, name))
