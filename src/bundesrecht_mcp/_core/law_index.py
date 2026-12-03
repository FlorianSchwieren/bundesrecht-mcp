"""The SQLite index of a law build, with full-text search over every norm.

Every law server writes its build with Writer and serves it with
SqliteLawStore, so search behaves the same in every jurisdiction.
"""

import dataclasses
import hashlib
import os
import re
import sqlite3

from bundesrecht_mcp._core import law

INDEX_FILE = 'index.sqlite'
_MAX_QUERY_TERMS = 20

_SCHEMA = """
CREATE TABLE laws (
  law_id TEXT PRIMARY KEY,
  abbreviation TEXT NOT NULL,
  title TEXT NOT NULL,
  enacted TEXT NOT NULL,
  amendment_note TEXT NOT NULL,
  notes TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  source_sha256 TEXT NOT NULL,
  retrieved_at TEXT NOT NULL
);
CREATE TABLE norms (
  law_id TEXT NOT NULL REFERENCES laws(law_id),
  key TEXT NOT NULL,
  label TEXT NOT NULL,
  title TEXT NOT NULL,
  section TEXT NOT NULL,
  position INTEGER NOT NULL,
  text TEXT NOT NULL,
  law TEXT NOT NULL,
  UNIQUE (law_id, key)
);
-- External content: the index refers to the norms table instead of storing
-- every text a second time.
CREATE VIRTUAL TABLE norms_fts USING fts5(
  law, label, title, text,
  content = 'norms', content_rowid = 'rowid',
  tokenize = 'unicode61 remove_diacritics 2'
);
"""


@dataclasses.dataclass(frozen=True)
class ParsedLaw:
    """A law with its norms in document order, as a parser returns it."""
    info: law.LawInfo
    norms: list[law.Norm]

    def fingerprint(self) -> str:
        """Returns a hash of the law's text, ignoring metadata such as dates."""
        digest = hashlib.sha256()
        for norm in self.norms:
            digest.update(f'{norm.label}\0{norm.title}\0{norm.text}\n'.encode())
        return digest.hexdigest()


class Writer:
    """Writes the index of a new build."""

    def __init__(self, build_dir: str):
        self._db = sqlite3.connect(os.path.join(build_dir, INDEX_FILE))
        self._db.executescript(_SCHEMA)

    def add(self, parsed: ParsedLaw, source_sha256: str,
            retrieved_at: str) -> None:
        """Adds one law and its norms."""
        info = parsed.info
        self._db.execute('INSERT INTO laws VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                         (info.law_id, info.abbreviation, info.title,
                          info.enacted, info.amendment_note, info.notes,
                          parsed.fingerprint(), source_sha256, retrieved_at))
        # Searchable with every norm, so 'DSGVO Auskunft' finds Art. 15 GDPR.
        law_name = f'{info.abbreviation} {info.title} {info.law_id}'
        for norm in parsed.norms:
            self._db.execute(
                'INSERT INTO norms VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (norm.law_id, norm.key, norm.label, norm.title, norm.section,
                 norm.position, norm.text, law_name))

    def close(self) -> None:
        """Builds the full-text index and closes the file."""
        self._db.execute("INSERT INTO norms_fts(norms_fts) VALUES ('rebuild')")
        self._db.execute("INSERT INTO norms_fts(norms_fts) VALUES ('optimize')")
        self._db.commit()
        self._db.close()


def to_match_query(query: str, any_term: bool = False) -> str | None:
    """Turns free text into a safe FTS5 query with every word as a prefix.

    Args:
      query: Free text from the agent.
      any_term: Match norms with any of the words instead of all of them.
    """
    terms = re.findall(r'\w+', query)[:_MAX_QUERY_TERMS]
    joiner = ' OR ' if any_term else ' '
    return joiner.join(f'"{term}"*' for term in terms) or None


class SqliteLawStore:
    """LawStore over the index of one build, opened read-only."""

    def __init__(self, build_dir: str):
        path = os.path.join(build_dir, INDEX_FILE)
        self._db = sqlite3.connect(f'file:{path}?mode=ro',
                                   uri=True,
                                   check_same_thread=False)

    def search(self,
               query: str,
               limit: int,
               law_id: str | None = None) -> list[law.SearchHit]:
        """Returns norms with all words of the query, or, if there are none,
        the best norms with any of them: an agent's words, such as 'DSGVO',
        need not all occur in the official text."""
        hits = self._search(to_match_query(query), limit, law_id)
        if not hits:
            hits = self._search(to_match_query(query, any_term=True), limit,
                                law_id)
        return hits

    def _search(self, match: str | None, limit: int,
                law_id: str | None) -> list[law.SearchHit]:
        if match is None:
            return []
        sql = ("SELECT n.law_id, n.key, n.label, n.title, l.title, "
               "snippet(norms_fts, 3, '[', ']', ' … ', 24) "
               "FROM norms_fts "
               "JOIN norms n ON n.rowid = norms_fts.rowid "
               "JOIN laws l ON l.law_id = n.law_id "
               "WHERE norms_fts MATCH ?")
        params: list = [match]
        if law_id is not None:
            sql += ' AND n.law_id = ?'
            params.append(law_id)
        sql += ' ORDER BY bm25(norms_fts, 3.0, 5.0, 4.0, 1.0) LIMIT ?'
        params.append(limit)
        return [law.SearchHit(*row) for row in self._db.execute(sql, params)]

    def get_law(self, law_id: str) -> law.LawInfo | None:
        row = self._db.execute(
            'SELECT law_id, abbreviation, title, enacted, amendment_note, notes '
            'FROM laws WHERE law_id = ?', (law_id,)).fetchone()
        return law.LawInfo(*row) if row else None

    def list_norms(self, law_id: str) -> list[law.NormRef]:
        return [
            law.NormRef(*row) for row in self._db.execute(
                'SELECT law_id, key, label, title, section, position FROM norms '
                'WHERE law_id = ? ORDER BY position', (law_id,))
        ]

    def get_norm(self, law_id: str, key: str) -> law.Norm | None:
        row = self._db.execute(
            'SELECT law_id, key, label, title, section, position, text '
            'FROM norms WHERE law_id = ? AND key = ?',
            (law_id, key)).fetchone()
        return law.Norm(*row) if row else None

    def fingerprint(self, law_id: str) -> str | None:
        row = self._db.execute('SELECT fingerprint FROM laws WHERE law_id = ?',
                               (law_id,)).fetchone()
        return row[0] if row else None

    def law_count(self) -> int:
        return self._db.execute('SELECT COUNT(*) FROM laws').fetchone()[0]

    def catalog(self) -> list[tuple[str, str, str]]:
        """Returns (law_id, abbreviation, title) for every law, by law_id."""
        return list(
            self._db.execute(
                'SELECT law_id, abbreviation, title FROM laws ORDER BY law_id'))
