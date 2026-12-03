"""Tests for the tables interface, its index and its MCP tools."""

import asyncio
import gzip
import os

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer

from bundesrecht_mcp._core import builds
from bundesrecht_mcp._core import conformance
from bundesrecht_mcp._core import datadir
from bundesrecht_mcp._core import table_index
from bundesrecht_mcp._core import tables

GDP_CSV = """geo;time;value;flag
DE;2023;4185.6;
DE;2024;4305.3;p
BY;2024;768.0;e
AT;2024;;c
"""

COLUMNS = [
    tables.Column('geo', tables.DIMENSION, 'Geopolitische Einheit',
                  'Geopolitical entity'),
    tables.Column('unit', tables.ATTRIBUTE, 'Einheit', 'Unit'),
    tables.Column('time', tables.TIME, 'Zeit', 'Time'),
    tables.Column('value', tables.VALUE, 'Wert', 'Value'),
    tables.Column('flag', tables.FLAG, 'Kennzeichen', 'Flag'),
]
CODES = {
    'geo': [
        tables.Code('DE', 'Deutschland', 'Germany'),
        tables.Code('BY', 'Bayern', 'Bavaria'),
        tables.Code('FR', 'Frankreich', 'France'),  # Not in the data.
    ],
    'unit': [tables.Code('MIO_EUR', 'Millionen Euro', 'Million euro')],
}


def write_build(build_dir, gdp_csv=GDP_CSV, with_large=True):
    """Writes a build with one table, and one listed without data."""
    csv_path = os.path.join(build_dir, '..', 'gdp.csv.gz')
    with gzip.open(csv_path, 'wt', encoding='utf-8') as csv_file:
        csv_file.write(gdp_csv)
    writer = table_index.TableWriter(build_dir, memory_limit='256MB', threads=1)
    info = writer.add_table(
        tables.TableInfo('nama_gdp',
                         'Bruttoinlandsprodukt zu Marktpreisen',
                         'Gross domestic product at market prices',
                         source_url='https://stats.test/nama_gdp'),
        COLUMNS,
        CODES,
        "SELECT d.*, u.unit FROM read_csv('" + csv_path +
        "', delim = ';', header = true, all_varchar = true) d "
        'CROSS JOIN units u',
        fingerprint=table_index.fingerprint_of(gdp_csv),
        lookups={'units': (['unit'], [['MIO_EUR']])})
    assert info.row_count == 4 and info.time_end == '2024'
    if with_large:
        writer.add_unavailable(
            tables.TableInfo('avia_large', 'Luftverkehr nach Flughafen',
                             'Air transport by airport'))
    return writer.close()


@pytest.fixture
def store(tmp_path):
    build_dir = tmp_path / 'build'
    build_dir.mkdir()
    counts = write_build(str(build_dir))
    assert counts == {
        'tables': 2,
        'tables_not_downloaded': 1,
        'observations': 4
    }
    return table_index.DuckdbTableStore(str(build_dir), timeout_secs=5)


def test_store_passes_conformance(store):
    conformance.check_table_store(store,
                                  table_id='nama_gdp',
                                  column='geo',
                                  search_term='Bruttoinlandsprodukt')


def test_codes_keep_source_order_and_drop_absent(store):
    codes, total = store.codes('nama_gdp', 'geo', None, 0, 10)
    assert [c.code for c in codes] == ['DE', 'BY', 'AT'] and total == 3
    assert codes[2].label == ''  # In the data, but without a label.
    found, total = store.codes('nama_gdp', 'geo', 'Bavar', 0, 10)
    assert [c.code for c in found] == ['BY'] and total == 1


def test_search_finds_tables_by_code_labels(store):
    hits = store.search('Bruttoinlandsprodukt Bayern', 5)
    assert [h.table_id for h in hits] == ['nama_gdp']
    assert [m.code for m in hits[0].matching_codes] == ['BY']
    assert store.search('Luftverkehr', 5)[0].status == tables.NOT_DOWNLOADED
    # No table has every word: falls back to any word.
    assert store.search('Bruttoinlandsprodukt Mondkalender', 5)


def test_query_values_flags_and_limits(store):
    result = store.query(
        'SELECT geo, value, flag FROM nama_gdp WHERE time = \'2024\' '
        'ORDER BY geo', 10)
    assert result.columns == ['geo', 'value', 'flag']
    assert result.rows == [['AT', None, 'c'], ['BY', 768.0, 'e'],
                           ['DE', 4305.3, 'p']]
    assert not result.truncated
    assert store.query('SELECT * FROM nama_gdp', 2).truncated
    assert store.query(
        'WITH x AS (SELECT * FROM nama_gdp) SELECT count(*) '
        'FROM x', 1).rows == [[4]]
    assert store.query('select 1 as one', 1).tables == []


@pytest.mark.parametrize('sql', [
    'CREATE OR REPLACE VIEW nama_gdp AS SELECT 1',
    "COPY (SELECT 1) TO 'out.csv'",
    "SELECT * FROM read_parquet('../../x.parquet')",
    "SELECT * FROM read_text('/etc/hostname')",
    "SELECT * FROM read_csv('https://example.org/a.csv')",
    'PRAGMA database_list',
    'LOAD httpfs',
    'SELECT * FROM avia_large',
    'SELECT FROM WHERE',
])
def test_query_refuses(store, sql):
    with pytest.raises(tables.QueryError):
        store.query(sql, 10)


def test_query_timeout(tmp_path):
    build_dir = tmp_path / 'build'
    build_dir.mkdir()
    write_build(str(build_dir))
    slow = table_index.DuckdbTableStore(str(build_dir), timeout_secs=0.2)
    with pytest.raises(tables.QueryError, match='longer than'):
        slow.query(
            'SELECT count(*) FROM range(100000000000) a, nama_gdp '
            'WHERE a.range % 7 = 3', 1)
    assert slow.query('SELECT count(*) FROM nama_gdp', 1).rows == [[4]]


def test_writer_writes_markdown_and_checks_columns(tmp_path):
    build_dir = tmp_path / 'build'
    build_dir.mkdir()
    write_build(str(build_dir))
    markdown = (build_dir / 'tables' / 'nama_gdp.md').read_text()
    assert markdown.startswith('# nama_gdp: Bruttoinlandsprodukt')
    assert '| geo | dimension | Geopolitische Einheit (Geopolitical entity) ' \
        '| 3 |' in markdown
    writer = table_index.TableWriter(str(tmp_path))
    with pytest.raises(ValueError, match='time and one value'):
        writer.add_table(tables.TableInfo('x', 'X'), COLUMNS[:2], {},
                         'SELECT 1', '')


def call(mcp_server, tool, arguments=None):

    async def run():
        async with Client(mcp_server) as client:
            return await client.call_tool(tool, arguments or {})

    return asyncio.run(run())


def read(mcp_server, uri):

    async def run():
        async with Client(mcp_server) as client:
            return await client.read_resource(uri)

    return asyncio.run(run()).contents[0].text


@pytest.fixture
def server(tmp_path):
    """A server with two builds; the 2024 value for DE changed between them."""
    data = datadir.DataDir(str(tmp_path / 'data'))
    for date, csv_text in (('2026-01-01', GDP_CSV.replace('4305.3', '4300.0')),
                           ('2026-02-01', GDP_CSV)):
        with data.new_build(date) as build_dir:
            write_build(build_dir, csv_text)
            datadir.write_build_info(build_dir, {'tables': 2})
    data.set_current('2026-02-01')
    stores = builds.StoreProvider(data, table_index.DuckdbTableStore)
    mcp_server = MCPServer('test')
    url = lambda table_id: f'https://stats.test/{table_id}'
    tables.register_table_tools(mcp_server,
                                server_name='teststat',
                                stores=stores,
                                table_url=url)
    tables.register_table_resources(mcp_server,
                                    server_name='teststat',
                                    stores=stores,
                                    table_url=url,
                                    readme=lambda: '# Test source')
    builds.register_status_tool(mcp_server,
                                lambda: tables.table_status(data, 'test'))
    return mcp_server


class TestTools:

    def test_find_tables(self, server):
        result = call(server, 'find_tables', {
            'query': 'BIP Bayern Bruttoinlandsprodukt'
        }).structured_content
        hit = result['results'][0]
        assert hit['table_id'] == 'nama_gdp'
        assert hit['citation']['id'] == 'teststat:nama_gdp@2026-02-01'

    def test_describe_table(self, server):
        result = call(server, 'describe_table', {
            'table_id': 'nama_gdp'
        }).structured_content
        assert result['table']['row_count'] == 4
        geo = result['columns'][0]
        assert geo['code_count'] == 3 and geo['codes'][0]['label'] == (
            'Deutschland')
        assert len(result['sample_rows']['rows']) == 4
        listed = call(server, 'describe_table', {
            'table_id': 'avia_large'
        }).structured_content
        assert listed['table']['status'] == 'not_downloaded'
        assert 'sample_rows' not in listed

    def test_query_sql_with_as_of_and_citations(self, server):
        sql = "SELECT value FROM nama_gdp WHERE geo = 'DE' AND time = '2024'"
        latest = call(server, 'query_sql', {'sql': sql}).structured_content
        assert latest['rows'] == [[4305.3]]
        assert latest['citations'][0]['id'] == 'teststat:nama_gdp@2026-02-01'
        older = call(server, 'query_sql', {
            'sql': sql,
            'as_of': '2026-01-15'
        }).structured_content
        assert older['rows'] == [[4300.0]]
        refused = call(server, 'query_sql', {'sql': 'DROP VIEW nama_gdp'})
        assert refused.is_error
        assert 'single SELECT' in refused.content[0].text

    def test_list_codes_and_versions(self, server):
        codes = call(server, 'list_codes', {
            'table_id': 'nama_gdp',
            'column': 'geo',
            'limit': 2
        }).structured_content
        assert [c['code'] for c in codes['codes']] == ['DE', 'BY']
        assert codes['next_offset'] == 2
        assert call(server, 'list_codes', {
            'table_id': 'nama_gdp',
            'column': 'nope'
        }).is_error
        versions = call(server, 'list_versions', {
            'table_id': 'nama_gdp'
        }).structured_content['versions']
        assert [v['as_of'] for v in versions] == ['2026-01-01', '2026-02-01']

    def test_resources_and_status(self, server):
        assert read(server, 'teststat://tables').splitlines()[1:] == [
            'avia_large\tnot_downloaded\tLuftverkehr nach Flughafen\t'
            'Air transport by airport',
            'nama_gdp\tavailable\tBruttoinlandsprodukt zu Marktpreisen\t'
            'Gross domestic product at market prices',
        ]
        table = read(server, 'table://teststat/nama_gdp')
        assert 'teststat:nama_gdp@2026-02-01' in table
        status = call(server, 'source_status').structured_content
        assert status['current'] == '2026-02-01'
