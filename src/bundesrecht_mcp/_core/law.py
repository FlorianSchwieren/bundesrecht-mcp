"""The law interface: data model, store protocol and MCP tools.

Every law server (federal, state, EU, foreign) implements LawStore for one
build and calls register_law_tools, so agents use the same tools with the same
parameters and citations whichever jurisdiction they ask about.

A law is identified by its law_id, a norm by its key inside the law: a short,
stable slug of its label, such as 'p823' for '§ 823' or 'art1' for 'Art 1'.
"""

import dataclasses
import re
import unicodedata
from collections.abc import Callable, Iterable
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
MAX_NORMS_PER_PAGE = 500
MAX_CHARS_PER_READ = 20000

_READ_ONLY = builds.READ_ONLY


@dataclasses.dataclass(frozen=True)
class LawInfo:
    """One law or regulation."""
    law_id: str
    abbreviation: str
    title: str
    enacted: str = ''
    amendment_note: str = ''
    notes: str = ''


@dataclasses.dataclass(frozen=True)
class NormRef:
    """A norm's place in its law, without its text."""
    law_id: str
    key: str
    label: str
    title: str
    section: str
    position: int


@dataclasses.dataclass(frozen=True)
class Norm(NormRef):
    """A norm with its text."""
    text: str = ''


@dataclasses.dataclass(frozen=True)
class SearchHit:
    """A norm that matches a search, with a short excerpt."""
    law_id: str
    key: str
    label: str
    title: str
    law_title: str
    snippet: str


class LawStore(Protocol):
    """Read access to the laws of one build."""

    def search(self,
               query: str,
               limit: int,
               law_id: str | None = None) -> list[SearchHit]:
        """Returns the best matching norms, at most limit."""

    def get_law(self, law_id: str) -> LawInfo | None:
        """Returns a law, or None if the build doesn't contain it."""

    def list_norms(self, law_id: str) -> list[NormRef]:
        """Returns the norms of a law in document order."""

    def get_norm(self, law_id: str, key: str) -> Norm | None:
        """Returns a norm with its text, or None if it doesn't exist."""

    def fingerprint(self, law_id: str) -> str | None:
        """Returns a hash of the law's text, which changes when the text does."""

    def law_count(self) -> int:
        """Returns the number of laws in the build."""

    def catalog(self) -> list[tuple[str, str, str]]:
        """Returns (law_id, abbreviation, title) for every law, by law_id."""


def norm_key(label: str) -> str:
    """Returns the key for a norm label, such as 'p823a' for '§ 823a'."""
    text = unicodedata.normalize('NFKC', label).lower()
    text = text.replace('§§', 'pp').replace('§', 'p')
    text = (text.replace('ä',
                         'ae').replace('ö',
                                       'oe').replace('ü',
                                                     'ue').replace('ß', 'ss'))
    text = re.sub(r'[^a-z0-9]+', '', text)
    return text or 'norm'


def unique_keys(labels: Iterable[str]) -> list[str]:
    """Returns one key per label, numbering repeated keys '-2', '-3' and so on."""
    seen: dict[str, int] = {}
    keys = []
    for label in labels:
        key = norm_key(label)
        seen[key] = seen.get(key, 0) + 1
        keys.append(key if seen[key] == 1 else f'{key}-{seen[key]}')
    return keys


# Kept here so callers can go on using law.StoreProvider.
StoreProvider = builds.StoreProvider
register_status_tool = builds.register_status_tool

AsOf = Annotated[
    str | None,
    Field(description=(
        'Date as YYYY-MM-DD. Returns the text as it was known on that date, '
        'from the newest snapshot on or before it. Omit for the latest.'))]
LawId = Annotated[str,
                  Field(
                      description='Law ID from search_law or the law catalog.')]


def register_law_tools(server: MCPServer, *, server_name: str,
                       stores: StoreProvider, law_url: Callable[[str],
                                                                str]) -> None:
    """Adds the standard law tools to a server.

    Args:
      server: The MCP server.
      server_name: Name used in citations, such as 'bundesrecht'.
      stores: Opens the store for a request's date.
      law_url: Returns the public source URL of a law.
    """

    def cite(law_id: str, key: str | None, date: str) -> dict[str, str]:
        item = f'{law_id}/{key}' if key else law_id
        return citation.make(server_name, item, date, law_url(law_id))

    def require_law(store: LawStore, law_id: str, date: str) -> LawInfo:
        info = store.get_law(law_id)
        if info is None:
            raise ToolError(f'No law {law_id!r} in the snapshot of {date}. '
                            'Use search_law to find law IDs.')
        return info

    @server.tool(annotations=_READ_ONLY)
    def search_law(
        query: Annotated[str, Field(description='Words to search for.')],
        law_id: Annotated[
            str | None,
            Field(description='Only search this law. Omit to search all.'
                 )] = None,
        limit: Annotated[int, Field(ge=1, le=MAX_SEARCH_RESULTS)] = 10,
        as_of: AsOf = None,
    ) -> dict[str, Any]:
        """Searches the full text of all norms and returns the best matches.

        Every word must occur, and words match their beginnings, so 'Rente'
        also finds 'Rentenversicherung'. Use get_norm to read a result in full.
        """
        date, store = stores.get(as_of)
        if law_id is not None:
            require_law(store, law_id, date)
        hits = store.search(query, limit, law_id)
        return {
            'as_of':
                date,
            'results': [{
                **dataclasses.asdict(hit), 'citation':
                    cite(hit.law_id, hit.key, date)
            } for hit in hits],
        }

    @server.tool(annotations=_READ_ONLY)
    def get_law(
        law_id: LawId,
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=MAX_NORMS_PER_PAGE)] = 200,
        as_of: AsOf = None,
    ) -> dict[str, Any]:
        """Returns a law's details and its table of contents, page by page.

        Each entry gives the norm key to pass to get_norm.
        """
        date, store = stores.get(as_of)
        info = require_law(store, law_id, date)
        norms = store.list_norms(law_id)
        page = norms[offset:offset + limit]
        return {
            'as_of':
                date,
            'law':
                dataclasses.asdict(info),
            'norms': [{
                'key': n.key,
                'label': n.label,
                'title': n.title,
                'section': n.section,
            } for n in page],
            'total_norms':
                len(norms),
            'next_offset':
                offset + limit if offset + limit < len(norms) else None,
            'citation':
                cite(law_id, None, date),
        }

    @server.tool(annotations=_READ_ONLY)
    def get_norm(
        law_id: LawId,
        key: Annotated[
            str,
            Field(description="Norm key from get_law or search_law, such as "
                  "'p823' for § 823.")],
        offset: Annotated[int, Field(ge=0)] = 0,
        max_chars: Annotated[int, Field(ge=100, le=MAX_CHARS_PER_READ)] = 8000,
        as_of: AsOf = None,
    ) -> dict[str, Any]:
        """Returns the text of one norm, in parts if it is long.

        When next_offset is not null, call again with that offset for the rest.
        """
        date, store = stores.get(as_of)
        require_law(store, law_id, date)
        norm = store.get_norm(law_id, key)
        if norm is None:
            raise ToolError(f'No norm {key!r} in {law_id!r} in the snapshot of '
                            f'{date}. Use get_law for the keys.')
        text = norm.text[offset:offset + max_chars]
        end = offset + len(text)
        return {
            'as_of': date,
            'law_id': law_id,
            'key': norm.key,
            'label': norm.label,
            'title': norm.title,
            'section': norm.section,
            'text': text,
            'total_chars': len(norm.text),
            'next_offset': end if end < len(norm.text) else None,
            'citation': cite(law_id, norm.key, date),
        }

    @server.tool(annotations=_READ_ONLY)
    def list_versions(law_id: LawId) -> dict[str, Any]:
        """Lists the snapshot dates on which a law's text changed.

        Pass a date to as_of in the other tools to read that version. Only
        changes between snapshots taken by this server are known.
        """
        versions = []
        last = None
        for date, store in stores.all():
            fingerprint = store.fingerprint(law_id)
            if fingerprint is not None and fingerprint != last:
                versions.append({'as_of': date, 'fingerprint': fingerprint})
            last = fingerprint
        if not versions:
            raise ToolError(f'No law {law_id!r} in any snapshot.')
        return {'law_id': law_id, 'versions': versions}


def law_status(data: datadir.DataDir, source: str) -> dict[str, Any]:
    """Returns the content of a law server's source_status tool."""
    current = data.current()
    builds = []
    for date in data.build_dates():
        info = data.build_info(date)
        builds.append({
            'as_of': date,
            'laws': info.get('laws'),
            'norms': info.get('norms'),
            'parse_problems': len(info.get('problems', [])),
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
            builds,
        'download_problems':
            download_problems[:20],
        'download_problem_count':
            len(download_problems),
        'note': ('Snapshots are this server\'s own downloads. Earlier versions '
                 'of a law are unknown unless a snapshot captured them.'),
    }


def register_law_resources(server: MCPServer, *, server_name: str,
                           stores: StoreProvider, law_url: Callable[[str], str],
                           readme: Callable[[], str]) -> None:
    """Adds the standard resources of a law server.

      <server_name>://readme                 the source's README
      <server_name>://laws                   catalog of the latest build (TSV)
      law://<server_name>/{law_id}/{key}     one norm as Markdown
    """

    @server.resource(f'{server_name}://readme',
                     mime_type='text/markdown',
                     description='The source, its definitions and known gaps.')
    def source_readme() -> str:
        return readme()

    @server.resource(f'{server_name}://laws',
                     mime_type='text/tab-separated-values',
                     description='Every law in the latest snapshot: '
                     'law_id, abbreviation and title.')
    def catalog() -> str:
        _, current = stores.get(None)
        rows = ['law_id\tabbreviation\ttitle']
        rows += ['\t'.join(row) for row in current.catalog()]
        return '\n'.join(rows) + '\n'

    @server.resource(f'law://{server_name}/{{law_id}}/{{key}}',
                     mime_type='text/markdown',
                     description='One norm of the latest snapshot as Markdown.')
    def norm(law_id: str, key: str) -> str:
        date, current = stores.get(None)
        found = current.get_norm(law_id, key)
        if found is None:
            raise ResourceError(f'No norm {key!r} in {law_id!r}.')
        info = current.get_law(law_id)
        cite = citation.make(server_name, f'{law_id}/{key}', date,
                             law_url(law_id))
        return (
            f'# {info.abbreviation} {found.label} {found.title}'.rstrip() +
            f'\n\n{found.text}\n\nZitat: {cite["id"]} ({cite["source_url"]})\n')
