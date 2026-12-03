"""Downloads public files politely and without changing them.

The Downloader adds the following to a plain HTTP request:
  - robots.txt is checked before every request, following RFC 9309. A
    disallowed URL is reported as blocked and never fetched.
  - A minimum delay between requests to the same host, raised to the host's
    Crawl-delay when it asks for more.
  - Retries with backoff for HTTP 429 and 5xx, honouring Retry-After.
  - Conditional requests with ETag and Last-Modified, so an unchanged file is
    not downloaded again.
  - A size limit that is checked while streaming.
  - Atomic writes: a file only appears under its final name when it is complete.

Only https URLs are accepted. Files are stored as served and never extracted or
executed.

Some APIs take their parameters as a POST form and a key in a request header.
download() sends a form as POST; extra headers are sent but never logged or
returned, so a key stays out of logs and snapshot records.
"""

import hashlib
import logging
import os
import time
import urllib.parse
from typing import Callable, NamedTuple

import requests

from bundesrecht_mcp._core import robots

logger = logging.getLogger(__name__)

STATUS_DOWNLOADED = 'downloaded'
STATUS_NOT_MODIFIED = 'not_modified'
STATUS_BLOCKED_BY_ROBOTS = 'blocked_by_robots'
STATUS_TOO_LARGE = 'too_large'
STATUS_FAILED = 'failed'

_RETRYABLE_HTTP_CODES = frozenset([429, 500, 502, 503, 504])
_CHUNK_BYTES = 1024 * 1024
_MAX_RETRY_AFTER_SECS = 300
_MAX_CRAWL_DELAY_SECS = 120


class DownloadResult(NamedTuple):
    """Outcome of one download attempt."""
    url: str
    status: str
    num_bytes: int = 0
    sha256: str = ''
    content_type: str = ''
    last_modified: str = ''
    etag: str = ''
    error: str = ''


class Downloader:
    """Downloads URLs to files while respecting each host's limits."""

    def __init__(self,
                 user_agent: str,
                 host_delay_secs: float = 1.0,
                 retries: int = 3,
                 retry_secs: float = 5.0,
                 timeout_secs: int = 120,
                 session: requests.Session | None = None,
                 sleep_fn: Callable[[float], None] = time.sleep):
        """Creates a Downloader.

        Args:
          user_agent: Value of the User-Agent header and name used for robots.txt.
          host_delay_secs: Minimum seconds between requests to the same host.
          retries: Number of retries after the first attempt.
          retry_secs: Base delay for the exponential backoff between retries.
          timeout_secs: Timeout for connecting and for each read.
          session: Optional requests session, for example a fake one in tests.
          sleep_fn: Function used to wait, replaceable in tests.
        """
        self._user_agent = user_agent
        self._host_delay_secs = host_delay_secs
        self._retries = retries
        self._retry_secs = retry_secs
        self._timeout_secs = timeout_secs
        self._session = session or requests.Session()
        self._sleep_fn = sleep_fn
        self._robots: dict[str, robots.RobotRules | None] = {}
        self._crawl_delays: dict[str, float] = {}
        self._last_request_time: dict[str, float] = {}

    def _wait_for_host(self, host: str) -> None:
        """Waits until the host may receive the next request."""
        delay = max(self._host_delay_secs, self._crawl_delays.get(host, 0))
        last_time = self._last_request_time.get(host)
        if last_time is not None:
            remaining = delay - (time.monotonic() - last_time)
            if remaining > 0:
                self._sleep_fn(remaining)
        self._last_request_time[host] = time.monotonic()

    def _get_robots(self, url: str) -> robots.RobotRules | None:
        """Returns the rules of robots.txt for the URL's host.

        Returns:
          The rules, or None if robots.txt could not be retrieved because of a
          server or network error. Callers must treat None as disallowed. A 4xx
          response means there are no rules, which allows everything.
        """
        parts = urllib.parse.urlsplit(url)
        origin = f'{parts.scheme}://{parts.netloc}'
        if origin in self._robots:
            return self._robots[origin]
        rules = None
        try:
            self._wait_for_host(parts.netloc)
            response = self._session.get(
                f'{origin}/robots.txt',
                headers={'User-Agent': self._user_agent},
                timeout=self._timeout_secs)
            if response.status_code < 400:
                rules = robots.RobotRules(response.text, self._user_agent)
            elif response.status_code < 500:
                rules = robots.RobotRules('', self._user_agent)
        except requests.RequestException as e:
            logger.warning('Could not read robots.txt of %s: %s', origin, e)
        if rules is not None and rules.crawl_delay is not None:
            self._crawl_delays[parts.netloc] = min(rules.crawl_delay,
                                                   _MAX_CRAWL_DELAY_SECS)
        self._robots[origin] = rules
        return rules

    def is_allowed(self, url: str) -> bool:
        """Returns True if robots.txt permits fetching the URL."""
        rules = self._get_robots(url)
        return rules is not None and rules.is_allowed(url)

    def download(self,
                 url: str,
                 output_path: str,
                 max_bytes: int | None = None,
                 etag: str = '',
                 last_modified: str = '',
                 form: dict[str, str] | None = None,
                 headers: dict[str, str] | None = None) -> DownloadResult:
        """Downloads a URL to a file.

        Args:
          url: The https URL to download.
          output_path: Path of the file to create.
          max_bytes: Maximum file size. A larger file is discarded.
          etag: ETag of an earlier copy, to skip an unchanged file.
          last_modified: Last-Modified of an earlier copy, for the same purpose.
          form: Parameters sent as a POST form (urlencoded); None sends a GET.
          headers: Extra request headers, such as an API key. Never logged.

        Returns:
          A DownloadResult. Failures are reported in the result and don't raise,
          so one broken file can't stop a long run.
        """
        if urllib.parse.urlsplit(url).scheme != 'https':
            return DownloadResult(url, STATUS_FAILED, error='URL is not https')
        if not self.is_allowed(url):
            return DownloadResult(url, STATUS_BLOCKED_BY_ROBOTS)
        extra_headers = dict(headers or {})
        if etag:
            extra_headers['If-None-Match'] = etag
        if last_modified:
            extra_headers['If-Modified-Since'] = last_modified
        try:
            response = self._request_with_retries(url, extra_headers, form)
            try:
                if response.status_code == 304:
                    return DownloadResult(url,
                                          STATUS_NOT_MODIFIED,
                                          etag=etag,
                                          last_modified=last_modified)
                response.raise_for_status()
                return self._save_response(url, response, output_path,
                                           max_bytes)
            finally:
                response.close()
        except (requests.RequestException, OSError) as e:
            logger.warning('Failed to download %s: %s', url, e)
            return DownloadResult(url, STATUS_FAILED, error=str(e)[:500])

    def _request_with_retries(
            self,
            url: str,
            extra_headers: dict[str, str],
            form: dict[str, str] | None = None) -> requests.Response:
        """Returns the streaming response, retrying temporary failures."""
        host = urllib.parse.urlsplit(url).netloc
        headers = {
            'User-Agent': self._user_agent,
            # Keeps a .gz file compressed exactly as the source serves it.
            'Accept-Encoding': 'identity',
            **extra_headers,
        }
        attempt = 0
        while True:
            self._wait_for_host(host)
            try:
                if form is None:
                    response = self._session.get(url,
                                                 headers=headers,
                                                 stream=True,
                                                 timeout=self._timeout_secs)
                else:
                    response = self._session.post(url,
                                                  data=form,
                                                  headers=headers,
                                                  stream=True,
                                                  timeout=self._timeout_secs)
                if (response.status_code not in _RETRYABLE_HTTP_CODES or
                        attempt >= self._retries):
                    return response
                delay = self._get_retry_delay(response, attempt)
                response.close()
            except requests.RequestException:
                if attempt >= self._retries:
                    raise
                delay = self._retry_secs * 2**attempt
            logger.info('Retrying %s in %.0f seconds', url, delay)
            self._sleep_fn(delay)
            attempt += 1

    def _get_retry_delay(self, response: requests.Response,
                         attempt: int) -> float:
        """Returns the wait before a retry, preferring the server's Retry-After."""
        retry_after = response.headers.get('Retry-After', '')
        if retry_after.isdigit():
            return min(float(retry_after), _MAX_RETRY_AFTER_SECS)
        return self._retry_secs * 2**attempt

    def _save_response(self, url: str, response: requests.Response,
                       output_path: str,
                       max_bytes: int | None) -> DownloadResult:
        """Streams a response to output_path through a temporary file."""
        declared = response.headers.get('Content-Length', '')
        if max_bytes is not None and declared.isdigit() and int(
                declared) > max_bytes:
            return DownloadResult(url,
                                  STATUS_TOO_LARGE,
                                  num_bytes=int(declared),
                                  error=f'Larger than {max_bytes} bytes')
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        part_path = f'{output_path}.part'
        digest = hashlib.sha256()
        num_bytes = 0
        try:
            with open(part_path, 'wb') as part_file:
                for chunk in response.iter_content(_CHUNK_BYTES):
                    num_bytes += len(chunk)
                    if max_bytes is not None and num_bytes > max_bytes:
                        return DownloadResult(
                            url,
                            STATUS_TOO_LARGE,
                            num_bytes=num_bytes,
                            error=f'Larger than {max_bytes} bytes')
                    digest.update(chunk)
                    part_file.write(chunk)
            os.replace(part_path, output_path)
        finally:
            if os.path.exists(part_path):
                os.remove(part_path)
        return DownloadResult(
            url,
            STATUS_DOWNLOADED,
            num_bytes=num_bytes,
            sha256=digest.hexdigest(),
            content_type=response.headers.get('Content-Type', ''),
            last_modified=response.headers.get('Last-Modified', ''),
            etag=response.headers.get('ETag', ''))
