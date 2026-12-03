"""Tests for the data folder and the shared command line."""

import dataclasses
import os

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from bundesrecht_mcp._core import cli
from bundesrecht_mcp._core import datadir
from bundesrecht_mcp._core import law
from bundesrecht_mcp._core import snapshot


def make_build(data, date, fingerprint='f'):
    with data.new_build(date) as build_dir:
        datadir.write_build_info(build_dir, {'input_fingerprint': fingerprint})


class TestDataDir:

    def test_resolve_uses_newest_build_on_or_before_date(self, tmp_path):
        data = datadir.DataDir(str(tmp_path))
        for date in ('2026-01-01', '2026-03-01'):
            make_build(data, date)
        data.set_current('2026-03-01')
        assert data.resolve(None) == '2026-03-01'
        assert data.resolve('2026-02-15') == '2026-01-01'
        assert data.resolve('2027-01-01') == '2026-03-01'
        with pytest.raises(datadir.NoDataError, match='earliest is 2026-01-01'):
            data.resolve('2025-12-31')
        with pytest.raises(ValueError):
            data.resolve('yesterday')

    def test_builds_newer_than_current_are_not_served(self, tmp_path):
        data = datadir.DataDir(str(tmp_path))
        make_build(data, '2026-01-01')
        data.set_current('2026-01-01')
        make_build(data, '2026-02-01')
        assert data.resolve('2026-06-01') == '2026-01-01'

    def test_failed_build_leaves_nothing_behind(self, tmp_path):
        data = datadir.DataDir(str(tmp_path))
        with pytest.raises(RuntimeError):
            with data.new_build('2026-01-01'):
                raise RuntimeError('processing failed')
        assert data.build_dates() == []
        assert os.listdir(tmp_path / 'processed') == []

    def test_rebuild_replaces_same_date(self, tmp_path):
        data = datadir.DataDir(str(tmp_path))
        make_build(data, '2026-01-01', 'old')
        make_build(data, '2026-01-01', 'new')
        assert data.build_info('2026-01-01')['input_fingerprint'] == 'new'

    def test_no_current_before_first_build(self, tmp_path):
        data = datadir.DataDir(str(tmp_path))
        assert data.current() is None
        with pytest.raises(datadir.NoDataError):
            data.resolve(None)


class FakeSource:
    """A source whose downloads and processing the test controls."""

    def __init__(self):
        self.content = 'v1'
        self.problems = []
        self.fail_processing = False
        self.processed = 0

    def ingest(self, request):
        os.makedirs(request.raw_dir, exist_ok=True)
        with open(os.path.join(request.raw_dir, 'a.txt'), 'w') as f:
            f.write(self.content)
        snap = snapshot.Snapshot(request.raw_dir, request.downloader)
        snap._files = {'a.txt': {'sha256': self.content, 'num_bytes': 2}}
        snap._problems = {'x': p for p in self.problems}
        snap.save()
        return snap.summary()

    def process(self, raw_dir, build_dir):
        if self.fail_processing:
            raise RuntimeError('broken parser')
        self.processed += 1
        return {'laws': 1}

    def as_source(self):
        return cli.Source(name='test',
                          version='0',
                          processor_version='1',
                          ingest=self.ingest,
                          process=self.process,
                          build_server=lambda data: MCPServer('test'))


class TestUpdate:

    def run(self, tmp_path, fake, *args):
        return cli.main(
            fake.as_source(),
            ['--data-dir', str(tmp_path), 'update', *args])

    def test_update_builds_and_switches(self, tmp_path):
        fake = FakeSource()
        assert self.run(tmp_path, fake) == 0
        data = datadir.DataDir(str(tmp_path))
        assert data.current() == datadir.today()
        assert data.build_info(data.current())['laws'] == 1

    def test_unchanged_download_skips_processing(self, tmp_path):
        fake = FakeSource()
        self.run(tmp_path, fake)
        self.run(tmp_path, fake)
        assert fake.processed == 1

    def test_incomplete_download_keeps_data_in_use(self, tmp_path):
        fake = FakeSource()
        fake.problems = [{'status': 'failed'}]
        assert self.run(tmp_path, fake) == 1
        assert datadir.DataDir(str(tmp_path)).current() is None
        assert self.run(tmp_path, fake, '--allow-partial') == 0

    def test_failed_processing_keeps_data_in_use(self, tmp_path):
        fake = FakeSource()
        data = datadir.DataDir(str(tmp_path))
        make_build(data, '2000-01-01')
        data.set_current('2000-01-01')
        fake.fail_processing = True
        with pytest.raises(RuntimeError):
            self.run(tmp_path, fake)
        assert data.current() == '2000-01-01'
        assert data.build_dates() == ['2000-01-01']

    def test_serve_starts_without_data(self, tmp_path):
        started = []

        class FakeServer:

            def run(self, transport, **_):
                started.append(transport)

        source = dataclasses.replace(FakeSource().as_source(),
                                     build_server=lambda data: FakeServer())
        assert cli.main(source, ['--data-dir', str(tmp_path), 'serve']) == 0
        assert started == ['stdio']

    def test_tools_without_data_say_so(self, tmp_path):
        stores = law.StoreProvider(datadir.DataDir(str(tmp_path)),
                                   lambda build_dir: None)
        with pytest.raises(ToolError, match='No data yet'):
            stores.get(None)
