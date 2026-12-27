"""Synthetic FlgNet regressions for explicit unconnected terminals (issue #13)."""

import pytest

from simaticml_decoder import emit, fold, parse


def _decode(node, wires):
    doc = parse.parse_document(f"""
        <Document><Engineering version="V16"/>
          <SW.Blocks.FC ID="1">
            <AttributeList><Name>Lab</Name><ProgrammingLanguage>LAD</ProgrammingLanguage></AttributeList>
            <ObjectList><SW.Blocks.CompileUnit ID="2" CompositionName="CompileUnits">
              <AttributeList><NetworkSource>
                <FlgNet xmlns="http://www.siemens.com/automation/Openness/SW/NetworkSource/FlgNet/v4">
                  <Parts>
                    <Access Scope="GlobalVariable" UId="10">
                      <Symbol><Component Name="Run"/></Symbol>
                    </Access>
                    <Access Scope="GlobalVariable" UId="11">
                      <Symbol><Component Name="Result"/></Symbol>
                    </Access>
                    {node}
                  </Parts>
                  <Wires>{wires}</Wires>
                </FlgNet>
              </NetworkSource><ProgrammingLanguage>LAD</ProgrammingLanguage></AttributeList>
            </SW.Blocks.CompileUnit></ObjectList>
          </SW.Blocks.FC>
        </Document>""")
    block = fold.fold_block(doc)
    return emit.emit_scl(block), emit.emit_sidecar(block)


_FB = """
    <Call UId="20"><CallInfo Name="Drive" BlockType="FB">
      <Instance Scope="GlobalVariable" UId="21"><Component Name="Drive_DB"/></Instance>
      <Parameter Name="Start" Section="Input" Type="Bool"/>
      <Parameter Name="Speed" Section="Input" Type="Real"/>
      <Parameter Name="Hold" Section="Input" Type="Bool"/>
      <Parameter Name="State" Section="InOut" Type="Int"/>
      <Parameter Name="Done" Section="Output" Type="Bool"/>
    </CallInfo></Call>"""


def test_opencon_fb_inputs_are_omitted_but_traceable():
    scl, side = _decode(
        _FB,
        """
        <Wire UId="30"><IdentCon UId="10"/><NameCon UId="20" Name="Start"/></Wire>
        <Wire UId="31"><OpenCon UId="12"/><NameCon UId="20" Name="Speed"/></Wire>
        <Wire UId="32"><OpenCon UId="13"/><NameCon UId="20" Name="Hold"/></Wire>
        <Wire UId="33"><NameCon UId="20" Name="Done"/><OpenCon UId="14"/></Wire>""",
    )
    assert '"Drive_DB"(Start := "Run");' in scl
    assert "UNHANDLED" not in scl
    assert side["warnings"] == []
    assert side["networks"][0]["unconnected_inputs"] == [
        {"uid": "20", "pin": "Speed", "open_con_uid": "12"},
        {"uid": "20", "pin": "Hold", "open_con_uid": "13"},
    ]
    assert side["trace"]["1:20"] == "call FB Drive"
    assert set(side["xref"]) == {'"Run"'}


def test_openbranch_still_reports_an_unterminated_branch():
    scl, side = _decode(_FB, '<Wire UId="30"><Openbranch/><NameCon UId="20" Name="Speed"/></Wire>')
    assert "Speed := (* (!) UNHANDLED open branch (UId 20) *)" in scl
    assert "open branch" in side["warnings"][0]
    assert "unconnected_inputs" not in side["networks"][0]


@pytest.mark.parametrize("open_first", [False, True])
def test_opencon_cannot_silently_supersede_a_connected_input(open_first):
    connected = '<Wire UId="30"><IdentCon UId="10"/><NameCon UId="20" Name="Start"/></Wire>'
    unused = '<Wire UId="31"><OpenCon UId="12"/><NameCon UId="20" Name="Start"/></Wire>'
    scl, side = _decode(_FB, unused + connected if open_first else connected + unused)
    assert "Start := (* (!) UNHANDLED conflicting input wires (UId 20) *)" in scl
    assert "unconnected_inputs" not in side["networks"][0]
    assert len(side["warnings"]) == 1
    assert "Start" in side["warnings"][0] and "OpenCon" in side["warnings"][0]


@pytest.mark.parametrize(
    ("node", "pin", "expected"),
    [
        (
            '<Call UId="20"><CallInfo Name="Calc" BlockType="FC">'
            '<Parameter Name="x" Section="Input" Type="Int"/></CallInfo></Call>',
            "x",
            "x :=",
        ),
        (_FB, "State", "State :="),
        (_FB, "unknown", "unknown :="),
        (_FB, "en", "IF"),
        (_FB.replace("</Call>", '<Negated Name="Hold"/></Call>'), "Hold", "Hold := NOT"),
        ('<Part Name="TON" UId="20"/>', "PT", "PT :="),
    ],
)
def test_opencon_is_explicit_when_omission_is_not_known_to_be_valid(node, pin, expected):
    wire = f'<Wire UId="30"><OpenCon UId="12"/><NameCon UId="20" Name="{pin}"/></Wire>'
    scl, side = _decode(node, wire)
    assert f"{expected} (* unconnected input (UId 20) *)" in scl
    assert len(side["warnings"]) == 1
    assert pin in side["warnings"][0] and "unconnected" in side["warnings"][0]
    assert side["networks"][0]["unconnected_inputs"][0]["pin"] == pin


def test_opencon_does_not_drop_an_arithmetic_operand():
    scl, side = _decode(
        '<Part Name="Add" UId="20"/>',
        """
        <Wire UId="30"><IdentCon UId="10"/><NameCon UId="20" Name="in1"/></Wire>
        <Wire UId="31"><OpenCon UId="12"/><NameCon UId="20" Name="in2"/></Wire>
        <Wire UId="32"><NameCon UId="20" Name="out"/><IdentCon UId="11"/></Wire>""",
    )
    assert '"Result" := "Run" + (* unconnected input (UId 20) *);' in scl
    assert "in2" in side["warnings"][0]
