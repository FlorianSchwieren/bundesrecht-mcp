"""Builds the processed data from one raw snapshot.

  <build>/
    index.sqlite        laws, norms and a full-text index, for the server
    laws/<law_id>.md    each law as Markdown, for reading without MCP
    build.json          written by bundesrecht_mcp._core.cli
"""

import logging
import os
from typing import Any

from bundesrecht_mcp._core import law_index
from bundesrecht_mcp._core import snapshot

from bundesrecht_mcp import ingest
from bundesrecht_mcp import parse

logger = logging.getLogger(__name__)

# Raise whenever the same downloads would produce different output.
PROCESSOR_VERSION = '3'

# A build fails, keeping the data in use, when more archives than this fail.
_MAX_FAILED_SHARE = 0.01
_MIN_FAILED_ALLOWED = 5


def process(raw_dir: str, build_dir: str) -> dict[str, Any]:
    """Parses every law archive of a snapshot into a build.

    Returns:
      Counts and the archives that could not be parsed, for build.json.

    Raises:
      RuntimeError: Too many archives failed, so the build would lose laws.
    """
    files = snapshot.load_metadata(raw_dir)['files']
    archives = sorted(output for output in files
                      if output.startswith(f'{ingest.LAWS_FOLDER}/') and
                      output.endswith('/xml.zip'))
    os.makedirs(os.path.join(build_dir, 'laws'))
    writer = law_index.Writer(build_dir)
    problems = []
    norm_count = 0
    for output in archives:
        law_id = output.split('/')[1]
        try:
            parsed = parse.parse_zip(os.path.join(raw_dir, output), law_id)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning('Could not parse %s: %s', output, e)
            problems.append({'law_id': law_id, 'error': str(e)[:300]})
            continue
        entry = files[output]
        writer.add(parsed, entry['sha256'], entry['retrieved_at'])
        _write_markdown(build_dir, parsed, entry['retrieved_at'])
        norm_count += len(parsed.norms)
    writer.close()
    allowed = max(_MIN_FAILED_ALLOWED, int(len(archives) * _MAX_FAILED_SHARE))
    if len(problems) > allowed:
        raise RuntimeError(
            f'{len(problems)} of {len(archives)} archives failed to parse')
    return {
        'laws': len(archives) - len(problems),
        'norms': norm_count,
        'problems': problems,
    }


def _write_markdown(build_dir: str, parsed: law_index.ParsedLaw,
                    retrieved_at: str) -> None:
    info = parsed.info
    lines = [
        f'# {info.abbreviation}: {info.title}', '',
        f'Ausfertigungsdatum: {info.enacted or "unbekannt"}  '
    ]
    if info.amendment_note:
        lines.append(f'Stand: {info.amendment_note}  ')
    lines += [
        f'Quelle: {ingest.law_url(info.law_id)} (abgerufen {retrieved_at})', ''
    ]
    if info.notes:
        lines += [info.notes, '']
    section = None
    for norm in parsed.norms:
        if norm.section and norm.section != section:
            section = norm.section
            lines += [f'## {section}', '']
        heading = f'{norm.label} {norm.title}'.strip()
        lines += [f'### {heading} {{#{norm.key}}}', '']
        if norm.text:
            lines += [norm.text, '']
    path = os.path.join(build_dir, 'laws', f'{info.law_id}.md')
    with open(path, 'w', encoding='utf-8') as markdown_file:
        markdown_file.write('\n'.join(lines))
