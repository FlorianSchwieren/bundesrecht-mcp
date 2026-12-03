"""Stores one dated, resumable snapshot of a data source.

A snapshot is a folder of unchanged files plus a snapshot.json that records where
each file came from:

  <data_dir>/raw/<YYYY-MM-DD>/
    snapshot.json
    <files as served by the source>

A run that stops can be started again: files already in snapshot.json are
skipped. When the previous snapshot holds a file with an ETag or Last-Modified,
the source is asked whether it changed, and an unchanged file is linked from
the previous snapshot instead of downloaded again.
"""

import datetime
import json
import logging
import os
import shutil
import time
from typing import Any

from bundesrecht_mcp._core import download

logger = logging.getLogger(__name__)

METADATA_FILE = 'snapshot.json'
STATUS_EXISTING = 'existing'
STATUS_LIMIT_REACHED = 'limit_reached'
OK_STATUSES = frozenset(
    [download.STATUS_DOWNLOADED, download.STATUS_NOT_MODIFIED, STATUS_EXISTING])

# snapshot.json lists every file, so it is written at most this often during a
# run rather than after each of many thousand downloads.
_SAVE_INTERVAL_SECS = 10.0


def _now() -> str:
    return datetime.datetime.now(
        datetime.timezone.utc).isoformat(timespec='seconds')


def load_metadata(snapshot_dir: str) -> dict[str, Any]:
    """Returns the snapshot.json of a folder, or an empty record."""
    path = os.path.join(snapshot_dir, METADATA_FILE)
    if not os.path.exists(path):
        return {'files': {}, 'problems': {}, 'stopped_at_limit': False}
    with open(path, encoding='utf-8') as metadata_file:
        return json.load(metadata_file)


class Snapshot:
    """Downloads files into a snapshot folder and records their provenance."""

    def __init__(self,
                 snapshot_dir: str,
                 downloader: download.Downloader,
                 previous_dir: str | None = None,
                 max_bytes: int | None = None,
                 max_files: int | None = None):
        """Creates a Snapshot, loading any earlier progress.

        Args:
          snapshot_dir: Folder to write to.
          downloader: Downloader used for all files.
          previous_dir: An earlier snapshot of the same source, for conditional
            requests. None downloads everything.
          max_bytes: Maximum total size of the snapshot's files.
          max_files: Maximum number of new files in this run.
        """
        os.makedirs(snapshot_dir, exist_ok=True)
        self._snapshot_dir = os.path.realpath(snapshot_dir)
        self._downloader = downloader
        self._previous_dir = previous_dir
        self._previous = load_metadata(previous_dir) if previous_dir else {
            'files': {}
        }
        self._max_bytes = max_bytes
        self._max_files = max_files
        self._new_files = 0
        self._metadata_path = os.path.join(self._snapshot_dir, METADATA_FILE)
        metadata = load_metadata(self._snapshot_dir)
        self._files: dict[str, dict[str, Any]] = metadata['files']
        self._problems: dict[str, dict[str, Any]] = metadata['problems']
        self._stopped_at_limit = False
        self._total_bytes = sum(f['num_bytes'] for f in self._files.values())
        self._last_save = time.monotonic()

    @property
    def snapshot_dir(self) -> str:
        return self._snapshot_dir

    def total_bytes(self) -> int:
        """Returns the total size of the files stored so far."""
        return self._total_bytes

    def limit_reached(self) -> bool:
        """Returns True if this run may not start another download."""
        reached = ((self._max_files is not None and
                    self._new_files >= self._max_files) or
                   (self._max_bytes is not None and
                    self.total_bytes() >= self._max_bytes))
        if reached and not self._stopped_at_limit:
            self._stopped_at_limit = True
        return reached

    def get_output_path(self, output: str) -> str:
        """Returns the absolute path for a file inside the snapshot.

        Raises:
          ValueError: The path would leave the snapshot folder or overwrite the
            metadata. Paths can come from a source's table of contents, so they
            aren't trusted.
        """
        path = os.path.realpath(os.path.join(self._snapshot_dir, output))
        if (not path.startswith(self._snapshot_dir + os.sep) or
                path == self._metadata_path):
            raise ValueError(f'Unsafe output path: {output}')
        return path

    def fetch(self,
              url: str,
              output: str,
              form: dict[str, str] | None = None,
              headers: dict[str, str] | None = None) -> str:
        """Downloads a URL into the snapshot unless it is already there.

        Args:
          url: The URL to download.
          output: Path of the file relative to the snapshot folder.
          form: Parameters sent as a POST form, recorded with the file. Never
            put a key here.
          headers: Extra request headers, such as an API key; not recorded.

        Returns:
          The status: STATUS_EXISTING, STATUS_LIMIT_REACHED or a download status.
        """
        path = self.get_output_path(output)
        if output in self._files and os.path.exists(path):
            return STATUS_EXISTING
        if self.limit_reached():
            return STATUS_LIMIT_REACHED
        remaining = None
        if self._max_bytes is not None:
            remaining = self._max_bytes - self.total_bytes()
        previous = self._get_previous(url, output, form)
        result = self._downloader.download(
            url,
            path,
            max_bytes=remaining,
            etag=previous.get('etag', '') if previous else '',
            last_modified=previous.get('last_modified', '') if previous else '',
            form=form,
            headers=headers)
        if result.status == download.STATUS_NOT_MODIFIED and previous is None:
            result = result._replace(
                status=download.STATUS_FAILED,
                error='Answered 304 Not Modified to an unconditional request')
        if result.status == download.STATUS_NOT_MODIFIED:
            self._link_previous(output, path)
            self._record(output, {**previous, 'retrieved_at': _now()})
        elif result.status == download.STATUS_DOWNLOADED:
            self._new_files += 1
            entry = {
                'url': url,
                'retrieved_at': _now(),
                'num_bytes': result.num_bytes,
                'sha256': result.sha256,
                'content_type': result.content_type,
                'last_modified': result.last_modified,
                'etag': result.etag,
            }
            if form is not None:
                entry['form'] = dict(form)
            self._record(output, entry)
        else:
            logger.warning('%s: %s %s', result.status, url, result.error)
            self._problems[output] = {
                'url': url,
                'status': result.status,
                'error': result.error,
            }
            if form is not None:
                self._problems[output]['form'] = dict(form)
        if time.monotonic() - self._last_save >= _SAVE_INTERVAL_SECS:
            self.save()
        return result.status

    def reuse_previous(self,
                       url: str,
                       output: str,
                       max_age_days: float | None = None,
                       form: dict[str, str] | None = None) -> bool:
        """Takes a file over from the previous snapshot without a request.

        For sources that ignore conditional requests but say elsewhere when a
        file changed, such as a catalogue with update dates. The caller decides
        that the file is unchanged; the record keeps the original retrieved_at
        and adds checked_at.

        Args:
          url: The URL the file was downloaded from; must match the record.
          output: Path of the file relative to the snapshot folder.
          max_age_days: Refuse files downloaded longer ago than this, so a
            source without reliable change signals is fully refreshed now and
            then.
          form: The POST form the file was downloaded with; must match too.

        Returns:
          True if the file is in this snapshot now, False if it must be fetched.
        """
        path = self.get_output_path(output)
        if output in self._files and os.path.exists(path):
            return True
        previous = self._get_previous(url, output, form)
        if previous is None:
            return False
        if max_age_days is not None:
            retrieved = datetime.datetime.fromisoformat(
                previous['retrieved_at'])
            age = datetime.datetime.now(datetime.timezone.utc) - retrieved
            if age > datetime.timedelta(days=max_age_days):
                return False
        self._link_previous(output, path)
        self._record(output, {**previous, 'checked_at': _now()})
        return True

    def discard(self, output: str, problem: str = '') -> None:
        """Removes a file this run stored, such as an error message that an
        API sent with status 200.

        Args:
          output: Path of the file relative to the snapshot folder.
          problem: If given, the file is reported as a problem with this error.
        """
        path = self.get_output_path(output)
        entry = self._files.pop(output, None)
        if entry is not None:
            self._total_bytes -= entry['num_bytes']
        if os.path.exists(path):
            os.remove(path)
        if problem:
            self._problems[output] = {
                'url': entry['url'] if entry else '',
                'status': download.STATUS_FAILED,
                'error': problem,
            }
            if entry and 'form' in entry:
                self._problems[output]['form'] = entry['form']

    def previous_record(self, output: str) -> dict[str, Any] | None:
        """Returns the previous snapshot's record of a file, if it has one."""
        return self._previous['files'].get(output)

    def _get_previous(
            self,
            url: str,
            output: str,
            form: dict[str, str] | None = None) -> dict[str, Any] | None:
        """Returns the previous snapshot's record of a file it still holds,
        if it was downloaded with the same request."""
        previous = self._previous['files'].get(output)
        if (previous is None or previous.get('url') != url or
                previous.get('form')
                != (dict(form) if form is not None else None) or
                self._previous_dir is None or
                not os.path.exists(os.path.join(self._previous_dir, output))):
            return None
        return previous

    def _link_previous(self, output: str, path: str) -> None:
        """Puts the previous snapshot's unchanged file into this snapshot."""
        os.makedirs(os.path.dirname(path), exist_ok=True)
        source = os.path.join(self._previous_dir, output)
        if os.path.exists(path):
            # Left by an interrupted run; os.link would fail and copy instead.
            os.remove(path)
        try:
            os.link(source, path)
        except OSError:
            shutil.copy2(source, path)

    def _record(self, output: str, entry: dict[str, Any]) -> None:
        old = self._files.get(output)
        if old is not None:
            self._total_bytes -= old['num_bytes']
        self._files[output] = entry
        self._total_bytes += entry['num_bytes']
        self._problems.pop(output, None)

    def save(self) -> None:
        """Writes snapshot.json atomically. summary() calls it too."""
        self._last_save = time.monotonic()
        part_path = f'{self._metadata_path}.part'
        with open(part_path, 'w', encoding='utf-8') as part_file:
            json.dump(
                {
                    'files': self._files,
                    'problems': self._problems,
                    'stopped_at_limit': self._stopped_at_limit,
                },
                part_file,
                indent=1,
                ensure_ascii=False,
                sort_keys=True)
        os.replace(part_path, self._metadata_path)

    def summary(self) -> dict[str, Any]:
        """Saves snapshot.json and returns counts for reports.

        Call it when a run ends; during a run the file is only saved every few
        seconds.
        """
        self.save()
        return {
            'files': len(self._files),
            'num_bytes': self.total_bytes(),
            'problems': list(self._problems.values()),
            'stopped_at_limit': self._stopped_at_limit,
        }
