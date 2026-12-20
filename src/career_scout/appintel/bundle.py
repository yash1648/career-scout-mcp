"""Safe application-document bundle export.

Guarantees:

* flat, whitelisted filenames (no traversal, no absolute paths, no leading dot);
* symlink targets are refused rather than followed;
* atomic writes with private permissions;
* explicit overwrite behaviour;
* bounded total output;
* CSV cells are escaped so a job description cannot inject a spreadsheet formula;
* ZIP entries use the same sanitised names and fixed metadata.
"""

from __future__ import annotations

import csv
import io
import os
import re
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

MAX_TOTAL_BYTES = 5 * 1024 * 1024
MAX_FILES = 40
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


class BundleError(Exception):
    """A refused or failed export with a stable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass
class BundleResult:
    output_dir: str
    files: list[str]
    zip_path: str | None
    total_bytes: int

    def to_dict(self) -> dict[str, object]:
        return {
            "output_dir": self.output_dir,
            "files": list(self.files),
            "zip_path": self.zip_path,
            "total_bytes": self.total_bytes,
        }


def safe_filename(name: str) -> str:
    """Validate a flat filename; raise instead of silently rewriting it."""
    if name != Path(name).name or ".." in name or "\\" in name:
        raise BundleError("UNSAFE_FILENAME", f"Refusing unsafe filename {name!r}.")
    if not _SAFE_NAME.fullmatch(name):
        raise BundleError("UNSAFE_FILENAME", f"Refusing unsafe filename {name!r}.")
    return name


def csv_safe(value: object) -> str:
    """Neutralise spreadsheet formula injection while keeping the value readable."""
    text = "" if value is None else str(value)
    if text.startswith(_FORMULA_PREFIXES):
        return "'" + text
    return text


def csv_text(rows: list[dict[str, object]], fieldnames: list[str]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: csv_safe(row.get(key, "")) for key in fieldnames})
    return buffer.getvalue()


def _ensure_dir(output_dir: Path) -> None:
    if output_dir.exists() and not output_dir.is_dir():
        raise BundleError("NOT_A_DIRECTORY", "The bundle target is not a directory.")
    if output_dir.is_symlink():
        raise BundleError("SYMLINK_REFUSED", "The bundle directory is a symlink.")
    output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(output_dir, 0o700)
    except OSError:
        pass


def _check_target(path: Path, *, overwrite: bool) -> None:
    if path.is_symlink():
        raise BundleError(
            "SYMLINK_REFUSED", f"Refusing to write through symlink {path.name!r}."
        )
    if path.exists() and not overwrite:
        raise BundleError(
            "EXISTS", f"{path.name!r} already exists; pass overwrite to replace it."
        )


def _write_bytes_atomic(path: Path, data: bytes, *, overwrite: bool) -> None:
    _check_target(path, overwrite=overwrite)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".bundle-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _zip_bytes(entries: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(entries):
            info = zipfile.ZipInfo(safe_filename(name), date_time=(1980, 1, 1, 0, 0, 0))
            info.external_attr = 0o600 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, entries[name].encode("utf-8"))
    return buffer.getvalue()


def export_bundle(
    output_dir: str | Path,
    entries: dict[str, str],
    *,
    overwrite: bool = False,
    write_zip: bool = True,
    zip_name: str = "application-bundle.zip",
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> BundleResult:
    """Write a bounded set of application documents and an optional ZIP copy."""
    if not entries:
        raise BundleError("EMPTY_BUNDLE", "No documents were supplied.")
    if len(entries) > MAX_FILES:
        raise BundleError("TOO_MANY_FILES", "The bundle has too many documents.")
    validated: dict[str, str] = {}
    total = 0
    for name, content in entries.items():
        safe = safe_filename(name)
        encoded = content if isinstance(content, str) else str(content)
        total += len(encoded.encode("utf-8"))
        validated[safe] = encoded
    if total > max_total_bytes:
        raise BundleError(
            "TOO_LARGE", f"The bundle exceeds the {max_total_bytes} byte limit."
        )
    if write_zip:
        safe_filename(zip_name)

    root = Path(output_dir).expanduser()
    _ensure_dir(root)
    root = root.resolve()

    for name in validated:
        _check_target(root / name, overwrite=overwrite)
    if write_zip:
        _check_target(root / zip_name, overwrite=overwrite)

    for name, content in validated.items():
        _write_bytes_atomic(root / name, content.encode("utf-8"), overwrite=overwrite)
    zip_path: Path | None = None
    if write_zip:
        zip_path = root / zip_name
        _write_bytes_atomic(zip_path, _zip_bytes(validated), overwrite=overwrite)
    return BundleResult(
        output_dir=str(root),
        files=sorted(validated),
        zip_path=str(zip_path) if zip_path else None,
        total_bytes=total,
    )
