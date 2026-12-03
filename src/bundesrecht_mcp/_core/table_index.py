"""Builds and reads a table build: Parquet files, a catalogue, and SQL access.

  <build>/
    catalog.sqlite          tables, columns, codes and the full-text index
    tables/<file>.parquet   one table in long format
    tables/<file>.md        its description, for agents without MCP

Every table server writes its build with TableWriter and serves it with
DuckdbTableStore, so search and SQL behave the same for every publisher.

TableWriter converts with DuckDB: a server passes a SELECT that reads its raw
files (CSV, TSV, gzip ...) and returns the table's columns, and DuckDB writes
the Parquet file without the rows passing through Python.

DuckdbTableStore answers query_sql. Agents write the SQL, so it is treated as
untrusted: only one SELECT statement is accepted, as DuckDB's own
parser classifies it; DuckDB may read only the build's tables folder, cannot
load extensions or reach the network, and its configuration is locked; queries
stop after a timeout and within a memory limit.
"""

import csv
import hashlib
import dataclasses
import json
import math
import os
import re
import shutil
import sqlite3
import tempfile
import threading
from collections.abc import Iterable, Sequence
from typing import Any

import duckdb

from bundesrecht_mcp._core import law_index
from bundesrecht_mcp._core import tables

CATALOG_FILE = 'catalog.sqlite'
TABLES_FOLDER = 'tables'
MATCHING_CODES_PER_TABLE = 5
DEFAULT_QUERY_TIMEOUT_SECS = 30.0
DEFAULT_QUERY_MEMORY = '1GB'
DEFAULT_QUERY_THREADS = 2

_SAFE_FILE = re.compile(r'^[A-Za-z0-9_.-]+$')
_ALLOWED_STATEMENTS = frozenset(['SELECT'])

_SCHEMA = """
CREATE TABLE tables (
  tkey INTEGER PRIMARY KEY,
  table_id TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL,
  title_en TEXT NOT NULL,
  description TEXT NOT NULL,
  source_url TEXT NOT NULL,
  updated TEXT NOT NULL,
  notes TEXT NOT NULL,
  status TEXT NOT NULL,
  row_count INTEGER NOT NULL,
  time_start TEXT NOT NULL,
  time_end TEXT NOT NULL,
  file TEXT NOT NULL,
  fingerprint TEXT NOT NULL
);
CREATE TABLE columns (
  tkey INTEGER NOT NULL REFERENCES tables(tkey),
  position INTEGER NOT NULL,
  name TEXT NOT NULL,
  kind TEXT NOT NULL,
  label TEXT NOT NULL,
  label_en TEXT NOT NULL,
  description TEXT NOT NULL,
  code_count INTEGER NOT NULL,
  PRIMARY KEY (tkey, name)
);
CREATE TABLE codes (
  tkey INTEGER NOT NULL,
  ttoken TEXT NOT NULL,
  column_name TEXT NOT NULL,
  position INTEGER NOT NULL,
  code TEXT NOT NULL,
  label TEXT NOT NULL,
  label_en TEXT NOT NULL,
  notes TEXT NOT NULL
);
CREATE INDEX codes_by_column ON codes (tkey, column_name, position);
-- ttoken ('t<tkey>') is a single token, so a search can be limited to one
-- table inside the full-text index.
CREATE VIRTUAL TABLE codes_fts USING fts5(
  ttoken, code, label, label_en,
  content = 'codes', content_rowid = 'rowid',
  tokenize = 'unicode61 remove_diacritics 2'
);
CREATE VIRTUAL TABLE tables_fts USING fts5(
  table_id, title, title_en, description, code_labels,
  tokenize = 'unicode61 remove_diacritics 2'
);
"""


def _sql_string(text: str) -> str:
    """Returns text as an SQL string literal."""
    return "'" + text.replace("'", "''") + "'"


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _file_name(table_id: str, tkey: int) -> str:
    return table_id if _SAFE_FILE.match(
        table_id) and not table_id.startswith('.') else f'table-{tkey}'


class TableWriter:
    """Writes the tables and catalogue of a new build."""

    def __init__(self,
                 build_dir: str,
                 memory_limit: str = '2GB',
                 threads: int | None = None):
        """Creates a TableWriter.

        Args:
          build_dir: The new build's folder.
          memory_limit: DuckDB's memory limit while converting; it spills to
            a temporary folder inside the build beyond that.
          threads: DuckDB threads; None for one per core.
        """
        self._build_dir = build_dir
        self._tables_dir = os.path.join(build_dir, TABLES_FOLDER)
        os.makedirs(self._tables_dir, exist_ok=True)
        self._db = sqlite3.connect(os.path.join(build_dir, CATALOG_FILE))
        self._db.executescript(_SCHEMA)
        self._temp_dir = tempfile.mkdtemp(prefix='.duckdb-', dir=build_dir)
        config: dict[str, Any] = {
            'memory_limit': memory_limit,
            'temp_directory': self._temp_dir,
            'autoinstall_known_extensions': False,
            'autoload_known_extensions': False,
        }
        if threads:
            config['threads'] = threads
        self._duck = duckdb.connect(':memory:', config=config)
        self._next_key = 1
        self.observations = 0

    def add_table(
        self,
        info: tables.TableInfo,
        columns: Sequence[tables.Column],
        codes: dict[str, Iterable[tables.Code]],
        select_sql: str,
        fingerprint: str,
        lookups: dict[str, tuple[Sequence[str], Iterable[Sequence[str]]]] |
        None = None,
    ) -> tables.TableInfo:
        """Converts one table to Parquet and adds it to the catalogue.

        Args:
          info: The table; row_count and the time range are filled in here.
          columns: The columns in order: exactly one TIME and one VALUE column.
          codes: Labels per column; codes that occur in the data but have no
            label are listed without one, labels for codes that don't occur
            are dropped.
          select_sql: A DuckDB SELECT that returns at least the named columns.
          fingerprint: Changes whenever the table's data does, such as a hash
            of its raw files.
          lookups: Small tables the SELECT joins, by name: column names and
            rows of strings.

        Returns:
          The info as stored.

        Raises:
          ValueError: The columns are malformed.
          duckdb.Error: The conversion failed.
        """
        _check_columns(columns)
        tkey = self._new_key()
        file = _file_name(info.table_id, tkey)
        path = os.path.join(self._tables_dir, file + '.parquet')
        for name, (names, rows) in (lookups or {}).items():
            self._load_lookup(name, names, rows)
        outer = ', '.join(
            f'CAST({_quote(c.name)} AS DOUBLE) AS {_quote(c.name)}' if c.kind ==
            tables.
            VALUE else f'CAST({_quote(c.name)} AS VARCHAR) AS {_quote(c.name)}'
            for c in columns)
        self._duck.execute(f'COPY (SELECT {outer} FROM ({select_sql})) '
                           f'TO {_sql_string(path)} '
                           '(FORMAT parquet, COMPRESSION zstd)')
        for name in lookups or {}:
            self._duck.execute(f'DROP TABLE {_quote(name)}')
        source = f'read_parquet({_sql_string(path)})'
        time_column = next(c.name for c in columns if c.kind == tables.TIME)
        count, start, end = self._duck.execute(
            f'SELECT count(*), min({_quote(time_column)}), '
            f'max({_quote(time_column)}) FROM {source}').fetchone()
        info = dataclasses.replace(info,
                                   status=tables.AVAILABLE,
                                   row_count=count,
                                   time_start=start or '',
                                   time_end=end or '')
        present = {}
        for column in columns:
            if column.kind in tables.CODED_KINDS:
                present[column.name] = [
                    row[0] for row in self._duck.execute(
                        f'SELECT DISTINCT {_quote(column.name)} FROM {source} '
                        f'WHERE {_quote(column.name)} IS NOT NULL').fetchall()
                ]
        self._insert(tkey, info, file, fingerprint, columns, codes, present)
        self.observations += count
        return info

    def add_unavailable(self,
                        info: tables.TableInfo,
                        columns: Sequence[tables.Column] = (),
                        codes: dict[str, Iterable[tables.Code]] | None = None,
                        fingerprint: str = '') -> None:
        """Lists a table from the source's catalogue without its data.

        find_tables and describe_table show it with status NOT_DOWNLOADED, so
        the agent knows it exists; query_sql refuses it.
        """
        tkey = self._new_key()
        info = dataclasses.replace(info, status=tables.NOT_DOWNLOADED)
        given = codes or {}
        present = {
            c.name: [code.code for code in given.get(c.name, [])]
            for c in columns
            if c.kind in tables.CODED_KINDS
        }
        self._insert(tkey, info, '', fingerprint, columns, given, present)

    def _new_key(self) -> int:
        tkey = self._next_key
        self._next_key += 1
        return tkey

    def _load_lookup(self, name: str, names: Sequence[str],
                     rows: Iterable[Sequence[str]]) -> None:
        path = os.path.join(self._temp_dir, f'{name}.csv')
        with open(path, 'w', encoding='utf-8', newline='') as lookup_file:
            writer = csv.writer(lookup_file)
            writer.writerow(names)
            writer.writerows(rows)
        types = '{' + ', '.join(
            f'{_sql_string(n)}: \'VARCHAR\'' for n in names) + '}'
        self._duck.execute(
            f'CREATE TABLE {_quote(name)} AS SELECT * FROM read_csv('
            f'{_sql_string(path)}, header = true, columns = {types})')
        os.remove(path)

    def _insert(self, tkey: int, info: tables.TableInfo, file: str,
                fingerprint: str, columns: Sequence[tables.Column],
                codes: dict[str, Iterable[tables.Code]],
                present: dict[str, list[str]]) -> None:
        self._db.execute(
            'INSERT INTO tables VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '
            '?)',
            (tkey, info.table_id, info.title, info.title_en, info.description,
             info.source_url, info.updated, info.notes, info.status,
             info.row_count, info.time_start, info.time_end, file, fingerprint))
        ttoken = f't{tkey}'
        counts = {}
        for name, values in present.items():
            labelled = {code.code: code for code in codes.get(name, [])}
            ordered = [labelled[c] for c in labelled if c in set(values)]
            ordered += [
                tables.Code(c) for c in sorted(set(values) - set(labelled))
            ]
            counts[name] = len(ordered)
            self._db.executemany(
                'INSERT INTO codes VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                ((tkey, ttoken, name, position, code.code, code.label,
                  code.label_en, code.notes)
                 for position, code in enumerate(ordered)))
        self._db.executemany(
            'INSERT INTO columns VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            ((tkey, position, c.name, c.kind, c.label, c.label_en,
              c.description, counts.get(c.name, 0))
             for position, c in enumerate(columns)))
        if file:
            markdown = tables.table_markdown(info, list(columns),
                                             lambda c: counts.get(c, 0))
            with open(os.path.join(self._tables_dir, file + '.md'),
                      'w',
                      encoding='utf-8') as md_file:
                md_file.write(markdown)

    def close(self) -> dict[str, Any]:
        """Builds the full-text indexes, closes the files and returns counts."""
        self._duck.close()
        shutil.rmtree(self._temp_dir, ignore_errors=True)
        self._db.execute("INSERT INTO codes_fts(codes_fts) VALUES ('rebuild')")
        # A table is found by the labels of its codes too, so 'Arbeitslosigkeit
        # Bayern' finds a regional table whose title doesn't name Bayern.
        self._db.execute(
            'INSERT INTO tables_fts(rowid, table_id, title, title_en, '
            'description, code_labels) '
            "SELECT t.tkey, replace(t.table_id, '_', ' '), t.title, t.title_en, "
            "t.description || ' ' || t.notes, "
            "(SELECT group_concat(label || ' ' || label_en, ' ') FROM "
            '(SELECT DISTINCT label, label_en FROM codes c '
            'WHERE c.tkey = t.tkey)) FROM tables t')
        for name in ('codes_fts', 'tables_fts'):
            self._db.execute(f"INSERT INTO {name}({name}) VALUES ('optimize')")
        counts = dict(
            zip(('tables', 'tables_not_downloaded'),
                self._db.execute(
                    'SELECT count(*), coalesce(sum(status != ?), 0) '
                    'FROM tables', (tables.AVAILABLE,)).fetchone()))
        self._db.commit()
        self._db.close()
        return {**counts, 'observations': self.observations}


def _check_columns(columns: Sequence[tables.Column]) -> None:
    names = [c.name for c in columns]
    kinds = [c.kind for c in columns]
    if len(set(names)) != len(names):
        raise ValueError(f'Repeated column names: {names}')
    if any(not re.match(r'^[a-z_][a-z0-9_]*$', n) for n in names):
        raise ValueError(
            f'Column names must be lower case identifiers: {names}')
    if any(k not in tables.KINDS for k in kinds):
        raise ValueError(f'Unknown column kind in {kinds}')
    if kinds.count(tables.TIME) != 1 or kinds.count(tables.VALUE) != 1:
        raise ValueError('A table needs exactly one time and one value column')


class DuckdbTableStore:
    """TableStore over one build, opened read-only."""

    def __init__(self,
                 build_dir: str,
                 timeout_secs: float = DEFAULT_QUERY_TIMEOUT_SECS,
                 memory_limit: str = DEFAULT_QUERY_MEMORY,
                 threads: int = DEFAULT_QUERY_THREADS):
        path = os.path.join(build_dir, CATALOG_FILE)
        self._db = sqlite3.connect(f'file:{path}?mode=ro',
                                   uri=True,
                                   check_same_thread=False)
        self._timeout_secs = timeout_secs
        tables_dir = os.path.realpath(os.path.join(build_dir, TABLES_FOLDER))
        self._duck = duckdb.connect(':memory:',
                                    config={
                                        'memory_limit': memory_limit,
                                        'threads': threads,
                                        'autoinstall_known_extensions': False,
                                        'autoload_known_extensions': False,
                                    })
        # The order matters: allowed_directories can't change once external
        # access is off, and nothing can change once the configuration is
        # locked.
        self._duck.execute(
            f'SET allowed_directories = [{_sql_string(tables_dir + os.sep)}]')
        self._views: dict[str, str] = {}
        self._unavailable: dict[str, str] = {}
        for table_id, status, file in self._db.execute(
                'SELECT table_id, status, file FROM tables'):
            if status != tables.AVAILABLE:
                self._unavailable[table_id.lower()] = table_id
                continue
            parquet = os.path.join(tables_dir, file + '.parquet')
            self._duck.execute(
                f'CREATE VIEW {_quote(table_id)} AS SELECT * FROM '
                f'read_parquet({_sql_string(parquet)})')
            self._views[table_id.lower()] = table_id
        self._duck.execute('SET enable_external_access = false')
        self._duck.execute('SET lock_configuration = true')

    def search(self, query: str, limit: int) -> list[tables.TableHit]:
        """Returns tables with all words of the query in their title,
        description or code labels, or, if there are none, with any of them."""
        rows = self._search(law_index.to_match_query(query), limit)
        if not rows:
            rows = self._search(law_index.to_match_query(query, any_term=True),
                                limit)
        any_match = law_index.to_match_query(query, any_term=True)
        hits = []
        for tkey, table_id, title, title_en, status in rows:
            matches = [
                tables.CodeMatch(*row) for row in self._db.execute(
                    'SELECT c.column_name, c.code, c.label, c.label_en '
                    'FROM codes_fts JOIN codes c ON c.rowid = codes_fts.rowid '
                    'WHERE codes_fts MATCH ? '
                    'ORDER BY bm25(codes_fts, 0, 2.0, 1.0, 1.0) LIMIT ?', (
                        f'ttoken : "t{tkey}" AND ({any_match})',
                        MATCHING_CODES_PER_TABLE))
            ]
            hits.append(
                tables.TableHit(table_id, title, title_en, status, matches))
        return hits

    def _search(self, match: str | None, limit: int) -> list[tuple]:
        if match is None:
            return []
        return self._db.execute(
            'SELECT t.tkey, t.table_id, t.title, t.title_en, t.status '
            'FROM tables_fts JOIN tables t ON t.tkey = tables_fts.rowid '
            'WHERE tables_fts MATCH ? '
            'ORDER BY bm25(tables_fts, 6.0, 10.0, 8.0, 3.0, 1.0) LIMIT ?',
            (match, limit)).fetchall()

    def get_table(self, table_id: str) -> tables.TableInfo | None:
        row = self._db.execute(
            'SELECT table_id, title, title_en, description, source_url, '
            'updated, notes, status, row_count, time_start, time_end '
            'FROM tables WHERE table_id = ?', (table_id,)).fetchone()
        return tables.TableInfo(*row) if row else None

    def columns(self, table_id: str) -> list[tables.Column]:
        return [
            tables.Column(*row) for row in self._db.execute(
                'SELECT c.name, c.kind, c.label, c.label_en, c.description '
                'FROM columns c JOIN tables t ON t.tkey = c.tkey '
                'WHERE t.table_id = ? ORDER BY c.position', (table_id,))
        ]

    def code_count(self, table_id: str, column: str) -> int:
        row = self._db.execute(
            'SELECT c.code_count FROM columns c JOIN tables t '
            'ON t.tkey = c.tkey WHERE t.table_id = ? AND c.name = ?',
            (table_id, column)).fetchone()
        return row[0] if row else 0

    def codes(self, table_id: str, column: str, query: str | None, offset: int,
              limit: int) -> tuple[list[tables.Code], int]:
        row = self._db.execute('SELECT tkey FROM tables WHERE table_id = ?',
                               (table_id,)).fetchone()
        if row is None:
            return [], 0
        tkey = row[0]
        match = law_index.to_match_query(query) if query else None
        if query and match is None:
            return [], 0
        if match is None:
            total = self.code_count(table_id, column)
            rows = self._db.execute(
                'SELECT code, label, label_en, notes FROM codes '
                'WHERE tkey = ? AND column_name = ? ORDER BY position '
                'LIMIT ? OFFSET ?', (tkey, column, limit, offset)).fetchall()
            return [tables.Code(*r) for r in rows], total
        where = ('FROM codes_fts JOIN codes c ON c.rowid = codes_fts.rowid '
                 'WHERE codes_fts MATCH ? AND c.column_name = ?')
        params = (f'ttoken : "t{tkey}" AND ({match})', column)
        total = self._db.execute(f'SELECT count(*) {where}',
                                 params).fetchone()[0]
        rows = self._db.execute(
            f'SELECT c.code, c.label, c.label_en, c.notes {where} '
            'ORDER BY c.position LIMIT ? OFFSET ?',
            (*params, limit, offset)).fetchall()
        return [tables.Code(*r) for r in rows], total

    def query(self, sql: str, max_rows: int) -> tables.QueryResult:
        """Runs one SELECT with a timeout.

        Raises:
          tables.QueryError: The statement is not a single SELECT, names a
            table whose data isn't here, fails, or runs too long.
        """
        try:
            statements = self._duck.extract_statements(sql)
        except duckdb.Error as e:
            raise tables.QueryError(f'SQL error: {e}') from e
        if len(statements) != 1 or statements[0].type.name not in (
                _ALLOWED_STATEMENTS):
            raise tables.QueryError('Only a single SELECT statement is '
                                    'allowed.')
        names = {n.lower() for n in self._table_names(sql)}
        missing = sorted(
            self._unavailable[n] for n in names if n in self._unavailable)
        if missing:
            raise tables.QueryError(
                f'This server lists {", ".join(missing)} but has not '
                'downloaded the data; see describe_table.')
        used = sorted(self._views[n] for n in names if n in self._views)
        cursor = self._duck.cursor()
        timer = threading.Timer(self._timeout_secs, cursor.interrupt)
        timer.start()
        try:
            cursor.execute(sql)
            columns = [d[0] for d in cursor.description]
            rows = cursor.fetchmany(max_rows + 1)
        except duckdb.InterruptException as e:
            raise tables.QueryError(
                f'The query ran longer than {self._timeout_secs:.0f} seconds. '
                'Filter or aggregate more.') from e
        except duckdb.Error as e:
            raise tables.QueryError(f'SQL error: {str(e)[:1000]}') from e
        finally:
            timer.cancel()
            cursor.close()
        return tables.QueryResult(
            columns=columns,
            rows=[[_clean(v) for v in row] for row in rows[:max_rows]],
            truncated=len(rows) > max_rows,
            tables=used)

    def _table_names(self, sql: str) -> set[str]:
        """Returns the names a SELECT reads from, CTE names included, from
        DuckDB's parse tree."""
        try:
            tree = json.loads(
                self._duck.execute('SELECT json_serialize_sql(?)',
                                   [sql]).fetchone()[0])
        except duckdb.Error as e:
            raise tables.QueryError(f'SQL error: {e}') from e
        if tree.get('error'):
            raise tables.QueryError(
                f'SQL error: {tree.get("error_message", "cannot parse")}')
        names = set()
        stack = [tree]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                if node.get('type') == 'BASE_TABLE' and node.get('table_name'):
                    names.add(node['table_name'])
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)
        return names

    def fingerprint(self, table_id: str) -> str | None:
        row = self._db.execute(
            'SELECT fingerprint FROM tables WHERE table_id = ?',
            (table_id,)).fetchone()
        return row[0] if row else None

    def table_count(self) -> int:
        return self._db.execute('SELECT count(*) FROM tables').fetchone()[0]

    def catalog(self) -> list[tuple[str, str, str, str]]:
        return list(
            self._db.execute('SELECT table_id, status, title, title_en '
                             'FROM tables ORDER BY table_id'))


def _clean(value: Any) -> Any:
    """Returns a value that JSON can carry: NaN and infinity become None."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def fingerprint_of(*parts: str) -> str:
    """Returns a fingerprint from strings, such as the sha256 of raw files."""
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()
