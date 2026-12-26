"""Which references project mode finds, and what each one resolves to.

Array members and the instance DB of a UDT exist in the committed V21 corpus. SCL
calls, instance DBs of function blocks and system instance DBs do not, so those cases
use small XML documents written here.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

import pytest

from simaticml_decoder import parse
from simaticml_decoder.project import index_simaticml_project
from simaticml_decoder.project_model import (
    ArtifactKind,
    ArtifactOrigin,
    DiagnosticCode,
    ProjectIndex,
    ProjectLimits,
    SourceLocation,
)
from simaticml_decoder.project_xml import _artifact_origin, extract_block_references

CORPUS = Path(__file__).resolve().parent / "fixtures" / "SimaticML"

_INTERFACE_NS = "http://www.siemens.com/automation/Openness/SW/Interface/v5"
_SCL_NS = "http://www.siemens.com/automation/Openness/SW/NetworkSource/StructuredText/v4"


def _members(*datatypes: str) -> str:
    members = "".join(
        f'<Member Name="m{i}" Datatype="{datatype.replace(chr(34), "&quot;")}" />'
        for i, datatype in enumerate(datatypes)
    )
    return (
        f'<Interface><Sections xmlns="{_INTERFACE_NS}"><Section Name="Static">'
        f"{members}</Section></Sections></Interface>"
    )


def _scl(body: str) -> str:
    return (
        '<ObjectList><SW.Blocks.CompileUnit ID="1" CompositionName="CompileUnits"><AttributeList>'
        f'<NetworkSource><StructuredText xmlns="{_SCL_NS}">{body}</StructuredText></NetworkSource>'
        "<ProgrammingLanguage>SCL</ProgrammingLanguage></AttributeList>"
        "</SW.Blocks.CompileUnit></ObjectList>"
    )


def _export(element: str, name: str, *, attributes: str = "", objects: str = "") -> str:
    return (
        '<Document><Engineering version="V21" />'
        f'<{element} ID="0"><AttributeList>{attributes}<Name>{name}</Name></AttributeList>'
        f"{objects}</{element}></Document>"
    )


def _index(tmp_path: Path, files: dict[str, str]) -> ProjectIndex:
    for relative_path, text in files.items():
        path = tmp_path / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return index_simaticml_project(tmp_path, (), ProjectLimits())


def _edges(index: ProjectIndex) -> list[tuple[str, str, str]]:
    return [(edge.source.name, edge.target.name, edge.kind.value) for edge in index.edges]


# --------------------------------------------------------------------------- #
# The committed corpus                                                        #
# --------------------------------------------------------------------------- #


def test_corpus_arrays_and_instance_db_are_connected():
    index = index_simaticml_project(CORPUS, (), ProjectLimits())

    edges = _edges(index)
    assert ("HMI_Counters_DB", "UDT_WORK_CNT", "udt") in edges
    assert ("HMI_DB", "UDT_Device", "udt") in edges
    assert ("HMI_Settings_DB", "UDT_Settings", "udt") in edges
    assert len(edges) == 16
    assert not [d for d in index.diagnostics if d.code is DiagnosticCode.UNRESOLVED_REFERENCE]


# --------------------------------------------------------------------------- #
# Member types                                                                #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "datatype",
    [
        '"Motor"',
        'Array[1..2] of "Motor"',
        'Array[0.."MAX_MOTORS"] of "Motor"',
        'Array[0..1, 0.."MAX_MOTORS"] of "Motor"',
        'Array[*] of "Motor"',
    ],
)
def test_member_type_refers_to_the_named_udt(tmp_path, datatype):
    index = _index(
        tmp_path,
        {
            "PLC_1/Data.xml": _export("SW.Blocks.GlobalDB", "Data", attributes=_members(datatype)),
            "PLC_1/Motor.xml": _export("SW.Types.PlcStruct", "Motor", attributes=_members("Int")),
        },
    )

    assert _edges(index) == [("Data", "Motor", "udt")]
    assert index.diagnostics == ()


@pytest.mark.parametrize("datatype", ["Int", "Array[1..2] of Int", 'Array[0.."MAX"] of Int'])
def test_elementary_member_type_is_not_a_reference(tmp_path, datatype):
    index = _index(
        tmp_path,
        {"PLC_1/Data.xml": _export("SW.Blocks.GlobalDB", "Data", attributes=_members(datatype))},
    )

    assert index.edges == ()
    assert index.diagnostics == ()


def test_member_type_can_name_a_function_block(tmp_path):
    index = _index(
        tmp_path,
        {
            "PLC_1/Line.xml": _export("SW.Blocks.FB", "Line", attributes=_members('"Conveyor"')),
            "PLC_1/Conveyor.xml": _export("SW.Blocks.FB", "Conveyor"),
        },
    )

    assert _edges(index) == [("Line", "Conveyor", "block")]
    assert index.diagnostics == ()


def test_member_type_does_not_name_a_function(tmp_path):
    index = _index(
        tmp_path,
        {
            "PLC_1/Line.xml": _export("SW.Blocks.FB", "Line", attributes=_members('"Scale"')),
            "PLC_1/Scale.xml": _export("SW.Blocks.FC", "Scale"),
        },
    )

    assert index.edges == ()
    (diagnostic,) = index.diagnostics
    assert diagnostic.code is DiagnosticCode.UNRESOLVED_REFERENCE
    assert diagnostic.message == "no udt or function block artifact named 'Scale' could be found"


def test_member_type_that_is_both_a_udt_and_a_function_block_is_ambiguous(tmp_path):
    index = _index(
        tmp_path,
        {
            "PLC_1/Line.xml": _export("SW.Blocks.FB", "Line", attributes=_members('"Conveyor"')),
            "PLC_1/Conveyor.xml": _export("SW.Blocks.FB", "Conveyor"),
            "PLC_1/ConveyorType.xml": _export("SW.Types.PlcStruct", "Conveyor"),
        },
    )

    assert index.edges == ()
    assert [d.code for d in index.diagnostics] == [DiagnosticCode.AMBIGUOUS_REFERENCE]


# --------------------------------------------------------------------------- #
# SCL calls                                                                   #
# --------------------------------------------------------------------------- #

_HELPER_CALL = '<Access Scope="Call" UId="21"><CallInfo UId="22" Name="Helper" BlockType="FC" /></Access>'


@pytest.mark.parametrize(
    "body",
    [
        _HELPER_CALL,
        # As an argument of another user block.
        '<Access Scope="Call" UId="30"><CallInfo UId="31" Name="Helper" BlockType="FC">'
        f'<Parameter Name="x">{_HELPER_CALL}</Parameter></CallInfo></Access>',
        # As an argument of a system instruction.
        '<Access Scope="Call" UId="30"><Instruction UId="31" Name="ABS">'
        f"<NamelessParameter>{_HELPER_CALL}</NamelessParameter></Instruction></Access>",
        # As an array index.
        '<Access Scope="LocalVariable" UId="30"><Symbol><Component Name="values">'
        f"{_HELPER_CALL}</Component></Symbol></Access>",
    ],
    ids=["statement", "block argument", "instruction argument", "array index"],
)
def test_scl_call_refers_to_the_called_block(tmp_path, body):
    index = _index(
        tmp_path,
        {
            "PLC_1/Caller.xml": _export("SW.Blocks.FC", "Caller", objects=_scl(body)),
            "PLC_1/Helper.xml": _export("SW.Blocks.FC", "Helper"),
        },
    )

    assert set(_edges(index)) == {("Caller", "Helper", "block")}
    assert "22" in {edge.location.element_id for edge in index.edges}
    assert index.diagnostics == ()


def test_nested_scl_calls_are_each_reported_once():
    body = (
        '<Access Scope="Call" UId="30"><CallInfo UId="31" Name="Outer" BlockType="FC">'
        f'<Parameter Name="x">{_HELPER_CALL}</Parameter></CallInfo></Access>'
    )
    document = parse.parse_bytes(
        _export("SW.Blocks.FC", "Caller", objects=_scl(body)).encode("utf-8")
    )

    requests = extract_block_references(document, SourceLocation(PurePosixPath("Caller.xml")))

    assert [(r.source.element_id, r.requested_name) for r in requests] == [
        ("31", "Outer"),
        ("22", "Helper"),
    ]


def test_scl_system_instruction_is_not_a_reference(tmp_path):
    body = '<Access Scope="Call" UId="30"><Instruction UId="31" Name="PEEK_BOOL" /></Access>'
    index = _index(
        tmp_path, {"PLC_1/Caller.xml": _export("SW.Blocks.FC", "Caller", objects=_scl(body))}
    )

    assert index.edges == ()
    assert index.diagnostics == ()


def test_scl_call_without_a_block_name_is_reported(tmp_path):
    body = '<Access Scope="Call" UId="30"><CallInfo UId="31" BlockType="FB" /></Access>'
    index = _index(
        tmp_path, {"PLC_1/Caller.xml": _export("SW.Blocks.FC", "Caller", objects=_scl(body))}
    )

    (diagnostic,) = index.diagnostics
    assert diagnostic.code is DiagnosticCode.UNRESOLVED_REFERENCE
    assert diagnostic.message == "the export does not name the block called here"
    assert diagnostic.location.element_id == "31"


def test_scl_multi_instance_gives_one_edge_for_member_and_call(tmp_path):
    body = (
        '<Access Scope="Call" UId="30"><CallInfo UId="31" Name="Conveyor" BlockType="FB">'
        '<Instance Scope="LocalVariable"><Component Name="m0" /></Instance></CallInfo></Access>'
    )
    index = _index(
        tmp_path,
        {
            "PLC_1/Line.xml": _export(
                "SW.Blocks.FB", "Line", attributes=_members('"Conveyor"'), objects=_scl(body)
            ),
            "PLC_1/Conveyor.xml": _export("SW.Blocks.FB", "Conveyor"),
        },
    )

    assert _edges(index) == [("Line", "Conveyor", "block")]
    assert index.edges[0].location.element_id == "31"


# --------------------------------------------------------------------------- #
# Instance DBs                                                                #
# --------------------------------------------------------------------------- #


def _instance_db(name: str, of_type: str = "", system: str = "") -> str:
    attributes = f"<InstanceOfName>{name}</InstanceOfName>"
    if of_type:
        attributes += f"<InstanceOfType>{of_type}</InstanceOfType>"
    if system:
        attributes += f"<OfSystemLibElement>{system}</OfSystemLibElement>"
    return _export("SW.Blocks.InstanceDB", "Instance", attributes=attributes)


@pytest.mark.parametrize("of_type", ["FB", ""])
def test_instance_db_refers_to_its_function_block(tmp_path, of_type):
    index = _index(
        tmp_path,
        {
            "PLC_1/Instance.xml": _instance_db("Conveyor", of_type),
            "PLC_1/Conveyor.xml": _export("SW.Blocks.FB", "Conveyor"),
        },
    )

    assert _edges(index) == [("Instance", "Conveyor", "block")]
    assert index.diagnostics == ()


def test_instance_db_with_a_missing_function_block_is_unresolved(tmp_path):
    index = _index(
        tmp_path,
        {
            "PLC_1/Instance.xml": _instance_db("Conveyor", "FB"),
            "PLC_1/Conveyor.xml": _export("SW.Types.PlcStruct", "Conveyor"),
        },
    )

    assert index.edges == ()
    assert [d.code for d in index.diagnostics] == [DiagnosticCode.UNRESOLVED_REFERENCE]


def test_system_instance_db_is_not_a_reference(tmp_path):
    index = _index(
        tmp_path, {"PLC_1/Instance.xml": _instance_db("IEC_TIMER", "FB", system="IEC_TIMER")}
    )

    assert index.edges == ()
    assert index.diagnostics == ()


# --------------------------------------------------------------------------- #
# Origin                                                                      #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("path", "origin"),
    [
        ("PLC_1/Program blocks/Main.xml", ArtifactOrigin.USER),
        ("Packaging line/Program blocks/Main.xml", ArtifactOrigin.USER),
        ("Types/Blocks/AnalogInput.xml", ArtifactOrigin.PROJECT_LIBRARY),
        ("Main.xml", ArtifactOrigin.UNKNOWN),
    ],
)
def test_origin_follows_the_top_level_folder(path, origin):
    assert _artifact_origin(PurePosixPath(path)) is origin


def test_edge_kind_is_the_kind_of_the_target(tmp_path):
    index = _index(
        tmp_path,
        {
            "PLC_1/Line.xml": _export(
                "SW.Blocks.FB", "Line", attributes=_members('Array[1..2] of "Conveyor"')
            ),
            "PLC_1/Conveyor.xml": _export("SW.Blocks.FB", "Conveyor"),
        },
    )

    assert [edge.kind for edge in index.edges] == [ArtifactKind.BLOCK]
