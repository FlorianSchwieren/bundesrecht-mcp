"""Tests for parsing, processing, ingest and the server of bundesrecht-mcp."""

import asyncio
import hashlib
import json
import os
import pathlib
import zipfile

import pytest
import requests
from bundesrecht_mcp._core import cli
from bundesrecht_mcp._core import conformance
from bundesrecht_mcp._core import datadir
from bundesrecht_mcp._core import download
from bundesrecht_mcp._core import law_index
from bundesrecht_mcp._core import snapshot
from mcp import Client

from bundesrecht_mcp import ingest
from bundesrecht_mcp import parse
from bundesrecht_mcp import process
from bundesrecht_mcp import server

TESTDATA = pathlib.Path(__file__).parent / 'testdata'
XML = (TESTDATA / 'testg.xml').read_bytes()


@pytest.fixture(scope='module')
def parsed():
    return parse.parse_xml(XML, 'testg')


class TestParse:

    def test_law_metadata(self, parsed):
        info = parsed.info
        assert info.abbreviation == 'TestG'
        assert info.title == 'Gesetz zur Prüfung der Verarbeitung'
        assert info.enacted == '2020-01-15'
        assert info.amendment_note.startswith('Stand: Zuletzt geändert')
        assert 'Textnachweis' in info.notes

    def test_norm_keys_labels_and_sections(self, parsed):
        assert [(n.key, n.label) for n in parsed.norms] == [
            ('eingangsformel', 'Eingangsformel'),
            ('p1', '§ 1'),
            ('p2', '§ 2'),
            ('p3', '§ 3'),
            ('anlage', 'Anlage'),
            ('anlage-2', 'Anlage'),
        ]
        by_key = {n.key: n for n in parsed.norms}
        assert by_key['p1'].section == 'Abschnitt 1 Allgemeine Vorschriften'
        assert by_key['p2'].section == ('Abschnitt 1 Allgemeine Vorschriften > '
                                        'Unterabschnitt 1 Tabellen')
        assert by_key['p3'].section == 'Abschnitt 2 Schlussvorschriften'
        assert by_key['p3'].title == '(weggefallen)' and by_key['p3'].text == ''

    def test_text_rendering(self, parsed):
        by_key = {n.key: n for n in parsed.norms}
        assert by_key['p1'].text == (
            '(1) Der Mindestbetrag beträgt zwölf Euro.\n\n(2) Er gilt für:\n\n'
            '1. Beschäftigte,\n2. Auszubildende nach § 2.')
        assert by_key['p2'].text == ('Stufe | Betrag\nA | 10 Euro\n\n'
                                     'Satz nach der Tabelle.\n\n'
                                     'Fußnote: Gilt ab 2027.')
        assert by_key['anlage-2'].text == 'Inhalt B [Bild: bild.jpg]'

    def test_fingerprint_ignores_build_dates(self, parsed):
        changed = XML.replace(b'20261201000000', b'20271231000000')
        assert parse.parse_xml(changed,
                               'testg').fingerprint() == (parsed.fingerprint())
        edited = XML.replace('zwölf'.encode(), 'dreizehn'.encode())
        assert parse.parse_xml(edited,
                               'testg').fingerprint() != (parsed.fingerprint())

    def test_entities_are_refused(self):
        evil = (b'<!DOCTYPE d [<!ENTITY x "y">]><dokumente><norm><metadaten>'
                b'<enbez>&x;</enbez></metadaten></norm></dokumente>')
        with pytest.raises(Exception):
            parse.parse_xml(evil, 'evil')


def write_raw(raw_dir: pathlib.Path, laws: dict[str, bytes]) -> None:
    """Writes a raw snapshot holding one archive per law."""
    files = {}
    for law_id, xml in laws.items():
        path = raw_dir / ingest.LAWS_FOLDER / law_id / 'xml.zip'
        path.parent.mkdir(parents=True)
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('BJNR000000001.xml', xml)
        files[f'{ingest.LAWS_FOLDER}/{law_id}/xml.zip'] = {
            'url': ingest.law_url(law_id) + 'xml.zip',
            'retrieved_at': '2026-12-01T00:00:00+00:00',
            'num_bytes': path.stat().st_size,
            'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
        }
    (raw_dir / snapshot.METADATA_FILE).write_text(
        json.dumps({
            'files': files,
            'problems': {},
            'stopped_at_limit': False
        }))


@pytest.fixture
def data(tmp_path):
    """A data folder with two builds; § 1 changed between them."""
    data = datadir.DataDir(str(tmp_path))
    versions = {
        '2026-11-01': XML.replace('zwölf'.encode(), 'elf'.encode()),
        '2026-12-01': XML,
    }
    for date, xml in versions.items():
        write_raw(pathlib.Path(data.raw_dir(date)), {'testg': xml})
        with data.new_build(date) as build_dir:
            result = process.process(data.raw_dir(date), build_dir)
            datadir.write_build_info(build_dir, result)
    data.set_current('2026-12-01')
    return data


class TestProcessAndStore:

    def test_store_passes_conformance(self, data):
        conformance.check_law_store(law_index.SqliteLawStore(
            data.build_dir('2026-12-01')),
                                    law_id='testg',
                                    key='p1',
                                    search_term='Mindestbetrag')

    def test_search_finds_prefixes_and_umlauts(self, data):
        current = law_index.SqliteLawStore(data.build_dir('2026-12-01'))
        assert [h.key for h in current.search('Auszubild', 5)] == ['p1']
        assert [h.key for h in current.search('zwolf', 5)] == ['p1']
        assert current.search('TestG Stufe', 5)[0].key == 'p2'

    def test_markdown_copy_for_reading_without_mcp(self, data):
        markdown = (pathlib.Path(data.build_dir('2026-12-01')) / 'laws' /
                    'testg.md').read_text()
        assert markdown.startswith('# TestG: Gesetz zur Prüfung')
        assert '### § 1 Mindestbetrag {#p1}' in markdown
        assert 'Quelle: https://www.gesetze-im-internet.de/testg/' in markdown

    def test_broken_archives_fail_the_build(self, tmp_path):
        raw = tmp_path / 'raw'
        write_raw(raw, {f'law{i}': b'<broken' for i in range(6)})
        build = tmp_path / 'build'
        build.mkdir()
        with pytest.raises(RuntimeError, match='6 of 6'):
            process.process(str(raw), str(build))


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


class TestServer:

    def test_get_norm_and_as_of(self, data):
        mcp_server = server.build_server(data)
        latest = call(mcp_server, 'get_norm', {
            'law_id': 'testg',
            'key': 'p1'
        }).structured_content
        assert 'zwölf' in latest['text']
        assert latest['citation']['id'] == 'bundesrecht:testg/p1@2026-12-01'
        older = call(mcp_server, 'get_norm', {
            'law_id': 'testg',
            'key': 'p1',
            'as_of': '2026-11-15'
        }).structured_content
        assert 'elf Euro' in older['text']

    def test_list_versions_and_status(self, data):
        mcp_server = server.build_server(data)
        versions = call(mcp_server, 'list_versions', {
            'law_id': 'testg'
        }).structured_content['versions']
        assert [v['as_of'] for v in versions] == ['2026-11-01', '2026-12-01']
        status = call(mcp_server, 'source_status').structured_content
        assert status['current'] == '2026-12-01'
        assert status['builds'][-1]['laws'] == 1

    def test_resources(self, data):
        mcp_server = server.build_server(data)
        assert 'gesetze-im-internet.de' in read(mcp_server,
                                                'bundesrecht://readme')
        assert read(mcp_server, 'bundesrecht://laws').splitlines()[1] == (
            'testg\tTestG\tGesetz zur Prüfung der Verarbeitung')
        norm = read(mcp_server, 'law://bundesrecht/testg/p2')
        assert norm.startswith('# TestG § 2 Stufen')
        assert 'bundesrecht:testg/p2@2026-12-01' in norm


ROBOTS = 'https://www.gesetze-im-internet.de/robots.txt'
TOC = ('<?xml version="1.0"?><items>'
       '<item><title>A</title><link>http://www.gesetze-im-internet.de/testg/'
       'xml.zip</link></item>'
       '<item><title>B</title><link>http://evil.example/x/xml.zip</link></item>'
       '<item><title>C</title><link>http://www.gesetze-im-internet.de/../x/'
       'xml.zip</link></item></items>')


class FakeResponse:

    def __init__(self, status_code=200, body=b'', headers=None):
        self.status_code = status_code
        self.body = body
        self.headers = headers or {}
        self.text = body.decode('utf-8', 'replace')

    def iter_content(self, _):
        yield self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))

    def close(self):
        pass


class FakeSession:

    def __init__(self, archive):
        self.responses = {
            ROBOTS:
                FakeResponse(body=b'User-agent: *\nDisallow:\n'),
            ingest.TOC_URL:
                FakeResponse(body=TOC.encode()),
            'https://www.gesetze-im-internet.de/testg/xml.zip':
                FakeResponse(body=archive),
        }

    def get(self, url, **_):
        return self.responses.get(url, FakeResponse(404))


def test_ingest_downloads_archives_and_rejects_bad_links(tmp_path):
    archive_path = tmp_path / 'a.zip'
    with zipfile.ZipFile(archive_path, 'w') as archive:
        archive.writestr('x.xml', XML)
    downloader = download.Downloader('test',
                                     host_delay_secs=0,
                                     session=FakeSession(
                                         archive_path.read_bytes()))
    raw = tmp_path / 'raw'
    summary = ingest.ingest(
        cli.IngestRequest(raw_dir=str(raw),
                          previous_raw_dir=None,
                          downloader=downloader,
                          max_files=None,
                          max_bytes=None))
    assert (raw / 'laws' / 'testg' / 'xml.zip').exists()
    assert summary['listed_laws'] == 3
    assert sorted(
        p['status'] for p in summary['problems']) == ['rejected', 'rejected']
    assert not os.path.exists(tmp_path / 'x')
