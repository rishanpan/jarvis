"""Backup retention as a pure function, so the ladder can be tested.

A hot copy every fifteen minutes is cheap and means a day of conversation can
never be lost; keeping every one of them for a month is not cheap. The ladder:

* younger than 24 h — keep everything (96 files);
* 24 h to 7 days  — keep the newest copy in each hour (~144 files);
* 7 to 30 days    — keep the newest copy in each day (~23 files);
* older than 30 days — delete.

That is ~263 files worst case instead of ~2,880, without ever leaving a day
without a restore point.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Iterable

STAMP = re.compile(r"jarvis-(\d{8}T\d{6})Z?\.sqlite3(\.zst)?$")

HOUR = 3600.0
DAY = 86400.0

KEEP_EVERYTHING_S = DAY
KEEP_HOURLY_S = 7 * DAY
KEEP_DAILY_S = 30 * DAY


@dataclass(frozen=True)
class BackupFile:
    path: str
    age_s: float
    size: int = 0


def parse_stamp(name: str) -> float | None:
    """Turn `jarvis-20261206T213000Z.sqlite3.zst` into an epoch, or None."""
    match = STAMP.search(name.replace(".sqlite3.zst", ".sqlite3.zst"))
    if not match:
        # allow a bare sqlite3 name too
        match = re.search(r"jarvis-(\d{8}T\d{6})Z?\.sqlite3", name)
        if not match:
            return None
    try:
        return time.mktime(time.strptime(match.group(1), "%Y%m%dT%H%M%S"))
    except ValueError:
        return None


def select_backups_to_delete(files: Iterable[BackupFile], now: float | None = None) -> list[str]:
    """Which backups are beyond the ladder. Newest in each bucket always survives."""
    now = time.time() if now is None else now
    ranked = sorted(files, key=lambda item: item.age_s)  # newest first
    doomed: list[str] = []
    hourly_seen: set[int] = set()
    daily_seen: set[int] = set()

    for item in ranked:
        age = item.age_s
        if age < KEEP_EVERYTHING_S:
            continue
        if age < KEEP_HOURLY_S:
            bucket = int((now - age) // HOUR)
            if bucket in hourly_seen:
                doomed.append(item.path)
            else:
                hourly_seen.add(bucket)
            continue
        if age < KEEP_DAILY_S:
            bucket = int((now - age) // DAY)
            if bucket in daily_seen:
                doomed.append(item.path)
            else:
                daily_seen.add(bucket)
            continue
        doomed.append(item.path)
    return doomed
