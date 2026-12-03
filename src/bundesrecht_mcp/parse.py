"""Parses the XML archives of gesetze-im-internet.de into laws and norms.

Each archive holds one XML document (DTD gii-norm 1.01): a sequence of <norm>
elements. The first carries the law's metadata, structural ones carry a
<gliederungseinheit> (part, chapter, section), and the rest are the norms
themselves with an <enbez> label such as '§ 1' or 'Anlage 2'.
"""

import re
import xml.etree.ElementTree as ET
import zipfile

from defusedxml import ElementTree as SafeET
from bundesrecht_mcp._core import law
from bundesrecht_mcp._core import law_index

_MAX_XML_BYTES = 200 * 1024 * 1024


def parse_zip(path: str, law_id: str) -> law_index.ParsedLaw:
    """Parses one downloaded xml.zip.

    Raises:
      ValueError: The archive holds no XML document or one that is too large.
    """
    with zipfile.ZipFile(path) as archive:
        names = [n for n in archive.namelist() if n.lower().endswith('.xml')]
        if len(names) != 1:
            raise ValueError(f'Expected one XML file, found {len(names)}')
        if archive.getinfo(names[0]).file_size > _MAX_XML_BYTES:
            raise ValueError('XML file too large')
        return parse_xml(archive.read(names[0]), law_id)


def parse_xml(data: bytes, law_id: str) -> law_index.ParsedLaw:
    """Parses the XML of one law."""
    root = SafeET.fromstring(data)
    norm_elements = root.findall('norm')
    if not norm_elements:
        raise ValueError('No norms in document')

    info = None
    sections: list[tuple[int, str]] = []
    pending: list[tuple[str, str, str, str]] = []
    for index, element in enumerate(norm_elements):
        metadata = element.find('metadaten')
        if metadata is None:
            continue
        label = _clean(_text_of(metadata.find('enbez')))
        unit = metadata.find('gliederungseinheit')
        if index == 0 and not label and unit is None:
            info = _law_info(law_id, metadata, element)
            continue
        if unit is not None:
            _update_sections(sections, unit)
            continue
        title = _clean(_text_of(metadata.find('titel')))
        text = _norm_text(element)
        if not label:
            if not text:
                continue
            label = title or 'Text'
        pending.append((label, title, ' > '.join(s for _, s in sections), text))

    if info is None:
        abbreviation = _clean(
            _text_of(norm_elements[0].find('metadaten/jurabk')))
        info = law.LawInfo(law_id, abbreviation or law_id, abbreviation or
                           law_id)
    keys = law.unique_keys(label for label, _, _, _ in pending)
    norms = [
        law.Norm(law_id, key, label, title, section, position, text)
        for position, (key, (label, title, section,
                             text)) in enumerate(zip(keys, pending))
    ]
    return law_index.ParsedLaw(info, norms)


def _law_info(law_id: str, metadata: ET.Element,
              element: ET.Element) -> law.LawInfo:
    abbreviation = (_clean(_text_of(metadata.find('amtabk'))) or
                    _clean(_text_of(metadata.find('jurabk'))) or law_id)
    title = (_clean(_text_of(metadata.find('langue'))) or
             _clean(_text_of(metadata.find('kurzue'))) or abbreviation)
    stand = '; '.join(
        _clean(f'{_text_of(s.find("standtyp"))}: '
               f'{_text_of(s.find("standkommentar"))}')
        for s in metadata.findall('standangabe'))
    notes = _render_block(element.find('textdaten/fussnoten/Content'))
    return law.LawInfo(law_id=law_id,
                       abbreviation=abbreviation,
                       title=title,
                       enacted=_clean(
                           _text_of(metadata.find('ausfertigung-datum'))),
                       amendment_note=stand,
                       notes=notes)


def _update_sections(sections: list[tuple[int, str]], unit: ET.Element) -> None:
    """Keeps the stack of enclosing parts, chapters and sections current."""
    number = _clean(_text_of(unit.find('gliederungskennzahl')))
    level = max(1, len(number) // 3)
    name = _clean(f'{_text_of(unit.find("gliederungsbez"))} '
                  f'{_text_of(unit.find("gliederungstitel"))}')
    while sections and sections[-1][0] >= level:
        sections.pop()
    if name:
        sections.append((level, name))


def _norm_text(element: ET.Element) -> str:
    text = _render_block(element.find('textdaten/text/Content'))
    footnotes = _render_block(element.find('textdaten/fussnoten/Content'))
    if footnotes:
        text = f'{text}\n\nFußnote: {footnotes}' if text else footnotes
    return text


def _render_block(element: ET.Element | None) -> str:
    if element is None:
        return ''
    text = _render_children(element)
    lines = [re.sub(r'[ \t ]+', ' ', line).strip() for line in text.split('\n')]
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()


def _render_children(element: ET.Element) -> str:
    parts = [_flat(element.text)]
    for child in element:
        parts.append(_render(child))
        parts.append(_flat(child.tail))
    return ''.join(parts)


def _render(element: ET.Element) -> str:
    tag = element.tag
    if tag == 'BR':
        return '\n'
    if tag in ('P', 'Title', 'Footnote'):
        return f'\n\n{_render_children(element).strip()}\n\n'
    if tag == 'DL':
        return f'\n\n{_render_list(element)}\n\n'
    if tag == 'table':
        return f'\n\n{_render_table(element)}\n\n'
    if tag == 'pre':
        return f'\n\n{"".join(element.itertext())}\n\n'
    if tag == 'IMG':
        return f'[Bild: {element.get("SRC") or element.get("src") or ""}]'
    if tag in ('FnR', 'noindex'):
        return ''
    return _render_children(element)


def _render_list(element: ET.Element) -> str:
    lines = []
    label = ''
    for child in element:
        if child.tag == 'DT':
            label = _clean(_render_children(child))
        elif child.tag == 'DD':
            body = _render_block(child)
            first, _, rest = body.partition('\n')
            lines.append(f'{label} {first}'.strip())
            if rest:
                lines.extend(
                    f'   {line}' if line else '' for line in rest.split('\n'))
            label = ''
    return '\n'.join(lines)


def _render_table(element: ET.Element) -> str:
    rows = []
    for row in element.iter('row'):
        cells = [
            _clean(_render_children(entry).replace('\n', ' '))
            for entry in row.findall('entry')
        ]
        if any(cells):
            rows.append(' | '.join(cells))
    return '\n'.join(rows)


def _text_of(element: ET.Element | None) -> str:
    return '' if element is None else ''.join(element.itertext())


def _flat(text: str | None) -> str:
    """Turns the source's hard line breaks inside text into spaces."""
    return (text or '').replace('\r', ' ').replace('\n', ' ')


def _clean(text: str) -> str:
    return re.sub(r'\s+', ' ', text).strip()
