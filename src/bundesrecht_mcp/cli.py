"""Command line: bundesrecht-mcp update | serve | status | ingest | process."""

import sys

from bundesrecht_mcp._core import cli

import bundesrecht_mcp
from bundesrecht_mcp import ingest
from bundesrecht_mcp import process
from bundesrecht_mcp import server

SOURCE = cli.Source(name=server.NAME,
                    version=bundesrecht_mcp.__version__,
                    processor_version=process.PROCESSOR_VERSION,
                    ingest=ingest.ingest,
                    process=process.process,
                    build_server=server.build_server)


def main() -> None:
    sys.exit(cli.main(SOURCE))


if __name__ == '__main__':
    main()
