"""The MCP server: law tools, status, and resources for German federal law."""

import importlib.resources

from bundesrecht_mcp._core import datadir
from bundesrecht_mcp._core import law
from bundesrecht_mcp._core import law_index
from mcp.server.mcpserver import MCPServer

import bundesrecht_mcp
from bundesrecht_mcp import ingest

NAME = 'bundesrecht'

INSTRUCTIONS = """\
German federal laws and regulations (Bundesrecht) from gesetze-im-internet.de,
the consolidated texts published by the Federal Ministry of Justice. This is an
unofficial copy: only the Bundesgesetzblatt is legally binding.

Find norms with search_law, read them with get_norm, and browse a law's table of
contents with get_law. Cite the citation id of every text you rely on.

as_of returns the text as this server downloaded it on or before a date. Only
the dates of its own snapshots exist, so older versions are unknown; see
list_versions and source_status. The resource bundesrecht://readme describes
the source and its known problems.
"""


def _readme() -> str:
    return importlib.resources.files(bundesrecht_mcp).joinpath(
        'SOURCE.md').read_text(encoding='utf-8')


def build_server(data: datadir.DataDir) -> MCPServer:
    """Returns the MCP server for a data folder."""
    stores = law.StoreProvider(data, law_index.SqliteLawStore)
    server = MCPServer(NAME,
                       instructions=INSTRUCTIONS,
                       version=bundesrecht_mcp.__version__)
    law.register_law_tools(server,
                           server_name=NAME,
                           stores=stores,
                           law_url=ingest.law_url)
    law.register_status_tool(server,
                             lambda: law.law_status(data, ingest.TOC_URL))
    law.register_law_resources(server,
                               server_name=NAME,
                               stores=stores,
                               law_url=ingest.law_url,
                               readme=_readme)
    return server
