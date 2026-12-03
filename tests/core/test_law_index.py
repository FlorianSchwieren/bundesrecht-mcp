"""Tests for the SQLite law index."""

import asyncio

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer

from bundesrecht_mcp._core import conformance
from bundesrecht_mcp._core import datadir
from bundesrecht_mcp._core import law
from bundesrecht_mcp._core import law_index


def parsed(law_id, abbreviation, norms):
    info = law.LawInfo(law_id, abbreviation, f'{abbreviation} Titel')
    return law_index.ParsedLaw(info, [
        law.Norm(law_id, law.norm_key(label), label, '', '', i, text)
        for i, (label, text) in enumerate(norms)
    ])


@pytest.fixture
def data(tmp_path):
    data = datadir.DataDir(str(tmp_path))
    with data.new_build('2026-12-01') as build_dir:
        writer = law_index.Writer(build_dir)
        writer.add(
            parsed('dsgvo', 'DSGVO', [('Art 17', 'Recht auf Löschung der '
                                       'Daten (Recht auf Vergessenwerden)'),
                                      ('Art 15', 'Auskunftsrecht')]), 'x',
            '2026-12-01T00:00:00+00:00')
        writer.close()
        datadir.write_build_info(build_dir, {'laws': 1, 'norms': 2})
    data.set_current('2026-12-01')
    return data


def store(data):
    return law_index.SqliteLawStore(data.build_dir('2026-12-01'))


def test_conformance(data):
    conformance.check_law_store(store(data),
                                law_id='dsgvo',
                                key='art17',
                                search_term='Vergessenwerden')


def test_words_not_in_the_text_fall_back_to_any_word(data):
    hits = store(data).search('Datenschutzgesetz Vergessenwerden', 5)
    assert [h.key for h in hits] == ['art17']
    assert store(data).search('xyzzy', 5) == []


def test_law_name_and_id_are_searchable(data):
    assert [h.key for h in store(data).search('dsgvo Auskunft', 5)] == ['art15']


def test_match_query():
    assert law_index.to_match_query('a b', any_term=True) == '"a"* OR "b"*'
    assert law_index.to_match_query('") OR (x') == '"OR"* "x"*'


def test_resources_and_status(data):
    server = MCPServer('test')
    stores = law.StoreProvider(data, law_index.SqliteLawStore)
    law.register_law_resources(server,
                               server_name='test',
                               stores=stores,
                               law_url=lambda i: f'https://example.org/{i}',
                               readme=lambda: '# Readme')

    async def read(uri):
        async with Client(server) as client:
            return (await client.read_resource(uri)).contents[0].text

    assert asyncio.run(read('test://readme')) == '# Readme'
    assert asyncio.run(
        read('test://laws')).splitlines()[1] == ('dsgvo\tDSGVO\tDSGVO Titel')
    assert asyncio.run(
        read('law://test/dsgvo/art15')).startswith('# DSGVO Art 15')
    status = law.law_status(data, 'https://example.org')
    assert status['current'] == '2026-12-01'
    assert status['builds'][0]['norms'] == 2
