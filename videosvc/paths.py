from pathlib import Path, PurePosixPath

VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".m4v", ".ts", ".wmv", ".webm"}


class PathError(ValueError):
    pass


def resolve_dir(roots: dict[str, Path], root_id: str, rel: str) -> Path:
    """Map (root id, relative dir; '' or '.' = root) to a real directory inside the root. No symlink component allowed."""
    root = roots.get(root_id)
    if root is None:
        raise PathError("unknown root_id")
    if "\x00" in rel or "\\" in rel:
        raise PathError("invalid path")
    p = PurePosixPath(rel or ".")
    if p.is_absolute() or ".." in p.parts:
        raise PathError("path must be relative without '..'")
    cur = root
    for part in p.parts:
        cur = cur / part
        if cur.is_symlink():
            raise PathError("symlinked directories are not allowed")
    if not cur.is_dir():
        raise PathError("not a directory")
    return cur


def resolve_source(roots: dict[str, Path], root_id: str, rel: str) -> Path:
    """Map (root id, relative path) to a real file inside that root, or raise PathError."""
    root = roots.get(root_id)
    if root is None:
        raise PathError("unknown root_id")
    if not rel or "\x00" in rel or "\\" in rel:
        raise PathError("invalid path")
    p = PurePosixPath(rel)
    if p.is_absolute() or ".." in p.parts:
        raise PathError("path must be relative without '..'")
    full = (root / p).resolve()  # follows symlinks, so escapes are caught below
    if not full.is_relative_to(root):
        raise PathError("path escapes root")
    if not full.is_file():
        raise PathError("not a regular file")
    if full.suffix.lower() not in VIDEO_EXTS:
        raise PathError("unsupported file type")
    return full
