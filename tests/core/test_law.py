"""Tests for the law interface and its MCP tools."""

import asyncio

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer

from bundesrecht_mcp._core import conformance
from bundesrecht_mcp._core import datadir
from bundesrecht_mcp._core import law
from fakes import make_store


@pytest.mark.parametrize('label,key', [
    ('§ 823', 'p823'),
    ('§ 823a', 'p823a'),
    ('Art 1', 'art1'),
    ('§§ 1 bis 3', 'pp1bis3'),
    ('Anlage 2 (zu § 5)', 'anlage2zup5'),
    ('Eingangsformel', 'eingangsformel'),
    ('Übergangsvorschrift', 'uebergangsvorschrift'),
    ('', 'norm'),
])
def test_norm_key(label, key):
    assert law.norm_key(label) == key


def test_unique_keys_numbers_repeats():
    assert law.unique_keys(['§ 1', '§ 2', '§ 1', 'Anlage', 'Anlage'
                           ]) == ['p1', 'p2', 'p1-2', 'anlage', 'anlage-2']


def test_fake_store_passes_conformance():
    conformance.check_law_store(make_store(),
                                law_id='bgb',
                                key='p823',
                                search_term='fahrlässig')


@pytest.fixture
def server(tmp_path):
    """A server with two builds; § 823 changed between them."""
    data = datadir.DataDir(str(tmp_path))
    stores = {
        '2026-01-01': make_store('Alte Fassung'),
        '2026-02-01': make_store('Neue Fassung mit langem Text. ' * 20),
    }
    for date in stores:
        with data.new_build(date) as build_dir:
            datadir.write_build_info(build_dir, {})
    data.set_current('2026-02-01')
    by_dir = {data.build_dir(d): s for d, s in stores.items()}
    mcp_server = MCPServer('test')
    law.register_law_tools(mcp_server,
                           server_name='testrecht',
                           stores=law.StoreProvider(data, by_dir.__getitem__),
                           law_url=lambda law_id: f'https://law.test/{law_id}')
    return mcp_server


def call(server, tool, arguments):

    async def run():
        async with Client(server) as client:
            return await client.call_tool(tool, arguments)

    return asyncio.run(run())


def test_get_norm_returns_text_and_citation(server):
    result = call(server, 'get_norm', {'law_id': 'bgb', 'key': 'p1'})
    assert not result.is_error
    data = result.structured_content
    assert data['text'] == 'Die Rechtsfähigkeit des Menschen beginnt.'
    assert data['citation']['id'] == 'testrecht:bgb/p1@2026-02-01'
    assert data['next_offset'] is None


def test_get_norm_pages_long_text(server):
    first = call(server, 'get_norm', {
        'law_id': 'bgb',
        'key': 'p823',
        'max_chars': 100
    }).structured_content
    assert len(first['text']) == 100 and first['next_offset'] == 100
    second = call(server, 'get_norm', {
        'law_id': 'bgb',
        'key': 'p823',
        'offset': 100,
        'max_chars': 20000
    }).structured_content
    assert first['text'] + second[
        'text'] == 'Neue Fassung mit langem Text. ' * 20
    assert second['next_offset'] is None


def test_as_of_reads_older_version(server):
    data = call(server, 'get_norm', {
        'law_id': 'bgb',
        'key': 'p823',
        'as_of': '2026-01-15'
    }).structured_content
    assert data['text'] == 'Alte Fassung'
    assert data['as_of'] == '2026-01-01'


def test_as_of_before_first_snapshot_is_an_error(server):
    result = call(server, 'get_norm', {
        'law_id': 'bgb',
        'key': 'p1',
        'as_of': '2025-01-01'
    })
    assert result.is_error
    assert 'earliest is 2026-01-01' in result.content[0].text


def test_unknown_law_and_norm_are_errors(server):
    assert call(server, 'get_law', {'law_id': 'xyz'}).is_error
    assert call(server, 'get_norm', {'law_id': 'bgb', 'key': 'p9'}).is_error


def test_search_and_get_law(server):
    hits = call(server, 'search_law', {
        'query': 'Rechtsfähigkeit'
    }).structured_content['results']
    assert [h['key'] for h in hits] == ['p1']
    toc = call(server, 'get_law', {
        'law_id': 'bgb',
        'limit': 1
    }).structured_content
    assert toc['total_norms'] == 2 and toc['next_offset'] == 1
    assert toc['norms'][0]['key'] == 'p1'


def test_list_versions_reports_changes(server):
    versions = call(server, 'list_versions', {
        'law_id': 'bgb'
    }).structured_content['versions']
    assert [v['as_of'] for v in versions] == ['2026-01-01', '2026-02-01']


def test_tools_are_marked_read_only(server):

    async def run():
        async with Client(server) as client:
            return await client.list_tools()

    tools = asyncio.run(run()).tools
    assert {t.name for t in tools
           } == {'search_law', 'get_law', 'get_norm', 'list_versions'}
    assert all(t.annotations.read_only_hint for t in tools)
