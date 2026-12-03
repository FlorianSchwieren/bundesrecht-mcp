"""Reads SDMX 2.1 structure and generic data messages (SDMX-ML).

SDMX is how central banks and statistics offices (Bundesbank, Eurostat, ECB,
OECD, IMF) describe their tables:

  - A dataflow is a published table; it points to a data structure.
  - A data structure lists the dimensions in key order (FREQ, GEO, UNIT ...),
    the time dimension and the attributes. Each component names a concept
    (its label) and usually a codelist (its allowed codes).
  - A codelist gives each code a name, often in several languages.
  - A generic data message lists series: the series key (one value per
    dimension), the series attributes (title, unit ...) and observations.

Only what the tables need is read: names in German and English, the
dimension order and the codes with labels. Messages are parsed with defusedxml,
and generic data messages incrementally, since they can be large.
"""

import dataclasses
from collections.abc import Iterator

from defusedxml import ElementTree as SafeET

from bundesrecht_mcp._core import tables

_MESSAGE = '{http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message}'
_STRUCTURE = '{http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure}'
_COMMON = '{http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common}'
_GENERIC = '{http://www.sdmx.org/resources/sdmxml/schemas/v2_1/data/generic}'
_XML_LANG = '{http://www.w3.org/XML/1998/namespace}lang'


@dataclasses.dataclass(frozen=True)
class Dataflow:
    """A published table and the data structure it uses."""
    flow_id: str
    name: str
    name_en: str
    structure_id: str
    description: str = ''
    description_en: str = ''


@dataclasses.dataclass(frozen=True)
class Component:
    """A dimension or attribute of a data structure."""
    component_id: str
    label: str
    label_en: str
    codelist_id: str


@dataclasses.dataclass(frozen=True)
class Structure:
    """A data structure with the codelists it refers to.

    Attributes:
      dimensions: The dimensions in series key order, without time.
      time_dimension: The id of the time dimension, usually TIME_PERIOD.
      attributes: The attributes.
      codelists: Codes with labels, by codelist id.
    """
    dimensions: list[Component]
    time_dimension: str
    attributes: list[Component]
    codelists: dict[str, list[tables.Code]]

    def codes_for(self, component: Component) -> list[tables.Code]:
        """Returns the codes of a component's codelist, if the message has it."""
        return self.codelists.get(component.codelist_id, [])


@dataclasses.dataclass(frozen=True)
class Series:
    """One series of a generic data message, without its observations."""
    key: list[tuple[str, str]]
    attributes: dict[str, str]


def clean(text: str) -> str:
    """Returns text with runs of whitespace as single spaces; some sources pad
    names to fixed widths."""
    return ' '.join(text.split())


def names(element, tag: str = 'Name') -> tuple[str, str]:
    """Returns an element's German and English common:Name (or Description).

    Either falls back to the other, then to any language, so a table without
    a German title still gets one.
    """
    by_lang = {}
    for child in element.findall(f'{_COMMON}{tag}'):
        by_lang.setdefault(child.get(_XML_LANG, ''), clean(child.text or ''))
    any_name = next(iter(by_lang.values()), '')
    german = by_lang.get('de') or by_lang.get('en') or any_name
    english = by_lang.get('en') or ''
    return german, english


def parse_dataflows(data: bytes) -> list[Dataflow]:
    """Returns the dataflows of a structure message, in message order."""
    root = SafeET.fromstring(data)
    flows = []
    for flow in root.iter(f'{_STRUCTURE}Dataflow'):
        ref = flow.find(f'{_STRUCTURE}Structure/Ref')
        name, name_en = names(flow)
        description, description_en = names(flow, 'Description')
        flows.append(
            Dataflow(flow_id=flow.get('id', ''),
                     name=name,
                     name_en=name_en,
                     structure_id=ref.get('id', '') if ref is not None else '',
                     description=description,
                     description_en=description_en))
    return flows


def parse_structure(data: bytes) -> Structure:
    """Returns the first data structure of a structure message.

    Raises:
      ValueError: The message contains no data structure.
    """
    root = SafeET.fromstring(data)
    concepts = {}
    for scheme in root.iter(f'{_STRUCTURE}ConceptScheme'):
        for concept in scheme.findall(f'{_STRUCTURE}Concept'):
            label = names(concept)
            concepts[(scheme.get('id'), concept.get('id'))] = label
            concepts.setdefault((None, concept.get('id')), label)
    codelists = {}
    for codelist in root.iter(f'{_STRUCTURE}Codelist'):
        codelists[codelist.get('id', '')] = [
            tables.Code(code.get('id', ''), *names(code))
            for code in codelist.findall(f'{_STRUCTURE}Code')
        ]
    structure = root.find(f'.//{_STRUCTURE}DataStructure')
    if structure is None:
        raise ValueError('No DataStructure in the message')

    def component(element) -> Component:
        concept = element.find(f'{_STRUCTURE}ConceptIdentity/Ref')
        label = ('', '')
        if concept is not None:
            label = concepts.get(
                (concept.get('maintainableParentID'), concept.get('id')),
                concepts.get((None, concept.get('id')), ('', '')))
        enum = element.find(f'{_STRUCTURE}LocalRepresentation/'
                            f'{_STRUCTURE}Enumeration/Ref')
        return Component(element.get('id', ''), label[0], label[1],
                         enum.get('id', '') if enum is not None else '')

    # The series key follows the position attribute, not document order.
    # Attribute relationships refer to dimensions too, so only the direct
    # children of the lists count.
    found = structure.findall(f'.//{_STRUCTURE}DimensionList/'
                              f'{_STRUCTURE}Dimension')
    ordered = sorted(enumerate(found),
                     key=lambda item: int(item[1].get('position') or item[0]))
    dimensions = [component(d) for _, d in ordered]
    time = structure.find(f'.//{_STRUCTURE}DimensionList/'
                          f'{_STRUCTURE}TimeDimension')
    attributes = [
        component(a) for a in structure.findall(
            f'.//{_STRUCTURE}AttributeList/{_STRUCTURE}Attribute')
    ]
    return Structure(dimensions=dimensions,
                     time_dimension=time.get('id', 'TIME_PERIOD')
                     if time is not None else 'TIME_PERIOD',
                     attributes=attributes,
                     codelists=codelists)


def iter_generic_series(path: str) -> Iterator[Series]:
    """Yields the series of a generic data message file, one at a time.

    Observations are skipped and every element is freed after use, so files
    of any size need little memory.
    """
    for _, element in SafeET.iterparse(path, events=('end',)):
        if element.tag != f'{_GENERIC}Series':
            continue
        key_element = element.find(f'{_GENERIC}SeriesKey')
        key = [(v.get('id', ''), v.get('value', ''))
               for v in key_element.findall(f'{_GENERIC}Value')
              ] if key_element is not None else []
        attributes = {}
        attribute_element = element.find(f'{_GENERIC}Attributes')
        if attribute_element is not None:
            for value in attribute_element.findall(f'{_GENERIC}Value'):
                attributes[value.get('id', '')] = value.get('value', '')
        element.clear()
        yield Series(key, attributes)
