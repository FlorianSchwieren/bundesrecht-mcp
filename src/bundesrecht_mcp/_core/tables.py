"""The tables interface: data model, store protocol and MCP tools.

Every statistics server (Bundesbank, Eurostat, Destatis, ...) implements
TableStore for one build and calls register_table_tools, so agents find, read
and query tables the same way whichever publisher they ask.

A table is in long format: one row per observation, with a column per
dimension (such as geo or unit), a time column, a numeric value and the
source's flag (estimated, provisional, break in series ...). Each dimension
has codes with labels in German and English where the source offers both.

Agents query tables with SQL (DuckDB dialect) over read-only views named like
the tables; see table_index.DuckdbTableStore for what is allowed.
"""

import dataclasses
import re
from collections.abc import Callable
from typing import Annotated, Any, Protocol

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from bundesrecht_mcp._core import builds
from bundesrecht_mcp._core import citation
from bundesrecht_mcp._core import datadir
from bundesrecht_mcp._core import snapshot

MAX_SEARCH_RESULTS = 50
MAX_CODES_PER_PAGE = 500
MAX_ROWS = 1000
CODES_IN_DESCRIPTION = 30
SAMPLE_ROWS = 5

# Column kinds. Every table has exactly one time and one value column.
DIMENSION = 'dimension'
TIME = 'time'
VALUE = 'value'
FLAG = 'flag'
ATTRIBUTE = 'attribute'
KINDS = (DIMENSION, TIME, VALUE, FLAG, ATTRIBUTE)
# Kinds whose codes are listed with labels.
CODED_KINDS = (DIMENSION, ATTRIBUTE, FLAG)

# Data status of a table.
AVAILABLE = 'available'
NOT_DOWNLOADED = 'not_downloaded'

# DuckDB folds unquoted names to lower case and matches them case-insensitively.
_PLAIN_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


@dataclasses.dataclass(frozen=True)
class Column:
    """One column of a table."""
    name: str
    kind: str
    label: str = ''
    label_en: str = ''
    description: str = ''


@dataclasses.dataclass(frozen=True)
class Code:
    """One code of a dimension, such as 'DE' in geo."""
    code: str
    label: str = ''
    label_en: str = ''
    notes: str = ''


@dataclasses.dataclass(frozen=True)
class TableInfo:
    """One table as the source describes it.

    Attributes:
      table_id: The source's identifier, such as 'teina225' or 'BBEX3'.
      title: Title, in German where the source offers it.
      title_en: Title in English, if the source offers it.
      description: Longer description, if any.
      source_url: Where people can see the table at the source.
      updated: When the source last changed the data, as it reports it.
      notes: Anything the agent should know before using the table.
      status: AVAILABLE, or NOT_DOWNLOADED for tables listed in the source's
        catalogue whose data this server doesn't hold.
      row_count: Number of observations.
      time_start: Earliest period, in the source's format.
      time_end: Latest period.
    """
    table_id: str
    title: str
    title_en: str = ''
    description: str = ''
    source_url: str = ''
    updated: str = ''
    notes: str = ''
    status: str = AVAILABLE
    row_count: int = 0
    time_start: str = ''
    time_end: str = ''


@dataclasses.dataclass(frozen=True)
class CodeMatch:
    """A code whose label matches a search, such as one Bundesbank series."""
    column: str
    code: str
    label: str
    label_en: str


@dataclasses.dataclass(frozen=True)
class TableHit:
    """A table that matches a search."""
    table_id: str
    title: str
    title_en: str
    status: str
    matching_codes: list[CodeMatch]


@dataclasses.dataclass(frozen=True)
class QueryResult:
    """Rows from query_sql."""
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool
    tables: list[str]


class QueryError(ValueError):
    """The SQL is not allowed, invalid, or failed; the message says why."""


class TableStore(Protocol):
    """Read access to the tables of one build."""

    def search(self, query: str, limit: int) -> list[TableHit]:
        """Returns the best matching tables, at most limit."""

    def get_table(self, table_id: str) -> TableInfo | None:
        """Returns a table, or None if the build doesn't list it."""

    def columns(self, table_id: str) -> list[Column]:
        """Returns the columns of a table in order."""

    def codes(self, table_id: str, column: str, query: str | None, offset: int,
              limit: int) -> tuple[list[Code], int]:
        """Returns a page of a column's codes and their total number.

        With a query, only codes whose code or label matches it.
        """

    def code_count(self, table_id: str, column: str) -> int:
        """Returns the number of codes of a column."""

    def query(self, sql: str, max_rows: int) -> QueryResult:
        """Runs one read-only SELECT.

        Raises:
          QueryError: The statement is not allowed or failed.
        """

    def fingerprint(self, table_id: str) -> str | None:
        """Returns a hash that changes when the table's data does."""

    def table_count(self) -> int:
        """Returns the number of tables, including those not downloaded."""

    def catalog(self) -> list[tuple[str, str, str, str]]:
        """Returns (table_id, status, title, title_en) per table, by id."""


def sql_name(table_id: str) -> str:
    """Returns how SQL refers to a table: its id, quoted if needed."""
    if _PLAIN_NAME.match(table_id):
        return table_id
    return '"' + table_id.replace('"', '""') + '"'


def table_markdown(info: TableInfo, columns: list[Column],
                   code_count: Callable[[str], int]) -> str:
    """Returns a table's description as Markdown, for files and resources."""
    lines = [f'# {info.table_id}: {info.title}', '']
    if info.title_en and info.title_en != info.title:
        lines += [f'English: {info.title_en}', '']
    if info.description:
        lines += [info.description, '']
    facts = [
        ('Status', info.status),
        ('Observations', str(info.row_count)),
        ('Periods',
         f'{info.time_start} to {info.time_end}' if info.time_start else ''),
        ('Updated at source', info.updated),
        ('Source', info.source_url),
        ('SQL name', sql_name(info.table_id)),
    ]
    lines += [f'- {name}: {value}' for name, value in facts if value]
    if info.notes:
        lines += ['', info.notes]
    lines += [
        '', '| Column | Kind | Label | Codes |', '| --- | --- | --- | --- |'
    ]
    for column in columns:
        label = column.label or column.label_en
        if column.label_en and column.label_en != column.label:
            label = f'{label} ({column.label_en})'
        count = code_count(column.name) if column.kind in CODED_KINDS else ''
        lines.append(f'| {column.name} | {column.kind} | {label} | {count} |')
    return '\n'.join(lines) + '\n'


AsOf = Annotated[
    str | None,
    Field(description=(
        'Date as YYYY-MM-DD. Uses the data as this server knew it on that '
        'date, from the newest snapshot on or before it. Omit for the latest.'
    ))]
TableId = Annotated[
    str,
    Field(description='Table ID from find_tables or the table catalog.')]


def _to_json(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def register_table_tools(server: MCPServer, *, server_name: str,
                         stores: builds.StoreProvider,
                         table_url: Callable[[str], str]) -> None:
    """Adds the standard table tools to a server.

    Args:
      server: The MCP server.
      server_name: Name used in citations, such as 'eurostat'.
      stores: Opens the TableStore for a request's date.
      table_url: Returns the public source URL of a table.
    """

    def cite(table_id: str, date: str) -> dict[str, str]:
        return citation.make(server_name, table_id, date, table_url(table_id))

    def require_table(store: TableStore, table_id: str, date: str) -> TableInfo:
        info = store.get_table(table_id)
        if info is None:
            raise ToolError(f'No table {table_id!r} in the snapshot of {date}. '
                            'Use find_tables to find table IDs.')
        return info

    @server.tool(annotations=builds.READ_ONLY)
    def find_tables(
        query: Annotated[str, Field(description='Words to search for.')],
        limit: Annotated[int, Field(ge=1, le=MAX_SEARCH_RESULTS)] = 10,
        as_of: AsOf = None,
    ) -> dict[str, Any]:
        """Searches table titles, descriptions and the labels of their codes.

        Every word must occur, and words match their beginnings, so German
        compounds match only from their start: 'Staatsverschuldung' doesn't
        find 'Bruttoverschuldung des Staates'. Try parts ('Schulden Staat') or
        English, which most sources offer too. Results list codes whose labels
        match, such as single series or regions; use them in WHERE clauses of
        query_sql. Use describe_table before querying.
        """
        date, store = stores.get(as_of)
        hits = store.search(query, limit)
        return {
            'as_of':
                date,
            'results': [{
                **dataclasses.asdict(hit), 'sql_name': sql_name(hit.table_id),
                'citation': cite(hit.table_id, date)
            } for hit in hits],
        }

    @server.tool(annotations=builds.READ_ONLY)
    def describe_table(table_id: TableId, as_of: AsOf = None) -> dict[str, Any]:
        """Returns a table's description, columns, first codes and sample rows.

        Call it before writing SQL: it gives the column names, what they mean
        and which codes exist. list_codes pages through long code lists.
        """
        date, store = stores.get(as_of)
        info = require_table(store, table_id, date)
        columns = []
        for column in store.columns(table_id):
            entry = dataclasses.asdict(column)
            if column.kind in CODED_KINDS:
                codes, total = store.codes(table_id, column.name, None, 0,
                                           CODES_IN_DESCRIPTION)
                entry['code_count'] = total
                entry['codes'] = [dataclasses.asdict(code) for code in codes]
            columns.append(entry)
        result = {
            'as_of': date,
            'table': dataclasses.asdict(info),
            'sql_name': sql_name(table_id),
            'columns': columns,
            'citation': cite(table_id, date),
        }
        if info.status == AVAILABLE:
            sample = store.query(
                f'SELECT * FROM {sql_name(table_id)} LIMIT '
                f'{SAMPLE_ROWS}', SAMPLE_ROWS)
            result['sample_rows'] = {
                'columns': sample.columns,
                'rows': [[_to_json(v) for v in row] for row in sample.rows],
            }
        return result

    @server.tool(annotations=builds.READ_ONLY)
    def list_codes(
        table_id: TableId,
        column: Annotated[str, Field(description='Column name.')],
        query: Annotated[
            str | None,
            Field(description='Only codes whose code or label contains these '
                  'words. Omit for all.')] = None,
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=MAX_CODES_PER_PAGE)] = 100,
        as_of: AsOf = None,
    ) -> dict[str, Any]:
        """Returns the codes of one column with their labels, page by page."""
        date, store = stores.get(as_of)
        require_table(store, table_id, date)
        names = [c.name for c in store.columns(table_id)]
        if column not in names:
            raise ToolError(f'No column {column!r} in {table_id!r}. '
                            f'Columns: {", ".join(names)}')
        codes, total = store.codes(table_id, column, query, offset, limit)
        return {
            'as_of': date,
            'table_id': table_id,
            'column': column,
            'codes': [dataclasses.asdict(code) for code in codes],
            'total_codes': total,
            'next_offset': offset + limit if offset + limit < total else None,
        }

    @server.tool(annotations=builds.READ_ONLY)
    def query_sql(
        sql: Annotated[
            str,
            Field(description=(
                'One SELECT statement in the DuckDB dialect. Tables are views '
                'named by their sql_name; describe_table gives the columns.'))],
        max_rows: Annotated[int, Field(ge=1, le=MAX_ROWS)] = 200,
        as_of: AsOf = None,
    ) -> dict[str, Any]:
        """Runs a read-only SQL query over the tables and returns the rows.

        Aggregate or filter in SQL rather than reading whole tables: results
        stop at max_rows. Values are numbers in the unit given by the unit
        column or the table description; check the flag column for estimates
        and breaks in series. Cite the citations returned.
        """
        date, store = stores.get(as_of)
        try:
            result = store.query(sql, max_rows)
        except QueryError as e:
            raise ToolError(str(e)) from e
        return {
            'as_of': date,
            'columns': result.columns,
            'rows': [[_to_json(v) for v in row] for row in result.rows],
            'truncated': result.truncated,
            'citations': [cite(t, date) for t in result.tables],
        }

    @server.tool(annotations=builds.READ_ONLY)
    def list_versions(table_id: TableId) -> dict[str, Any]:
        """Lists the snapshot dates on which a table's data changed.

        Pass a date to as_of in the other tools to use that version. Only
        changes between snapshots taken by this server are known.
        """
        versions = []
        last = None
        for date, store in stores.all():
            fingerprint = store.fingerprint(table_id)
            if fingerprint is not None and fingerprint != last:
                versions.append({'as_of': date, 'fingerprint': fingerprint})
            last = fingerprint
        if not versions:
            raise ToolError(f'No table {table_id!r} in any snapshot.')
        return {'table_id': table_id, 'versions': versions}


def table_status(data: datadir.DataDir, source: str) -> dict[str, Any]:
    """Returns the content of a table server's source_status tool."""
    current = data.current()
    build_list = []
    for date in data.build_dates():
        info = data.build_info(date)
        build_list.append({
            'as_of': date,
            'tables': info.get('tables'),
            'tables_not_downloaded': info.get('tables_not_downloaded'),
            'observations': info.get('observations'),
            'process_problems': len(info.get('problems', [])),
        })
    download_problems = []
    if current:
        download_problems = list(
            snapshot.load_metadata(data.raw_dir(current))['problems'].values())
    return {
        'source':
            source,
        'current':
            current,
        'builds':
            build_list,
        'download_problems':
            download_problems[:20],
        'download_problem_count':
            len(download_problems),
        'note': ('Snapshots are this server\'s own downloads. Earlier versions '
                 'of a table are unknown unless a snapshot captured them.'),
    }


def register_table_resources(server: MCPServer, *, server_name: str,
                             stores: builds.StoreProvider,
                             table_url: Callable[[str], str],
                             readme: Callable[[], str]) -> None:
    """Adds the standard resources of a table server.

      <server_name>://readme                the source's README
      <server_name>://tables                catalog of the latest build (TSV)
      table://<server_name>/{table_id}      one table's description (Markdown)
    """

    @server.resource(f'{server_name}://readme',
                     mime_type='text/markdown',
                     description='The source, its definitions and known gaps.')
    def source_readme() -> str:
        return readme()

    @server.resource(f'{server_name}://tables',
                     mime_type='text/tab-separated-values',
                     description='Every table in the latest snapshot: '
                     'table_id, status, title and English title.')
    def catalog() -> str:
        _, current = stores.get(None)
        rows = ['table_id\tstatus\ttitle\ttitle_en']
        rows += [
            '\t'.join(f.replace('\t', ' ')
                      for f in row)
            for row in current.catalog()
        ]
        return '\n'.join(rows) + '\n'

    @server.resource(f'table://{server_name}/{{table_id}}',
                     mime_type='text/markdown',
                     description='One table of the latest snapshot: columns, '
                     'units and definitions.')
    def table(table_id: str) -> str:
        date, current = stores.get(None)
        info = current.get_table(table_id)
        if info is None:
            raise ResourceError(f'No table {table_id!r}.')
        cite = citation.make(server_name, table_id, date, table_url(table_id))
        text = table_markdown(info, current.columns(table_id),
                              lambda c: current.code_count(table_id, c))
        return text + f'\nZitat: {cite["id"]} ({cite["source_url"]})\n'
