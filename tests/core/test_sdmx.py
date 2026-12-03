"""Tests for reading SDMX structure and generic data messages."""

import pathlib

import pytest
from defusedxml import DTDForbidden, EntitiesForbidden

from bundesrecht_mcp._core import sdmx
from bundesrecht_mcp._core import tables

STRUCTURE = (pathlib.Path(__file__).parent / 'testdata' /
             'structure.xml').read_bytes()

GENERIC = b"""<?xml version="1.0" ?>
<message:GenericData xmlns:message="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message" xmlns:generic="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/data/generic">
<message:Header><message:ID>X</message:ID></message:Header>
<message:DataSet>
<generic:Series><generic:SeriesKey><generic:Value id="FREQ" value="M"/><generic:Value id="ITEM" value="UMLR"/></generic:SeriesKey>
<generic:Attributes><generic:Value id="BBK_TITLE" value="Umlaufsrendite"/></generic:Attributes>
<generic:Obs><generic:ObsDimension value="2026-11"/><generic:ObsValue value="2.5"/></generic:Obs></generic:Series>
<generic:Series><generic:SeriesKey><generic:Value id="FREQ" value="A"/><generic:Value id="ITEM" value="HYPO"/></generic:SeriesKey></generic:Series>
</message:DataSet></message:GenericData>"""


def test_parse_dataflows_falls_back_between_languages():
    flows = sdmx.parse_dataflows(STRUCTURE)
    assert flows[0] == sdmx.Dataflow('TESTFLOW', 'Zinssätze', 'Interest rates',
                                     'TEST_DSD', 'Renditen am Kapitalmarkt.',
                                     '')
    assert (flows[1].name, flows[1].name_en) == ('Only English', 'Only English')


def test_parse_structure():
    structure = sdmx.parse_structure(STRUCTURE)
    assert [d.component_id for d in structure.dimensions] == ['FREQ', 'ITEM']
    freq = structure.dimensions[0]
    assert (freq.label, freq.label_en,
            freq.codelist_id) == ('Periodizität', 'Frequency', 'CL_FREQ')
    assert structure.codes_for(structure.dimensions[1])[0] == tables.Code(
        'UMLR', 'Umlaufsrendite', 'Yield on debt securities outstanding')
    assert structure.time_dimension == 'TIME_PERIOD'
    assert [a.component_id for a in structure.attributes
           ] == ['OBS_STATUS', 'BBK_TITLE']
    assert structure.codes_for(structure.attributes[1]) == []


def test_parse_structure_without_data_structure():
    with pytest.raises(ValueError):
        sdmx.parse_structure(
            b'<m:Structure xmlns:m="http://www.sdmx.org/resources/sdmxml/'
            b'schemas/v2_1/message"/>')


def test_iter_generic_series(tmp_path):
    path = tmp_path / 'data.xml'
    path.write_bytes(GENERIC)
    series = list(sdmx.iter_generic_series(str(path)))
    assert series == [
        sdmx.Series([('FREQ', 'M'), ('ITEM', 'UMLR')],
                    {'BBK_TITLE': 'Umlaufsrendite'}),
        sdmx.Series([('FREQ', 'A'), ('ITEM', 'HYPO')], {}),
    ]


def test_entities_are_refused(tmp_path):
    evil = b'<!DOCTYPE d [<!ENTITY x "y">]><d>&x;</d>'
    with pytest.raises((EntitiesForbidden, DTDForbidden)):
        sdmx.parse_dataflows(evil)
    path = tmp_path / 'evil.xml'
    path.write_bytes(evil)
    with pytest.raises((EntitiesForbidden, DTDForbidden)):
        list(sdmx.iter_generic_series(str(path)))
