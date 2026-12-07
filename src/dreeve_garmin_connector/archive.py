"""Turning a Garmin `ORIGINAL` download into the files that belong in the watch folder.

Garmin hands back a zip, not a FIT file. Almost always it holds exactly one `.fit`, but it can hold
several, a `.tcx` or `.gpx` instead, none at all, or entries with names we have no business
trusting — so nothing from inside the archive is ever used as a path.
"""

import logging
import zipfile
from dataclasses import dataclass
from io import BytesIO

ACTIVITY_FILE_SUFFIXES = (".fit", ".tcx", ".gpx")

logger = logging.getLogger(__name__)


class InvalidArchive(Exception):
    """The bytes are not a readable zip. A truncated download looks exactly like this, so it is worth retrying."""


@dataclass(frozen=True)
class ActivityFile:
    name: str
    contents: bytes


def extract_activity_files(archive: bytes, activity_id: str) -> tuple[ActivityFile, ...]:
    """Every `.fit` in the archive, else every `.tcx`, else every `.gpx`, named after the activity.

    An archive without any of them comes back empty.
    """
    try:
        with zipfile.ZipFile(BytesIO(archive)) as bundle:
            suffix, entries = _preferred_entries(bundle)
            contents = [bundle.read(info) for info in entries]
    except (zipfile.BadZipFile, OSError, EOFError, RuntimeError) as exception:
        raise InvalidArchive(f"The archive for activity {activity_id} could not be read: {exception}.") from exception

    if not contents:
        logger.debug("Archive for activity %s holds no .fit, .tcx or .gpx file", activity_id)

    # Named after the activity rather than after the entry: the activity id is the one name that is
    # guaranteed unique, predictable and free of anything resembling a path.
    return tuple(
        ActivityFile(name=_file_name(activity_id, suffix, index, len(contents)), contents=payload)
        for index, payload in enumerate(contents)
    )


def _preferred_entries(bundle: zipfile.ZipFile) -> tuple[str, list[zipfile.ZipInfo]]:
    for suffix in ACTIVITY_FILE_SUFFIXES:
        entries = sorted((info for info in bundle.infolist() if _has_suffix(info, suffix)), key=_basename)
        if entries:
            return suffix, entries

    return ACTIVITY_FILE_SUFFIXES[0], []


def _has_suffix(info: zipfile.ZipInfo, suffix: str) -> bool:
    return not info.is_dir() and _basename(info).lower().endswith(suffix)


def _basename(info: zipfile.ZipInfo) -> str:
    """Only ever the last segment: an entry called `../../etc/passwd.fit` must not be able to point anywhere."""
    return info.filename.replace("\\", "/").rsplit("/", 1)[-1]


def _file_name(activity_id: str, suffix: str, index: int, total: int) -> str:
    if total == 1:
        return f"{activity_id}{suffix}"

    return f"{activity_id}_{index + 1}{suffix}"
