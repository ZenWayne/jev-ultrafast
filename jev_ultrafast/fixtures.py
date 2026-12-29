"""Whitelist path validation for controlled UPLOAD_FILE test fixtures."""

from __future__ import annotations

import os
from collections.abc import Collection, Sequence
from pathlib import Path

ALLOWED_FIXTURE_EXTENSIONS: frozenset[str] = frozenset(
    {
        # Images
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".svg",
        ".bmp",
        # Audio
        ".mp3",
        ".wav",
        ".m4a",
        ".aac",
        ".ogg",
        ".flac",
        # Video
        ".mp4",
        ".webm",
        ".mov",
        ".mkv",
    }
)


def default_fixtures_dir(fixtures_dir: str | Path | None = None) -> Path:
    if fixtures_dir is not None:
        return Path(fixtures_dir).expanduser().resolve()
    return Path(os.environ.get("JEV_FIXTURES_DIR", "fixtures")).expanduser().resolve()


def resolve_fixture_path(
    file_path: str | Path,
    *,
    fixtures_dir: str | Path | None = None,
    allowed_extensions: Collection[str] | None = None,
) -> Path:
    """Resolve a fixture file strictly inside fixtures_dir with extension and symlink checks."""
    if not isinstance(file_path, (str, Path)):
        raise ValueError("Fixture file path must be a string or Path")
    raw = str(file_path).strip()
    if not raw or "\x00" in raw:
        raise ValueError("Fixture file path must be a non-empty valid path")

    base = default_fixtures_dir(fixtures_dir)
    candidate = Path(raw)
    if ".." in candidate.parts:
        raise ValueError(f"Path traversal is not allowed in fixture path: {file_path!r}")
    if not candidate.is_absolute():
        candidate = base / candidate

    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Fixture file does not exist: {file_path!r}") from exc

    if not resolved.is_relative_to(base):
        raise ValueError(
            f"Fixture file {file_path!r} resolves outside allowed fixtures directory {base}"
        )
    if not resolved.is_file():
        raise ValueError(f"Fixture path is not a regular file: {file_path!r}")

    allowed = (
        frozenset(ext.lower() for ext in allowed_extensions)
        if allowed_extensions is not None
        else ALLOWED_FIXTURE_EXTENSIONS
    )
    if resolved.suffix.lower() not in allowed:
        raise ValueError(
            f"Fixture file extension {resolved.suffix!r} is not allowed; allowed: {sorted(allowed)}"
        )

    return resolved


def resolve_fixture_paths(
    files: str | Path | Sequence[str | Path],
    *,
    fixtures_dir: str | Path | None = None,
    allowed_extensions: Collection[str] | None = None,
) -> list[Path]:
    """Validate one or more fixture paths for DOM.setFileInputFiles."""
    if isinstance(files, (str, Path)):
        items: Sequence[str | Path] = [files]
    elif isinstance(files, Sequence) and not isinstance(files, (bytes, bytearray)):
        items = files
    else:
        raise ValueError("files must be a path or sequence of paths")

    if not items:
        raise ValueError("At least one fixture file must be specified for UPLOAD_FILE")

    return [
        resolve_fixture_path(item, fixtures_dir=fixtures_dir, allowed_extensions=allowed_extensions)
        for item in items
    ]
