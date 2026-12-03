"""Downloads the table of contents and every law archive of gesetze-im-internet.de.

  <raw>/gii-toc.xml              the list of all laws
  <raw>/laws/<law_id>/xml.zip   one archive per law
"""

import logging
import posixpath
import urllib.parse
from typing import Any

from defusedxml import ElementTree as SafeET
from bundesrecht_mcp._core import cli
from bundesrecht_mcp._core import snapshot

logger = logging.getLogger(__name__)

HOST = 'www.gesetze-im-internet.de'
TOC_URL = f'https://{HOST}/gii-toc.xml'
TOC_OUTPUT = 'gii-toc.xml'
LAWS_FOLDER = 'laws'


def law_url(law_id: str) -> str:
    """Returns the public page of a law."""
    return f'https://{HOST}/{law_id}/'


def parse_toc(xml_text: str) -> list[str]:
    """Returns the archive links in the table of contents."""
    root = SafeET.fromstring(xml_text)
    return [
        link.text.strip() for link in root.iter('link') if link.text is not None
    ]


def to_download(link: str) -> tuple[str, str]:
    """Returns the https URL and the output path for an archive link.

    Raises:
      ValueError: The link points to another host or has an unexpected path.
    """
    parts = urllib.parse.urlsplit(link)
    segments = parts.path.strip('/').split('/')
    if parts.hostname != HOST:
        raise ValueError(f'Unexpected host in link: {link}')
    if (len(segments) != 2 or segments[1] != 'xml.zip' or
            segments[0] in ('', '.', '..')):
        raise ValueError(f'Unexpected path in link: {link}')
    url = urllib.parse.urlunsplit(('https', HOST, parts.path, '', ''))
    return url, posixpath.join(LAWS_FOLDER, segments[0], 'xml.zip')


def ingest(request: cli.IngestRequest) -> dict[str, Any]:
    """Downloads a snapshot and returns its summary."""
    snap = snapshot.Snapshot(request.raw_dir,
                             request.downloader,
                             previous_dir=request.previous_raw_dir,
                             max_bytes=request.max_bytes,
                             max_files=request.max_files)
    if snap.fetch(TOC_URL, TOC_OUTPUT) not in snapshot.OK_STATUSES:
        raise RuntimeError(f'Could not download {TOC_URL}')
    with open(snap.get_output_path(TOC_OUTPUT), encoding='utf-8') as toc_file:
        links = parse_toc(toc_file.read())
    logger.info('The table of contents lists %d laws', len(links))
    rejected = []
    for link in links:
        try:
            url, output = to_download(link)
        except ValueError as e:
            rejected.append({
                'url': link,
                'status': 'rejected',
                'error': str(e)
            })
            continue
        if snap.fetch(url, output) == snapshot.STATUS_LIMIT_REACHED:
            break
    summary = snap.summary()
    summary['problems'] += rejected
    summary['listed_laws'] = len(links)
    return summary
