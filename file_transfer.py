"""Bounded file payloads shared by the browser server and agent-side client."""

import base64
import mimetypes
from pathlib import Path

MAX_FILE_BYTES = 10_000_000


def validate_filename(name: str) -> str:
    if (not name or name in {".", ".."} or len(name.encode("utf-8")) > 255
            or any(c in name for c in "/\\\x00")
            or any(ord(c) < 32 or ord(c) == 127 for c in name)):
        raise ValueError("Invalid file name")
    return name


def decode_file(payload: str) -> bytes:
    if len(payload) > 4 * ((MAX_FILE_BYTES + 2) // 3):
        raise ValueError("File exceeds the 10 MB limit")
    try:
        data = base64.b64decode(payload, validate=True)
    except (ValueError, TypeError):
        raise ValueError("Invalid base64 file data") from None
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("File exceeds the 10 MB limit")
    return data


def read_file(path: Path) -> dict:
    if not path.is_file():
        raise ValueError("Choose an existing regular file")
    with path.open("rb") as source:
        data = source.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("File exceeds the 10 MB limit")
    return {
        "filename": validate_filename(path.name),
        "content_type": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
        "data_base64": base64.b64encode(data).decode("ascii"),
    }


def workspace_path(root: Path, path: str) -> Path:
    """Resolve on the agent, never on the remote browser. Reject escapes."""
    resolved = (root / Path(path).expanduser()).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError("File path must be inside the configured agent workspace")
    return resolved


def write_file(path: Path, data: bytes) -> int:
    # Exclusive creation, no silent overwrites; no partial file on a write error.
    with path.open("xb") as target:
        try:
            target.write(data)
        except BaseException:
            target.close()
            path.unlink(missing_ok=True)
            raise
    return len(data)
