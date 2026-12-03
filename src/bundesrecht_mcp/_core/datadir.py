"""The data folder shared by ingest, process and serve.

  <data_dir>/
    raw/<YYYY-MM-DD>/           unchanged downloads, one snapshot per day
    processed/<YYYY-MM-DD>/     data built from the raw snapshot of that day
      build.json                what the build was made from
    CURRENT                     the date of the build that serve uses

A build is written to a temporary folder and renamed when complete, and CURRENT
changes only after that, so a running server never sees half-written data.

Dates are knowledge dates: a build dated 2026-12-03 holds what the source
published when it was downloaded that day. Asking for data as of a date returns
the newest build on or before it.
"""

import contextlib
import datetime
import json
import os
import re
import shutil
from typing import Any, Iterator

BUILD_FILE = 'build.json'
_CURRENT_FILE = 'CURRENT'
_DATE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


class NoDataError(LookupError):
    """No build exists for the requested date."""


def today() -> str:
    """Returns the current UTC date as YYYY-MM-DD."""
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d')


def check_date(date: str) -> str:
    """Returns the date if it is a valid YYYY-MM-DD string.

    Raises:
      ValueError: The date is malformed or doesn't exist.
    """
    if not isinstance(date, str) or not _DATE.match(date):
        raise ValueError(f'Expected a date as YYYY-MM-DD, got {date!r}')
    datetime.date.fromisoformat(date)
    return date


class DataDir:
    """Paths and versions inside one data folder."""

    def __init__(self, root: str):
        self.root = os.path.abspath(root)

    def raw_dir(self, date: str) -> str:
        return os.path.join(self.root, 'raw', check_date(date))

    def build_dir(self, date: str) -> str:
        return os.path.join(self.root, 'processed', check_date(date))

    def raw_dates(self) -> list[str]:
        """Returns the dates of all raw snapshots, oldest first."""
        return self._dates(os.path.join(self.root, 'raw'))

    def build_dates(self) -> list[str]:
        """Returns the dates of all complete builds, oldest first."""
        folder = os.path.join(self.root, 'processed')
        return [
            date for date in self._dates(folder)
            if os.path.exists(os.path.join(folder, date, BUILD_FILE))
        ]

    @staticmethod
    def _dates(folder: str) -> list[str]:
        if not os.path.isdir(folder):
            return []
        return sorted(name for name in os.listdir(folder) if _DATE.match(name))

    def previous_raw_dir(self, date: str) -> str | None:
        """Returns the newest raw snapshot before a date, if any."""
        earlier = [d for d in self.raw_dates() if d < check_date(date)]
        return self.raw_dir(earlier[-1]) if earlier else None

    def build_info(self, date: str) -> dict[str, Any]:
        """Returns the build.json of a build."""
        with open(os.path.join(self.build_dir(date), BUILD_FILE),
                  encoding='utf-8') as build_file:
            return json.load(build_file)

    def current(self) -> str | None:
        """Returns the date of the build in use, or None before the first."""
        path = os.path.join(self.root, _CURRENT_FILE)
        if not os.path.exists(path):
            return None
        with open(path, encoding='utf-8') as current_file:
            date = current_file.read().strip()
        return date if date in self.build_dates() else None

    def set_current(self, date: str) -> None:
        """Makes a complete build the one in use, atomically."""
        if date not in self.build_dates():
            raise NoDataError(f'No complete build for {date}')
        path = os.path.join(self.root, _CURRENT_FILE)
        with open(f'{path}.part', 'w', encoding='utf-8') as current_file:
            current_file.write(date + '\n')
        os.replace(f'{path}.part', path)

    def resolve(self, as_of: str | None = None) -> str:
        """Returns the build date to use for a request.

        Args:
          as_of: None for the build in use, or a date to get the newest build
            on or before it, never one published later.

        Raises:
          NoDataError: No build exists on or before the date.
          ValueError: as_of is not a valid date.
        """
        current = self.current()
        if as_of is None:
            if current is None:
                raise NoDataError(
                    'No data yet: the first download may still be running. '
                    'Check again later, or run update.')
            return current
        check_date(as_of)
        # Builds newer than CURRENT may be broken or under review.
        candidates = [
            d for d in self.build_dates()
            if d <= as_of and (current is None or d <= current)
        ]
        if not candidates:
            dates = self.build_dates()
            earliest = f' The earliest is {dates[0]}.' if dates else ''
            raise NoDataError(f'No data on or before {as_of}.{earliest}')
        return candidates[-1]

    @contextlib.contextmanager
    def new_build(self, date: str) -> Iterator[str]:
        """Yields a temporary folder that becomes the build for a date.

        The folder replaces any earlier build of the same date only when the
        block finishes without an exception. On an exception it is deleted.
        """
        final = self.build_dir(date)
        parent = os.path.dirname(final)
        os.makedirs(parent, exist_ok=True)
        temp = os.path.join(parent, f'.{date}.{os.getpid()}.tmp')
        shutil.rmtree(temp, ignore_errors=True)
        os.makedirs(temp)
        try:
            yield temp
        except BaseException:
            shutil.rmtree(temp, ignore_errors=True)
            raise
        if not os.path.exists(os.path.join(temp, BUILD_FILE)):
            shutil.rmtree(temp, ignore_errors=True)
            raise RuntimeError(f'The build for {date} wrote no {BUILD_FILE}')
        old = None
        if os.path.exists(final):
            old = os.path.join(parent, f'.{date}.{os.getpid()}.old')
            os.replace(final, old)
        os.replace(temp, final)
        if old:
            shutil.rmtree(old, ignore_errors=True)


def write_build_info(build_dir: str, info: dict[str, Any]) -> None:
    """Writes build.json, the marker of a complete build."""
    with open(os.path.join(build_dir, BUILD_FILE), 'w',
              encoding='utf-8') as build_file:
        json.dump(info,
                  build_file,
                  indent=1,
                  ensure_ascii=False,
                  sort_keys=True)
