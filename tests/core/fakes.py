"""Test doubles shared by the tests."""

import requests

from bundesrecht_mcp._core import law


class FakeResponse:

    def __init__(self, status_code=200, body=b'', headers=None):
        self.status_code = status_code
        self.body = body
        self.headers = headers or {}
        self.text = body.decode('utf-8')

    def iter_content(self, _):
        yield self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))

    def close(self):
        pass


class FakeSession:
    """Returns queued responses per URL, repeating the last one."""

    def __init__(self, responses):
        self.responses = responses
        self.requests = []
        self.forms = []

    def get(self, url, headers=None, **_):
        self.requests.append((url, headers or {}))
        queue = self.responses.get(url)
        if not queue:
            return FakeResponse(404)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def post(self, url, data=None, headers=None, **kwargs):
        self.forms.append((url, data))
        return self.get(url, headers=headers, **kwargs)

    def requested(self, url):
        return [h for u, h in self.requests if u == url]


class DictLawStore:
    """A LawStore over in-memory norms, for testing the law tools."""

    def __init__(self, laws: dict[str, tuple[law.LawInfo, list[law.Norm]]]):
        self._laws = laws

    def search(self, query, limit, law_id=None):
        words = [w.lower() for w in query.split() if w.isalnum()]
        if not words:
            return []
        hits = []
        for info, norms in self._laws.values():
            if law_id is not None and info.law_id != law_id:
                continue
            for norm in norms:
                if all(w in norm.text.lower() for w in words):
                    hits.append(
                        law.SearchHit(info.law_id, norm.key, norm.label,
                                      norm.title, info.title, norm.text[:50]))
        return hits[:limit]

    def get_law(self, law_id):
        return self._laws[law_id][0] if law_id in self._laws else None

    def list_norms(self, law_id):
        return [
            law.NormRef(n.law_id, n.key, n.label, n.title, n.section,
                        n.position)
            for n in self._laws.get(law_id, (None, []))[1]
        ]

    def get_norm(self, law_id, key):
        for norm in self._laws.get(law_id, (None, []))[1]:
            if norm.key == key:
                return norm
        return None

    def fingerprint(self, law_id):
        if law_id not in self._laws:
            return None
        return str(hash(tuple(n.text for n in self._laws[law_id][1])))

    def catalog(self):
        return sorted((info.law_id, info.abbreviation, info.title)
                      for info, _ in self._laws.values())

    def law_count(self):
        return len(self._laws)


def make_store(text_823='Wer vorsätzlich oder fahrlässig das Leben verletzt.'):
    """Returns a store with one small law."""
    info = law.LawInfo('bgb', 'BGB', 'Bürgerliches Gesetzbuch')
    norms = [
        law.Norm('bgb', 'p1', '§ 1', 'Beginn der Rechtsfähigkeit', 'Buch 1', 0,
                 'Die Rechtsfähigkeit des Menschen beginnt.'),
        law.Norm('bgb', 'p823', '§ 823', 'Schadensersatzpflicht', 'Buch 2', 1,
                 text_823),
    ]
    return DictLawStore({'bgb': (info, norms)})
