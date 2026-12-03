"""Library to read robots.txt according to RFC 9309.

Python's urllib.robotparser applies the first matching rule. RFC 9309 applies the
most specific one, so the standard library wrongly refuses a URL allowed by
'Allow: /app/download/' after 'Disallow: /app/'. This library also reads
Crawl-delay, which isn't part of the RFC but is a limit a site asks for.
"""

import re
import urllib.parse
from typing import List, NamedTuple, Optional, Tuple


class _Group(NamedTuple):
    agents: List[str]
    rules: List[Tuple[bool, str]]
    crawl_delay: Optional[float]


def _parse_groups(text: str) -> List[_Group]:
    """Returns the groups of a robots.txt, each with its agents and rules."""
    groups: List[_Group] = []
    agents: List[str] = []
    rules: List[Tuple[bool, str]] = []
    crawl_delay = None
    in_agent_lines = False
    for line in text.splitlines():
        name, separator, value = line.split('#', 1)[0].partition(':')
        if not separator:
            continue
        name, value = name.strip().lower(), value.strip()
        if name == 'user-agent':
            if not in_agent_lines:
                if agents:
                    groups.append(_Group(agents, rules, crawl_delay))
                agents, rules, crawl_delay = [], [], None
            agents.append(value.lower())
            in_agent_lines = True
            continue
        if name in ('allow', 'disallow'):
            in_agent_lines = False
            if value:
                rules.append((name == 'allow', value))
        elif name == 'crawl-delay':
            in_agent_lines = False
            try:
                crawl_delay = float(value)
            except ValueError:
                pass
    if agents:
        groups.append(_Group(agents, rules, crawl_delay))
    return groups


def _matches(pattern: str, path: str) -> bool:
    """Returns True if a rule's path pattern matches, with * and $ wildcards."""
    end_anchored = pattern.endswith('$')
    body = pattern[:-1] if end_anchored else pattern
    regex = '.*'.join(re.escape(part) for part in body.split('*'))
    return re.match(regex + ('$' if end_anchored else ''), path) is not None


class RobotRules:
    """The rules of one robots.txt for one user agent."""

    def __init__(self, text: str, user_agent: str):
        """Selects the groups that apply to the user agent.

        Args:
          text: Content of the robots.txt.
          user_agent: The crawler's name; a version such as '/1.0' is ignored.
        """
        token = user_agent.split('/')[0].strip().lower()
        groups = _parse_groups(text)
        selected = [group for group in groups if token in group.agents]
        if not selected:
            selected = [group for group in groups if '*' in group.agents]
        self._rules = [rule for group in selected for rule in group.rules]
        delays = [
            group.crawl_delay
            for group in selected
            if group.crawl_delay is not None
        ]
        self.crawl_delay = max(delays) if delays else None

    def is_allowed(self, url: str) -> bool:
        """Returns True if the most specific matching rule allows the URL.

        The longest pattern wins, and Allow wins a tie.
        """
        parts = urllib.parse.urlsplit(url)
        path = parts.path or '/'
        if parts.query:
            path = f'{path}?{parts.query}'
        best = (-1, True)
        for allow, pattern in self._rules:
            if _matches(pattern, path) and (len(pattern), allow) > best:
                best = (len(pattern), allow)
        return best[1]
