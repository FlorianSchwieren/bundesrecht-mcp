"""The command line of the server.

  <name>-mcp update     downloads, processes and switches to the new data
  <name>-mcp serve      starts the MCP server, read-only
  <name>-mcp status     prints the snapshots and the build in use
  <name>-mcp ingest     downloads only (for development)
  <name>-mcp process    rebuilds from stored downloads (for development)

update keeps the data in use unless the download is complete and processing
succeeds. It skips processing when nothing changed since the build in use.
"""

import argparse
import dataclasses
import datetime
import hashlib
import json
import logging
import sys
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import MCPServer

from bundesrecht_mcp._core import datadir
from bundesrecht_mcp._core import download
from bundesrecht_mcp._core import snapshot

logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class IngestRequest:
    """What an ingest function receives."""
    raw_dir: str
    previous_raw_dir: str | None
    downloader: download.Downloader
    max_files: int | None
    max_bytes: int | None


@dataclasses.dataclass(frozen=True)
class Source:
    """The parts a server supplies to the shared command line.

    Attributes:
      name: Short name such as 'bundesrecht', used in commands and citations.
      version: The package version, sent in the User-Agent.
      processor_version: Changes whenever process() would produce different
        output from the same downloads, so update rebuilds.
      ingest: Downloads a snapshot and returns Snapshot.summary().
      process: Builds from a raw folder into an output folder and returns
        counts and problems for build.json.
      build_server: Returns the MCP server for a data folder.
    """
    name: str
    version: str
    processor_version: str
    ingest: Callable[[IngestRequest], dict[str, Any]]
    process: Callable[[str, str], dict[str, Any]]
    build_server: Callable[[datadir.DataDir], MCPServer]


def input_fingerprint(raw_dir: str, processor_version: str) -> str:
    """Returns a hash of a snapshot's files and the processing code version."""
    files = snapshot.load_metadata(raw_dir)['files']
    digest = hashlib.sha256(processor_version.encode())
    for output in sorted(files):
        digest.update(f'{output}\0{files[output]["sha256"]}\n'.encode())
    return digest.hexdigest()


def _build(source: Source, data: datadir.DataDir, date: str) -> None:
    raw_dir = data.raw_dir(date)
    with data.new_build(date) as build_dir:
        result = source.process(raw_dir, build_dir)
        datadir.write_build_info(
            build_dir, {
                **result,
                'snapshot_date':
                    date,
                'input_fingerprint':
                    input_fingerprint(raw_dir, source.processor_version),
                'processor_version':
                    source.processor_version,
                'built_at':
                    datetime.datetime.now(datetime.timezone.utc
                                         ).isoformat(timespec='seconds'),
            })


def _ingest(source: Source, data: datadir.DataDir, date: str,
            args: argparse.Namespace) -> dict[str, Any]:
    downloader = download.Downloader(user_agent=args.user_agent or
                                     f'{source.name}-mcp/{source.version}',
                                     host_delay_secs=args.host_delay_secs)
    return source.ingest(
        IngestRequest(raw_dir=data.raw_dir(date),
                      previous_raw_dir=data.previous_raw_dir(date),
                      downloader=downloader,
                      max_files=args.max_files,
                      max_bytes=args.max_bytes))


def _cmd_update(source: Source, data: datadir.DataDir,
                args: argparse.Namespace) -> int:
    date = datadir.today()
    summary = _ingest(source, data, date, args)
    incomplete = summary['problems'] or summary['stopped_at_limit']
    if incomplete and not args.allow_partial:
        logger.error(
            'Download incomplete (%d problems, limit reached: %s); keeping the '
            'data in use. Run update again, or pass --allow-partial.',
            len(summary['problems']), summary['stopped_at_limit'])
        return 1
    current = data.current()
    fingerprint = input_fingerprint(data.raw_dir(date),
                                    source.processor_version)
    if current and data.build_info(current).get(
            'input_fingerprint') == fingerprint:
        logger.info('Nothing changed since the build of %s.', current)
        return 0
    _build(source, data, date)
    data.set_current(date)
    logger.info('Now serving the build of %s.', date)
    return 0


def _cmd_ingest(source: Source, data: datadir.DataDir,
                args: argparse.Namespace) -> int:
    summary = _ingest(source, data, datadir.today(), args)
    print(json.dumps(summary, indent=1, ensure_ascii=False))
    return 1 if summary['problems'] else 0


def _cmd_process(source: Source, data: datadir.DataDir,
                 args: argparse.Namespace) -> int:
    dates = data.raw_dates()
    date = args.date or (dates[-1] if dates else None)
    if date is None or date not in dates:
        logger.error('No raw snapshot for %s. Run ingest first.', date)
        return 1
    _build(source, data, date)
    current = data.current()
    if current is None or date >= current:
        data.set_current(date)
    logger.info('Built %s; serving %s.', date, data.current())
    return 0


def _cmd_status(source: Source, data: datadir.DataDir,
                args: argparse.Namespace) -> int:
    del source, args
    print(
        json.dumps(
            {
                'data_dir': data.root,
                'current': data.current(),
                'builds': data.build_dates(),
                'raw_snapshots': data.raw_dates(),
            },
            indent=1))
    return 0


def _cmd_serve(source: Source, data: datadir.DataDir,
               args: argparse.Namespace) -> int:
    if data.current() is None:
        # Starts anyway, so an agent configured during the first download sees
        # the server and gets "No data yet" from its tools until a build exists.
        logger.warning('No data in %s yet. Run "%s-mcp update".', data.root,
                       source.name)
    server = source.build_server(data)
    if args.transport == 'stdio':
        server.run('stdio')
    else:
        server.run('streamable-http', host=args.host, port=args.port)
    return 0


_COMMANDS = {
    'update': _cmd_update,
    'ingest': _cmd_ingest,
    'process': _cmd_process,
    'status': _cmd_status,
    'serve': _cmd_serve,
}


def main(source: Source, argv: list[str] | None = None) -> int:
    """Runs a command for a server and returns the exit code."""
    parser = argparse.ArgumentParser(prog=f'{source.name}-mcp')
    parser.add_argument('--data-dir',
                        required=True,
                        help='Folder for downloads and processed data.')
    parser.add_argument('-v', '--verbose', action='store_true')
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('update', 'ingest'):
        command = commands.add_parser(name)
        command.add_argument('--max-files',
                             type=int,
                             help='Stop after this many new files.')
        command.add_argument('--max-bytes', type=int)
        command.add_argument('--user-agent')
        command.add_argument('--host-delay-secs', type=float, default=1.0)
        if name == 'update':
            command.add_argument(
                '--allow-partial',
                action='store_true',
                help='Build even if some files failed or a limit was reached.')
    commands.add_parser('process').add_argument('--date')
    commands.add_parser('status')
    serve = commands.add_parser('serve')
    serve.add_argument('--transport',
                       choices=['stdio', 'streamable-http'],
                       default='stdio')
    serve.add_argument('--host', default='127.0.0.1')
    serve.add_argument('--port', type=int, default=8000)
    args = parser.parse_args(argv)
    # stdout carries the MCP protocol in stdio mode, so logs go to stderr.
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        stream=sys.stderr,
                        format='%(asctime)s %(levelname)s %(message)s')
    return _COMMANDS[args.command](source, datadir.DataDir(args.data_dir), args)
