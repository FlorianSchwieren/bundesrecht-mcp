"""Checks that a store implements its interface.

Call these from a server's own tests with a store built from its test data.
They raise AssertionError, so they work with unittest and pytest alike.
"""

from bundesrecht_mcp._core import law
from bundesrecht_mcp._core import tables


def check_law_store(store: law.LawStore, *, law_id: str, key: str,
                    search_term: str) -> None:
    """Checks a LawStore against the law interface.

    Args:
      store: The store to check.
      law_id: A law the store contains.
      key: A norm of that law with text.
      search_term: A word that occurs in that law.
    """
    info = store.get_law(law_id)
    assert info is not None and info.law_id == law_id, 'get_law failed'
    assert info.title, 'law without title'
    assert store.get_law('no-such-law') is None, 'unknown law must be None'
    assert store.law_count() >= 1, 'law_count must count the law'

    refs = store.list_norms(law_id)
    keys = [ref.key for ref in refs]
    assert key in keys, f'{key} missing from list_norms'
    assert len(keys) == len(set(keys)), 'norm keys must be unique in a law'
    positions = [ref.position for ref in refs]
    assert positions == sorted(positions), 'norms must be in document order'

    norm = store.get_norm(law_id, key)
    assert norm is not None and norm.text.strip(), 'get_norm returned no text'
    assert store.get_norm(law_id,
                          'no-such-key') is None, ('unknown norm must be None')

    hits = store.search(search_term, 3)
    assert len(hits) <= 3, 'search must respect limit'
    assert any(hit.law_id == law_id for hit in hits), 'search found nothing'
    assert all(
        hit.law_id == law_id for hit in store.search(search_term, 3, law_id)), (
            'search must respect law_id')
    for hostile in ('"', '") OR (', 'NEAR(a b)', '*', '', '   '):
        assert isinstance(store.search(hostile, 3),
                          list), (f'search must not fail on {hostile!r}')

    fingerprint = store.fingerprint(law_id)
    assert fingerprint and fingerprint == store.fingerprint(law_id), (
        'fingerprint must be stable')
    assert store.fingerprint('no-such-law') is None


def check_table_store(store: tables.TableStore, *, table_id: str, column: str,
                      search_term: str) -> None:
    """Checks a TableStore against the tables interface.

    Args:
      store: The store to check.
      table_id: An available table the store contains.
      column: A dimension column of that table with at least one code.
      search_term: A word in that table's title or code labels.
    """
    info = store.get_table(table_id)
    assert info is not None and info.table_id == table_id, 'get_table failed'
    assert info.title, 'table without title'
    assert info.status == tables.AVAILABLE, 'table must be available'
    assert info.row_count > 0 and info.time_start, 'table without rows'
    assert store.get_table('no-such-table') is None
    assert store.table_count() >= 1

    columns = store.columns(table_id)
    kinds = [c.kind for c in columns]
    assert kinds.count(tables.TIME) == 1 and kinds.count(
        tables.VALUE) == 1, ('a table needs one time and one value column')
    assert column in [c.name for c in columns], f'{column} missing'
    codes, total = store.codes(table_id, column, None, 0, 1000)
    assert codes and total == len(codes) == store.code_count(table_id, column)
    assert store.codes(table_id, column, None, 0, 1)[0] == codes[:1], 'paging'

    hits = store.search(search_term, 3)
    assert len(hits) <= 3, 'search must respect limit'
    assert any(hit.table_id == table_id for hit in hits), 'search found nothing'
    for hostile in ('"', '") OR (', 'NEAR(a b)', '*', '', '   '):
        assert isinstance(store.search(hostile, 3),
                          list), (f'search must not fail on {hostile!r}')
        assert isinstance(
            store.codes(table_id, column, hostile, 0, 3)[0],
            list), f'codes must not fail on {hostile!r}'

    name = tables.sql_name(table_id)
    result = store.query(f'SELECT count(*) AS n FROM {name}', 10)
    assert result.rows == [[info.row_count]], 'count must match row_count'
    assert result.tables == [table_id], 'query must report the tables used'
    assert len(store.query(f'SELECT * FROM {name}', 1).rows) <= 1
    for forbidden in (f'DROP VIEW {name}', f'SELECT 1; DROP VIEW {name}',
                      f"COPY {name} TO 'x.csv'",
                      "SELECT * FROM read_csv('/etc/passwd')", "ATTACH 'x.db'",
                      'SET enable_external_access = true', 'INSTALL httpfs',
                      'SELECT * FROM no_such_table'):
        try:
            store.query(forbidden, 1)
        except tables.QueryError:
            continue
        raise AssertionError(f'query must refuse {forbidden!r}')
    assert store.query(f'SELECT count(*) FROM {name}',
                       1).rows == [[info.row_count]
                                  ], 'the table must survive refused statements'

    fingerprint = store.fingerprint(table_id)
    assert fingerprint and fingerprint == store.fingerprint(table_id)
    assert store.fingerprint('no-such-table') is None
