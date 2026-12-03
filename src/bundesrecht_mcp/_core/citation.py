"""The citation every tool result carries.

  bundesrecht:bgb/p823@2026-12-03

names the server, the item and the snapshot date, so a statement can be traced
to the exact text the agent read, even after the source changes.
"""


def make(server: str, item: str, snapshot_date: str,
         source_url: str) -> dict[str, str]:
    """Returns the citation of an item in a snapshot."""
    return {
        'id': f'{server}:{item}@{snapshot_date}',
        'snapshot_date': snapshot_date,
        'source_url': source_url,
    }
