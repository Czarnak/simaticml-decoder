"""Regression assertions for representative committed native exports."""

from __future__ import annotations

import pytest

from simaticml_decoder import emit, fold, ir, parse


def test_inputs_fb_preserves_digital_input_assignments(load_fixture):
    decoded = fold.fold_block(load_fixture("Inputs_FB"))

    assert len(decoded.networks) == 21
    statements = [statement for network in decoded.networks for statement in network.statements]
    assignments = [statement for statement in statements if isinstance(statement, ir.Assign)]
    assert len(assignments) == 15  # 14 coils and the memory bit of the reset edge
    assert "#ResetEdge" in [statement.target.name for statement in assignments]
    assert assignments[0].target.name == '"InputValues_DB".InputsDigital.EmergencyStop'
    assert all(not statement.is_latch for statement in assignments)
    assert '"InputValues_DB".InputsDigital.EmergencyStop :=' in emit.emit_scl(decoded)


def test_analog_input_keeps_its_scl_network(load_fixture):
    decoded = fold.fold_block(load_fixture("AnalogInput"))

    assert len(decoded.networks) == 1
    text = decoded.networks[0].scl_text
    assert text.startswith("REGION Choose input\n\n    #tempRegValue := #analogValue;\n")
    assert "#processValue := #Settings.Scaling.Multiplier * INT_TO_REAL(IN := #tempRegValue);" in text


@pytest.mark.parametrize(
    ("xml", "sd"),
    [
        ("Types/Blocks/AnalogInput.xml", "Types/Blocks/AnalogInput.s7dcl"),
        (
            "PLC_1/Program blocks/200_Alarms/AlarmsContainer.xml",
            "PLC_1/Program blocks/200_Alarms/AlarmsContainer.s7dcl",
        ),
    ],
)
def test_native_scl_matches_the_simatic_sd_export(project_fixture_root, xml, sd):
    """The same block exported as SIMATIC SD holds the SCL as plain text."""
    document = parse.parse_file(str(project_fixture_root / "SimaticML" / xml))
    (text,) = [n.scl_text for n in fold.fold_block(document).networks if n.scl_text]
    export = (project_fixture_root / "SimaticSD" / sd).read_text(encoding="utf-8-sig")
    # SD spells the type of these two generic functions in their name.
    export = export.replace("SCALE_X_REAL(", "SCALE_X(").replace("LIMIT_REAL(", "LIMIT(")

    def lines(source):
        return [line.strip() for line in source.splitlines() if line.strip()]

    expected, actual = lines(export), lines(text)
    start = expected.index(actual[0])
    assert actual == expected[start : start + len(actual)]
    assert expected[start + len(actual)] == "END_NETWORK"
