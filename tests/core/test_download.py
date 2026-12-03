"""Tests for download, robots and snapshot."""

import json
import os

import pytest

from bundesrecht_mcp._core import download
from bundesrecht_mcp._core import robots
from bundesrecht_mcp._core import snapshot
from fakes import FakeResponse, FakeSession

URL = 'https://example.org/data.csv'
ROBOTS_URL = 'https://example.org/robots.txt'
AGENT = 'test-agent/1.0'


def make_downloader(responses):
    responses.setdefault(ROBOTS_URL, [FakeResponse(404)])
    session = FakeSession(responses)
    sleeps = []
    downloader = download.Downloader(AGENT,
                                     host_delay_secs=0,
                                     session=session,
                                     sleep_fn=sleeps.append)
    return downloader, session, sleeps


def test_download_saves_file_and_hash(tmp_path):
    downloader, _, _ = make_downloader({URL: [FakeResponse(body=b'a,b')]})
    output = tmp_path / 'sub' / 'data.csv'
    result = downloader.download(URL, str(output))
    assert result.status == download.STATUS_DOWNLOADED
    assert result.num_bytes == 3
    assert output.read_bytes() == b'a,b'


def test_robots_disallow_prevents_request(tmp_path):
    robots_txt = FakeResponse(body=b'User-agent: *\nDisallow: /data.csv\n')
    downloader, session, _ = make_downloader({
        ROBOTS_URL: [robots_txt],
        URL: [FakeResponse(body=b'a,b')]
    })
    result = downloader.download(URL, str(tmp_path / 'data.csv'))
    assert result.status == download.STATUS_BLOCKED_BY_ROBOTS
    assert not session.requested(URL)


def test_robots_server_error_blocks(tmp_path):
    downloader, session, _ = make_downloader({
        ROBOTS_URL: [FakeResponse(503)],
        URL: [FakeResponse(body=b'a')]
    })
    result = downloader.download(URL, str(tmp_path / 'data.csv'))
    assert result.status == download.STATUS_BLOCKED_BY_ROBOTS
    assert not session.requested(URL)


def test_robots_403_means_no_rules(tmp_path):
    downloader, _, _ = make_downloader({
        ROBOTS_URL: [FakeResponse(403)],
        URL: [FakeResponse(body=b'a')]
    })
    result = downloader.download(URL, str(tmp_path / 'data.csv'))
    assert result.status == download.STATUS_DOWNLOADED


def test_crawl_delay_slows_requests(tmp_path):
    robots_txt = FakeResponse(body=b'User-agent: *\nCrawl-delay: 30\n')
    downloader, _, sleeps = make_downloader({
        ROBOTS_URL: [robots_txt],
        URL: [FakeResponse(body=b'a')]
    })
    downloader.download(URL, str(tmp_path / 'data.csv'))
    assert sleeps and sleeps[-1] > 20


def test_retries_and_honours_retry_after(tmp_path):
    downloader, _, sleeps = make_downloader({
        URL: [
            FakeResponse(429, headers={'Retry-After': '7'}),
            FakeResponse(body=b'ok')
        ]
    })
    result = downloader.download(URL, str(tmp_path / 'data.csv'))
    assert result.status == download.STATUS_DOWNLOADED
    assert 7.0 in sleeps


@pytest.mark.parametrize('body,headers', [(b'x', {
    'Content-Length': '100'
}), (b'x' * 20, {})])
def test_too_large_leaves_no_file(tmp_path, body, headers):
    downloader, _, _ = make_downloader(
        {URL: [FakeResponse(body=body, headers=headers)]})
    result = downloader.download(URL, str(tmp_path / 'data.csv'), max_bytes=10)
    assert result.status == download.STATUS_TOO_LARGE
    assert os.listdir(tmp_path) == []


def test_http_url_is_rejected(tmp_path):
    downloader, session, _ = make_downloader({})
    result = downloader.download('http://example.org/a', str(tmp_path / 'a'))
    assert result.status == download.STATUS_FAILED
    assert session.requests == []


def test_conditional_request_reports_not_modified(tmp_path):
    downloader, session, _ = make_downloader({URL: [FakeResponse(304)]})
    result = downloader.download(URL,
                                 str(tmp_path / 'data.csv'),
                                 etag='"v1"',
                                 last_modified='Mon, 01 Dec 2026 00:00:00 GMT')
    assert result.status == download.STATUS_NOT_MODIFIED
    assert session.requested(URL)[0]['If-None-Match'] == '"v1"'


class TestRobotRules:

    def test_most_specific_allow_wins_over_earlier_disallow(self):
        rules = robots.RobotRules(
            'User-agent: *\nDisallow: /app/\nAllow: /app/download/\n'
            'Crawl-Delay: 5\n', AGENT)
        assert rules.is_allowed('https://a.org/app/download/x.xlsx')
        assert not rules.is_allowed('https://a.org/app/other')
        assert rules.crawl_delay == 5.0

    def test_group_for_other_crawler_does_not_apply(self):
        rules = robots.RobotRules(
            'User-agent: Googlebot\nAllow: /\n\n'
            'User-agent: *\nDisallow: /\n', AGENT)
        assert not rules.is_allowed('https://a.org/rii-toc.xml')

    def test_query_string_and_wildcards(self):
        rules = robots.RobotRules(
            'User-agent: *\nDisallow: /sucheDetailJson\nDisallow: /*.pdf$\n',
            AGENT)
        assert not rules.is_allowed('https://a.org/sucheDetailJson?a=1')
        assert not rules.is_allowed('https://a.org/x/y.pdf')
        assert rules.is_allowed('https://a.org/x/y.pdf.txt')


def test_form_is_posted_and_headers_sent(tmp_path):
    downloader, session, _ = make_downloader({URL: [FakeResponse(body=b'ok')]})
    result = downloader.download(URL,
                                 str(tmp_path / 'a'),
                                 form={'name': 'x'},
                                 headers={'username': 'secret'})
    assert result.status == download.STATUS_DOWNLOADED
    assert session.forms == [(URL, {'name': 'x'})]
    assert session.requested(URL)[0]['username'] == 'secret'
    assert 'secret' not in repr(result)


class TestSnapshot:

    def test_fetch_records_provenance_and_resumes(self, tmp_path):
        downloader, session, _ = make_downloader(
            {URL: [FakeResponse(body=b'abc', headers={'ETag': '"v1"'})]})
        snap = snapshot.Snapshot(str(tmp_path), downloader)
        assert snap.fetch(URL, 'a/data.csv') == download.STATUS_DOWNLOADED
        snap.summary()
        metadata = json.loads((tmp_path / 'snapshot.json').read_text())
        assert metadata['files']['a/data.csv']['etag'] == '"v1"'

        session.requests.clear()
        resumed = snapshot.Snapshot(str(tmp_path), downloader)
        assert resumed.fetch(URL, 'a/data.csv') == snapshot.STATUS_EXISTING
        assert not session.requested(URL)

    def test_unchanged_file_is_linked_from_previous(self, tmp_path):
        downloader, _, _ = make_downloader({
            URL: [
                FakeResponse(body=b'abc', headers={'ETag': '"v1"'}),
                FakeResponse(304)
            ]
        })
        first = tmp_path / '2026-12-01'
        first_snap = snapshot.Snapshot(str(first), downloader)
        first_snap.fetch(URL, 'data.csv')
        first_snap.summary()
        second = tmp_path / '2026-12-02'
        snap = snapshot.Snapshot(str(second),
                                 downloader,
                                 previous_dir=str(first))
        assert snap.fetch(URL, 'data.csv') == download.STATUS_NOT_MODIFIED
        snap.summary()
        assert (second / 'data.csv').read_bytes() == b'abc'
        files = snapshot.load_metadata(str(second))['files']
        assert files['data.csv']['sha256'] == snapshot.load_metadata(
            str(first))['files']['data.csv']['sha256']

    def test_reuse_previous_without_request(self, tmp_path):
        downloader, session, _ = make_downloader(
            {URL: [FakeResponse(body=b'abc')]})
        first = tmp_path / '2026-12-01'
        first_snap = snapshot.Snapshot(str(first), downloader)
        first_snap.fetch(URL, 'data.csv')
        first_snap.summary()
        second = tmp_path / '2026-12-02'
        snap = snapshot.Snapshot(str(second),
                                 downloader,
                                 previous_dir=str(first))
        assert snap.previous_record('data.csv')['num_bytes'] == 3
        assert snap.reuse_previous(URL, 'data.csv')
        assert len(session.requested(URL)) == 1
        assert not snap.reuse_previous('https://example.org/other', 'x.csv')
        assert not snap.reuse_previous(URL, 'missing.csv')
        snap.summary()
        assert (second / 'data.csv').read_bytes() == b'abc'
        record = snapshot.load_metadata(str(second))['files']['data.csv']
        assert record['retrieved_at'] == snapshot.load_metadata(
            str(first))['files']['data.csv']['retrieved_at']
        assert 'checked_at' in record

    def test_reuse_previous_refuses_old_files(self, tmp_path):
        downloader, _, _ = make_downloader({URL: [FakeResponse(body=b'abc')]})
        first = tmp_path / '2026-12-01'
        first_snap = snapshot.Snapshot(str(first), downloader)
        first_snap.fetch(URL, 'data.csv')
        first_snap.summary()
        metadata = snapshot.load_metadata(str(first))
        metadata['files']['data.csv']['retrieved_at'] = (
            '2026-01-01T00:00:00+00:00')
        (first / snapshot.METADATA_FILE).write_text(json.dumps(metadata))
        snap = snapshot.Snapshot(str(tmp_path / '2026-12-02'),
                                 downloader,
                                 previous_dir=str(first))
        assert not snap.reuse_previous(URL, 'data.csv', max_age_days=7)
        assert snap.reuse_previous(URL, 'data.csv')

    @pytest.mark.parametrize('output',
                             ['../evil', '/etc/evil', 'snapshot.json'])
    def test_unsafe_paths_are_rejected(self, tmp_path, output):
        downloader, _, _ = make_downloader({})
        with pytest.raises(ValueError):
            snapshot.Snapshot(str(tmp_path), downloader).fetch(URL, output)

    def test_limits_stop_new_downloads(self, tmp_path):
        downloader, _, _ = make_downloader({URL: [FakeResponse(body=b'abc')]})
        snap = snapshot.Snapshot(str(tmp_path), downloader, max_files=1)
        assert snap.fetch(URL, 'one.csv') == download.STATUS_DOWNLOADED
        assert snap.fetch(URL, 'two.csv') == snapshot.STATUS_LIMIT_REACHED
        assert snap.summary()['stopped_at_limit']

    def test_unrequested_304_is_a_problem(self, tmp_path):
        downloader, _, _ = make_downloader({URL: [FakeResponse(304)]})
        snap = snapshot.Snapshot(str(tmp_path), downloader)
        assert snap.fetch(URL, 'data.csv') == download.STATUS_FAILED
        assert not (tmp_path / 'data.csv').exists()

    def test_metadata_is_saved_by_summary_not_after_every_file(self, tmp_path):
        downloader, _, _ = make_downloader({URL: [FakeResponse(body=b'abc')]})
        snap = snapshot.Snapshot(str(tmp_path), downloader)
        snap.fetch(URL, 'data.csv')
        assert not (tmp_path / 'snapshot.json').exists()
        assert snap.summary()['num_bytes'] == 3
        assert 'data.csv' in snapshot.load_metadata(str(tmp_path))['files']

    def test_failures_are_recorded_as_problems(self, tmp_path):
        downloader, _, _ = make_downloader({URL: [FakeResponse(500)]})
        downloader._retries = 0
        snap = snapshot.Snapshot(str(tmp_path), downloader)
        assert snap.fetch(URL, 'data.csv') == download.STATUS_FAILED
        assert snap.summary()['problems'][0]['url'] == URL

    def test_form_is_recorded_but_headers_are_not(self, tmp_path):
        downloader, _, _ = make_downloader({URL: [FakeResponse(body=b'abc')]})
        snap = snapshot.Snapshot(str(tmp_path), downloader)
        snap.fetch(URL, 'a.json', form={'name': 'x'}, headers={'key': 'secret'})
        snap.summary()
        text = (tmp_path / 'snapshot.json').read_text()
        assert 'secret' not in text
        assert json.loads(text)['files']['a.json']['form'] == {'name': 'x'}

    def test_previous_file_is_reused_only_for_the_same_form(self, tmp_path):
        downloader, _, _ = make_downloader({URL: [FakeResponse(body=b'abc')]})
        first = snapshot.Snapshot(str(tmp_path / 'one'), downloader)
        first.fetch(URL, 'a.json', form={'name': 'x'})
        first.summary()
        snap = snapshot.Snapshot(str(tmp_path / 'two'),
                                 downloader,
                                 previous_dir=str(tmp_path / 'one'))
        assert not snap.reuse_previous(URL, 'a.json', form={'name': 'y'})
        assert snap.reuse_previous(URL, 'a.json', form={'name': 'x'})

    def test_discard_removes_file_and_can_report_it(self, tmp_path):
        downloader, _, _ = make_downloader({URL: [FakeResponse(body=b'{}')]})
        snap = snapshot.Snapshot(str(tmp_path), downloader)
        snap.fetch(URL, 'a.zip')
        snap.discard('a.zip', 'Not a zip file')
        summary = snap.summary()
        assert not (tmp_path / 'a.zip').exists()
        assert summary['files'] == 0 and summary['num_bytes'] == 0
        assert summary['problems'][0]['error'] == 'Not a zip file'
