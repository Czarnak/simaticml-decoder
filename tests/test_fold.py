"""Unit tests for fold — model.* -> ir.* (the wire-graph folding).

Networks are built by hand from model objects so the folding is exercised
without any XML or fixture dependency.
"""

from __future__ import annotations

import pytest

from simaticml_decoder import emit, expr, fold, instructions, ir, model
from simaticml_decoder.instructions import Category
from simaticml_decoder.model import Endpoint
from simaticml_decoder.model import EndpointKind as EK
from simaticml_decoder.model import Wire


def _net(parts, accesses, wires, index=1):
    flg = model.FlgNet(accesses=accesses, parts=parts, calls={}, wires=wires)
    return model.Network(index=index, language=model.Language.LAD, source=flg)


def _sym(uid, name):
    return model.Access(
        uid=uid, scope="LocalVariable", operand=model.Symbol([model.Component(name=name)])
    )


def _pr():
    return Endpoint(kind=EK.POWERRAIL)


def _ic(uid):
    return Endpoint(kind=EK.IDENT_CON, uid=uid)


def _nc(uid, pin):
    return Endpoint(kind=EK.NAME_CON, uid=uid, pin=pin)


def test_contact_drives_coil():
    parts = {"1": model.Part(uid="1", name="Contact"), "2": model.Part(uid="2", name="Coil")}
    accesses = {"10": _sym("10", "a"), "11": _sym("11", "y")}
    wires = [
        Wire(uid="w1", endpoints=[_pr(), _nc("1", "in")]),
        Wire(uid="w2", endpoints=[_ic("10"), _nc("1", "operand")]),
        Wire(uid="w3", endpoints=[_nc("1", "out"), _nc("2", "in")]),
        Wire(uid="w4", endpoints=[_ic("11"), _nc("2", "operand")]),
    ]
    logic = fold.fold_network(_net(parts, accesses, wires))
    assert len(logic.statements) == 1
    stmt = logic.statements[0]
    assert isinstance(stmt, ir.Assign)
    assert stmt.target.name == "#y"
    assert isinstance(stmt.value, ir.VarRef) and stmt.value.name == "#a"
    assert stmt.is_latch is False


def test_negated_contact_is_not():
    parts = {
        "1": model.Part(uid="1", name="Contact", negated_pins=["operand"]),
        "2": model.Part(uid="2", name="Coil"),
    }
    accesses = {"10": _sym("10", "a"), "11": _sym("11", "y")}
    wires = [
        Wire(uid="w1", endpoints=[_pr(), _nc("1", "in")]),
        Wire(uid="w2", endpoints=[_ic("10"), _nc("1", "operand")]),
        Wire(uid="w3", endpoints=[_nc("1", "out"), _nc("2", "in")]),
        Wire(uid="w4", endpoints=[_ic("11"), _nc("2", "operand")]),
    ]
    stmt = fold.fold_network(_net(parts, accesses, wires)).statements[0]
    assert isinstance(stmt.value, ir.Not)
    assert stmt.value.operand.name == "#a"


def test_or_junction_is_nary_or():
    parts = {
        "1": model.Part(uid="1", name="Contact"),
        "2": model.Part(uid="2", name="Contact"),
        "3": model.Part(uid="3", name="O"),
        "4": model.Part(uid="4", name="Coil"),
    }
    accesses = {"10": _sym("10", "a"), "11": _sym("11", "b"), "12": _sym("12", "y")}
    wires = [
        Wire(uid="w1", endpoints=[_pr(), _nc("1", "in")]),
        Wire(uid="w2", endpoints=[_ic("10"), _nc("1", "operand")]),
        Wire(uid="w3", endpoints=[_pr(), _nc("2", "in")]),
        Wire(uid="w4", endpoints=[_ic("11"), _nc("2", "operand")]),
        Wire(uid="w5", endpoints=[_nc("1", "out"), _nc("3", "in1")]),
        Wire(uid="w6", endpoints=[_nc("2", "out"), _nc("3", "in2")]),
        Wire(uid="w7", endpoints=[_nc("3", "out"), _nc("4", "in")]),
        Wire(uid="w8", endpoints=[_ic("12"), _nc("4", "operand")]),
    ]
    stmt = fold.fold_network(_net(parts, accesses, wires)).statements[0]
    assert isinstance(stmt.value, ir.Or)
    assert sorted(o.name for o in stmt.value.operands) == ["#a", "#b"]


def _feedback_network(contact, coil):
    """(#start OR contact) -> coil. Only feedback from that coil marks a latch."""
    parts = {
        "1": model.Part(uid="1", name="Contact"),
        "2": model.Part(uid="2", name="Contact"),
        "3": model.Part(uid="3", name="O"),
        "4": model.Part(uid="4", name="Coil"),
    }
    accesses = {"10": _sym("10", "start"), contact.uid: contact, coil.uid: coil}
    wires = [
        Wire(uid="w1", endpoints=[_pr(), _nc("1", "in")]),
        Wire(uid="w2", endpoints=[_ic("10"), _nc("1", "operand")]),
        Wire(uid="w3", endpoints=[_pr(), _nc("2", "in")]),
        Wire(uid="w4", endpoints=[_ic(contact.uid), _nc("2", "operand")]),
        Wire(uid="w5", endpoints=[_nc("1", "out"), _nc("3", "in1")]),
        Wire(uid="w6", endpoints=[_nc("2", "out"), _nc("3", "in2")]),
        Wire(uid="w7", endpoints=[_nc("3", "out"), _nc("4", "in")]),
        Wire(uid="w8", endpoints=[_ic(coil.uid), _nc("4", "operand")]),
    ]
    return _net(parts, accesses, wires)


def _feedback_assignment(contact, coil):
    return fold.fold_network(_feedback_network(contact, coil)).statements[0]


@pytest.mark.parametrize("name", ["Motor 1", "1Motor"])
def test_xref_distinguishes_quoted_local_and_global_roots(name):
    net = _feedback_network(_sym("11", name), _global("12", name))
    block = model.Block(kind=model.BlockKind.FC, id="1", name="Lab", networks=[net])
    decoded = fold.fold_block(model.Document(engineering_version=None, block=block))
    assert emit.emit_sidecar(decoded)["xref"] == {
        "start": [{"network": 1, "role": "read", "uid": "10"}],
        f'#"{name}"': [{"network": 1, "role": "read", "uid": "11"}],
        f'"{name}"': [{"network": 1, "role": "write", "uid": "12"}],
    }


def test_latch_detected_when_coil_feeds_back():
    stmt = _feedback_assignment(_sym("11", "y"), _sym("12", "y"))
    assert stmt.target.name == "#y"
    assert stmt.is_latch is True


def test_daisy_chained_coils_share_upstream_flow():
    # Coil_A.out -> Coil_B.in: power leaving Coil_A carries A's operand value.
    parts = {
        "1": model.Part(uid="1", name="Contact"),
        "2": model.Part(uid="2", name="Coil"),
        "3": model.Part(uid="3", name="Coil"),
    }
    accesses = {"10": _sym("10", "cond"), "11": _sym("11", "a"), "12": _sym("12", "b")}
    wires = [
        Wire(uid="w1", endpoints=[_pr(), _nc("1", "in")]),
        Wire(uid="w2", endpoints=[_ic("10"), _nc("1", "operand")]),
        Wire(uid="w3", endpoints=[_nc("1", "out"), _nc("2", "in")]),
        Wire(uid="w4", endpoints=[_ic("11"), _nc("2", "operand")]),
        Wire(uid="w5", endpoints=[_nc("2", "out"), _nc("3", "in")]),
        Wire(uid="w6", endpoints=[_ic("12"), _nc("3", "operand")]),
    ]
    by_target = {
        s.target.name: s for s in fold.fold_network(_net(parts, accesses, wires)).statements
    }
    assert by_target["#a"].value.name == "#cond"
    assert by_target["#b"].value.name == "#a"


def test_and_junction_is_nary_and():
    parts = {
        "1": model.Part(uid="1", name="Contact"),
        "2": model.Part(uid="2", name="Contact"),
        "3": model.Part(uid="3", name="A"),
        "4": model.Part(uid="4", name="Coil"),
    }
    accesses = {"10": _sym("10", "a"), "11": _sym("11", "b"), "12": _sym("12", "y")}
    wires = [
        Wire(uid="w1", endpoints=[_pr(), _nc("1", "in")]),
        Wire(uid="w2", endpoints=[_ic("10"), _nc("1", "operand")]),
        Wire(uid="w3", endpoints=[_pr(), _nc("2", "in")]),
        Wire(uid="w4", endpoints=[_ic("11"), _nc("2", "operand")]),
        Wire(uid="w5", endpoints=[_nc("1", "out"), _nc("3", "in1")]),
        Wire(uid="w6", endpoints=[_nc("2", "out"), _nc("3", "in2")]),
        Wire(uid="w7", endpoints=[_nc("3", "out"), _nc("4", "in")]),
        Wire(uid="w8", endpoints=[_ic("12"), _nc("4", "operand")]),
    ]
    stmt = fold.fold_network(_net(parts, accesses, wires)).statements[0]
    assert isinstance(stmt.value, ir.And)
    assert sorted(o.name for o in stmt.value.operands) == ["#a", "#b"]


def test_and_junction_negated_pin_wraps_not():
    # TIA lets you negate an individual input pin directly on an AND/OR box
    # (distinct from a negated Contact feeding it) — <Negated Name="in2"/> on
    # the "A" Part itself.
    parts = {
        "1": model.Part(uid="1", name="A", negated_pins=["in2"]),
        "2": model.Part(uid="2", name="Coil"),
    }
    accesses = {"10": _sym("10", "a"), "11": _sym("11", "b"), "12": _sym("12", "y")}
    wires = [
        Wire(uid="w1", endpoints=[_ic("10"), _nc("1", "in1")]),
        Wire(uid="w2", endpoints=[_ic("11"), _nc("1", "in2")]),
        Wire(uid="w3", endpoints=[_nc("1", "out"), _nc("2", "in")]),
        Wire(uid="w4", endpoints=[_ic("12"), _nc("2", "operand")]),
    ]
    stmt = fold.fold_network(_net(parts, accesses, wires)).statements[0]
    assert isinstance(stmt.value, ir.And)
    negated = [o for o in stmt.value.operands if isinstance(o, ir.Not)]
    assert len(negated) == 1
    assert negated[0].operand.name == "#b"


def test_or_junction_negated_pin_wraps_not():
    # Regression: the same per-pin negation applies to "O", not just "A".
    parts = {
        "1": model.Part(uid="1", name="O", negated_pins=["in1"]),
        "2": model.Part(uid="2", name="Coil"),
    }
    accesses = {"10": _sym("10", "a"), "11": _sym("11", "b"), "12": _sym("12", "y")}
    wires = [
        Wire(uid="w1", endpoints=[_ic("10"), _nc("1", "in1")]),
        Wire(uid="w2", endpoints=[_ic("11"), _nc("1", "in2")]),
        Wire(uid="w3", endpoints=[_nc("1", "out"), _nc("2", "in")]),
        Wire(uid="w4", endpoints=[_ic("12"), _nc("2", "operand")]),
    ]
    stmt = fold.fold_network(_net(parts, accesses, wires)).statements[0]
    assert isinstance(stmt.value, ir.Or)
    negated = [o for o in stmt.value.operands if isinstance(o, ir.Not)]
    assert len(negated) == 1
    assert negated[0].operand.name == "#a"


def test_and_junction_negated_out_pin_wraps_not():
    # NAND: <Negated Name="out"/> on the "A" Part itself negates the junction's
    # result, not one of its input branches — distinct from an in-pin negation.
    parts = {
        "1": model.Part(uid="1", name="A", negated_pins=["out"]),
        "2": model.Part(uid="2", name="Coil"),
    }
    accesses = {"10": _sym("10", "a"), "11": _sym("11", "b"), "12": _sym("12", "y")}
    wires = [
        Wire(uid="w1", endpoints=[_ic("10"), _nc("1", "in1")]),
        Wire(uid="w2", endpoints=[_ic("11"), _nc("1", "in2")]),
        Wire(uid="w3", endpoints=[_nc("1", "out"), _nc("2", "in")]),
        Wire(uid="w4", endpoints=[_ic("12"), _nc("2", "operand")]),
    ]
    stmt = fold.fold_network(_net(parts, accesses, wires)).statements[0]
    assert isinstance(stmt.value, ir.Not)
    assert isinstance(stmt.value.operand, ir.And)
    assert sorted(o.name for o in stmt.value.operand.operands) == ["#a", "#b"]


def test_or_junction_negated_out_pin_wraps_not():
    # NOR: same as the NAND case above, but for "O".
    parts = {
        "1": model.Part(uid="1", name="O", negated_pins=["out"]),
        "2": model.Part(uid="2", name="Coil"),
    }
    accesses = {"10": _sym("10", "a"), "11": _sym("11", "b"), "12": _sym("12", "y")}
    wires = [
        Wire(uid="w1", endpoints=[_ic("10"), _nc("1", "in1")]),
        Wire(uid="w2", endpoints=[_ic("11"), _nc("1", "in2")]),
        Wire(uid="w3", endpoints=[_nc("1", "out"), _nc("2", "in")]),
        Wire(uid="w4", endpoints=[_ic("12"), _nc("2", "operand")]),
    ]
    stmt = fold.fold_network(_net(parts, accesses, wires)).statements[0]
    assert isinstance(stmt.value, ir.Not)
    assert isinstance(stmt.value.operand, ir.Or)
    assert sorted(o.name for o in stmt.value.operand.operands) == ["#a", "#b"]


def test_flipflop_negated_set_reset_pins_wrap_not():
    # <Negated Name="r1"/> on an "Sr" Part negates its reset input, the same way
    # per-pin negation applies to junction and box inputs.
    parts = {"1": model.Part(uid="1", name="Sr", negated_pins=["r1"])}
    accesses = {
        "10": _sym("10", "set_cond"),
        "11": _sym("11", "reset_cond"),
        "12": _sym("12", "q"),
    }
    wires = [
        Wire(uid="w1", endpoints=[_ic("10"), _nc("1", "s")]),
        Wire(uid="w2", endpoints=[_ic("11"), _nc("1", "r1")]),
        Wire(uid="w3", endpoints=[_ic("12"), _nc("1", "operand")]),
    ]
    stmt = fold.fold_network(_net(parts, accesses, wires)).statements[0]
    assert isinstance(stmt, ir.FlipFlop)
    assert isinstance(stmt.set_expr, ir.VarRef) and stmt.set_expr.name == "#set_cond"
    assert isinstance(stmt.reset_expr, ir.Not)
    assert stmt.reset_expr.operand.name == "#reset_cond"


def test_box_negated_en_pin_wraps_not():
    # <Negated Name="en"/> on a box Part negates its enable condition, the same
    # way per-pin negation applies to the box's other input pins.
    parts = {"1": model.Part(uid="1", name="Move", negated_pins=["en"])}
    accesses = {"10": _sym("10", "inhibit"), "11": _sym("11", "src"), "12": _sym("12", "dst")}
    wires = [
        Wire(uid="w1", endpoints=[_ic("10"), _nc("1", "en")]),
        Wire(uid="w2", endpoints=[_ic("11"), _nc("1", "in")]),
        Wire(uid="w3", endpoints=[_nc("1", "out1"), _ic("12")]),
    ]
    stmt = fold.fold_network(_net(parts, accesses, wires)).statements[0]
    assert isinstance(stmt, ir.IfBlock)
    assert isinstance(stmt.body[0], ir.BoxCall)
    assert isinstance(stmt.condition, ir.Not)
    assert stmt.condition.operand.name == "#inhibit"


def test_box_negated_output_pin_read_wraps_not():
    # <Negated Name="Q"/> on a TON Part negates its own Q output where that
    # output is read as a sub-expression feeding downstream logic.
    parts = {
        "1": model.Part(uid="1", name="TON", negated_pins=["Q"]),
        "2": model.Part(uid="2", name="Coil"),
    }
    accesses = {"10": _sym("10", "y")}
    wires = [
        Wire(uid="w1", endpoints=[_nc("1", "Q"), _nc("2", "in")]),
        Wire(uid="w2", endpoints=[_ic("10"), _nc("2", "operand")]),
    ]
    statements = fold.fold_network(_net(parts, accesses, wires)).statements
    stmt = next(s for s in statements if isinstance(s, ir.Assign))
    assert isinstance(stmt.value, ir.Not)
    # Without an instance there is no "Q" member to read, so the call fills a temporary.
    assert statements[0].outputs["Q"][0].name == stmt.value.operand.name == "#w1"


def test_f_system_safety_boxes_are_catalogued():
    # ACK_GL, ESTOP1, SFDOOR, FDBACK: S7 F-system safety instructions, boxed
    # like any other system FB (en/eno), just with F-specific pin names.
    for name in ("ACK_GL", "ESTOP1", "SFDOOR", "FDBACK"):
        spec = instructions.lookup(name)
        assert spec is not None, f"{name} missing from catalog"
        assert spec.category == Category.BOX


def test_estop1_pins_match_real_export():
    # ESTOP1 v1.6, confirmed against a real TIA V16 export: en/E_STOP/ACK_NEC/
    # ACK/TIME_DEL in, Q/Q_DELAY/ACK_REQ/DIAG/eno out. Regression for a prior
    # placeholder entry that listed generic in1/in2 pins that don't exist on
    # this block.
    spec = instructions.lookup("ESTOP1")
    assert spec is not None
    assert set(spec.pins) == {
        "en", "E_STOP", "ACK_NEC", "ACK", "TIME_DEL", "Q", "Q_DELAY", "ACK_REQ", "DIAG", "eno",
    }


def test_ack_gl_box_call_folds_with_wired_pin():
    parts = {"1": model.Part(uid="1", name="ACK_GL")}
    accesses = {"10": _sym("10", "reset")}
    wires = [Wire(uid="w1", endpoints=[_ic("10"), _nc("1", "ACK_GLOB")])]
    stmt = fold.fold_network(_net(parts, accesses, wires)).statements[0]
    assert isinstance(stmt, ir.BoxCall)
    assert stmt.instruction == "ACK_GL"
    assert stmt.inputs["ACK_GLOB"].name == "#reset"


def test_fdback_box_negated_input_wraps_not():
    # Real-world motivation: FDBACK's ON/QBAD_FIO pins are commonly wired
    # negated (feedback contacts are normally-closed) — box inputs must apply
    # per-pin negation the same way junctions do.
    parts = {
        "1": model.Part(
            uid="1", name="FDBACK", negated_pins=["ON", "QBAD_FIO"]
        )
    }
    accesses = {"10": _sym("10", "cmd"), "11": _sym("11", "healthy")}
    wires = [
        Wire(uid="w1", endpoints=[_ic("10"), _nc("1", "ON")]),
        Wire(uid="w2", endpoints=[_ic("11"), _nc("1", "QBAD_FIO")]),
    ]
    stmt = fold.fold_network(_net(parts, accesses, wires)).statements[0]
    assert isinstance(stmt, ir.BoxCall)
    assert isinstance(stmt.inputs["ON"], ir.Not)
    assert stmt.inputs["ON"].operand.name == "#cmd"
    assert isinstance(stmt.inputs["QBAD_FIO"], ir.Not)
    assert stmt.inputs["QBAD_FIO"].operand.name == "#healthy"


def test_unknown_instruction_folds_to_unhandled_and_warns():
    parts = {"1": model.Part(uid="1", name="Frobnicate")}
    logic = fold.fold_network(_net(parts, {}, []))
    assert len(logic.statements) == 1
    assert isinstance(logic.statements[0], ir.Unhandled)
    assert logic.statements[0].part_name == "Frobnicate"
    assert any("Frobnicate" in w for w in logic.warnings)


def test_empty_network_has_no_statements():
    net = model.Network(index=1, language=model.Language.LAD, source=None)
    logic = fold.fold_network(net)
    assert logic.statements == []
    assert logic.scl_text is None


# --------------------------------------------------------------------------- #
# Outputs, ENO and wiring that must not disappear                              #
# --------------------------------------------------------------------------- #
def _call_net(wires, accesses):
    params = [
        model.Parameter("x", "Input"),
        model.Parameter("ok", "Output"),
        model.Parameter("res", "Output"),
    ]
    calls = {"5": model.Call(uid="5", name="Calc", block_type="FC", parameters=params)}
    parts = {"6": model.Part(uid="6", name="Coil"), "7": model.Part(uid="7", name="SCoil")}
    flg = model.FlgNet(accesses=accesses, parts=parts, calls=calls, wires=wires)
    return model.Network(index=1, language=model.Language.LAD, source=flg)


def test_call_outputs_and_eno_feed_later_logic():
    accesses = {str(20 + i): _sym(str(20 + i), n) for i, n in enumerate(("a", "r", "y", "z"))}
    wires = [
        Wire("w1", [_pr(), _nc("5", "en")]),
        Wire("w2", [_ic("20"), _nc("5", "x")]),
        Wire("w3", [_nc("5", "res"), _ic("21")]),
        Wire("w4", [_nc("5", "ok"), _nc("6", "in")]),
        Wire("w5", [_ic("22"), _nc("6", "operand")]),
        Wire("w6", [_nc("5", "eno"), _nc("7", "in")]),
        Wire("w7", [_ic("23"), _nc("7", "operand")]),
    ]
    logic = fold.fold_network(_call_net(wires, accesses))
    call, coil, set_coil = logic.statements
    assert {pin: [t.name for t in ts] for pin, ts in call.outputs.items()} == {
        "res": ["#r"],
        "ok": ["#w1"],
        "ENO": ["#w2"],
    }
    assert coil.value.name == call.outputs["ok"][0].name
    assert set_coil.condition.name == call.outputs["ENO"][0].name
    assert logic.warnings == []


def test_order_comes_from_wiring_not_uid():
    # Move 5 enables Move 2 through ENO, so it runs first although its UId is higher.
    parts = {uid: model.Part(uid=uid, name="Move", disabled_eno=True) for uid in ("2", "5")}
    accesses = {str(20 + i): _sym(str(20 + i), n) for i, n in enumerate(("s", "t", "t", "z"))}
    wires = [
        Wire("w1", [_pr(), _nc("5", "en")]),
        Wire("w2", [_ic("20"), _nc("5", "in")]),
        Wire("w3", [_nc("5", "out1"), _ic("21")]),
        Wire("w4", [_nc("5", "eno"), _nc("2", "en")]),
        Wire("w5", [_ic("22"), _nc("2", "in")]),
        Wire("w6", [_nc("2", "out1"), _ic("23")]),
    ]
    logic = fold.fold_network(_net(parts, accesses, wires))
    assert [stmt.uid for stmt in logic.statements] == ["5", "2"]
    assert logic.warnings == []


def test_negated_coil_input_is_kept():
    parts = {"1": model.Part(uid="1", name="Coil", negated_pins=["in"])}
    accesses = {"10": _sym("10", "a"), "11": _sym("11", "y")}
    wires = [Wire("w1", [_ic("10"), _nc("1", "in")]), Wire("w2", [_ic("11"), _nc("1", "operand")])]
    stmt = fold.fold_network(_net(parts, accesses, wires)).statements[0]
    assert isinstance(stmt.value, ir.Not)


def test_wired_pin_without_a_rule_raises_a_warning():
    parts = {"1": model.Part(uid="1", name="Coil")}
    accesses = {"10": _sym("10", "a"), "11": _sym("11", "y"), "12": _sym("12", "odd")}
    wires = [
        Wire("w1", [_ic("10"), _nc("1", "in")]),
        Wire("w2", [_ic("11"), _nc("1", "operand")]),
        Wire("w3", [_ic("12"), _nc("1", "surprise")]),
    ]
    assert any("surprise" in w for w in fold.fold_network(_net(parts, accesses, wires)).warnings)


def test_toggle_is_not_called_a_latch():
    parts = {
        "1": model.Part(uid="1", name="Contact", negated_pins=["operand"]),
        "2": model.Part(uid="2", name="Coil"),
    }
    accesses = {"10": _sym("10", "y"), "11": _sym("11", "y")}
    wires = [
        Wire("w1", [_pr(), _nc("1", "in")]),
        Wire("w2", [_ic("10"), _nc("1", "operand")]),
        Wire("w3", [_nc("1", "out"), _nc("2", "in")]),
        Wire("w4", [_ic("11"), _nc("2", "operand")]),
    ]
    assert fold.fold_network(_net(parts, accesses, wires)).statements[0].is_latch is False


def test_generated_temporary_avoids_declared_names():
    parts = {"1": model.Part(uid="1", name="TON"), "2": model.Part(uid="2", name="Coil")}
    accesses = {"10": _sym("10", "W1")}
    wires = [
        Wire("w1", [_nc("1", "Q"), _nc("2", "in")]),
        Wire("w2", [_ic("10"), _nc("2", "operand")]),
    ]
    call = fold.fold_network(_net(parts, accesses, wires)).statements[0]
    assert call.outputs["Q"][0].name == "#w2"  # SCL names ignore case


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        (("#", "s"), ("#", "s", "x"), True),
        (("#", "s", "x"), ("#", "s", "y"), False),
        (("#", "x"), ('"', "x"), False),
        (("%", "Memory", None, 0, 16), ("%", "Memory", None, 8, 9), True),
        (("%", "Memory", None, 0, 1), ("%", "Memory", None, 1, 2), False),
        (("%", "Memory", None, 0, 1), ("%", "Input", None, 0, 1), False),
        (("%", "Memory", None, 0, 1), ('"', "Tag"), True),
        (("%", "Memory", None, 0, 1), ("#", "tag"), False),
    ],
)
def test_storage_overlap(a, b, expected):
    assert expr.overlaps(a, b) is expr.overlaps(b, a) is expected


def test_long_series_and_nested_gates_stay_bounded():
    parts, wires = {}, []
    source = _pr()
    for i in range(1, 1500):
        uid = str(i)
        nand = i % 50 == 0
        name, pins = ("A", ("in1", "in2")) if nand else ("Contact", ("in",))
        parts[uid] = model.Part(uid=uid, name=name, negated_pins=["out"] if nand else [])
        wires.append(Wire("", [source, *(_nc(uid, pin) for pin in pins)]))
        if not nand:
            wires.append(Wire("", [_ic("a"), _nc(uid, "operand")]))
        source = _nc(uid, "out")
    parts["y"] = model.Part(uid="y", name="Coil")
    wires += [Wire("", [source, _nc("y", "in")]), Wire("", [_ic("b"), _nc("y", "operand")])]
    accesses = {"a": _sym("a", "a"), "b": _sym("b", "b")}
    logic = fold.fold_network(_net(parts, accesses, wires))
    assert sum(expr.weight(s.value) for s in logic.statements) < 5000


def test_negated_call_input_is_kept():
    accesses = {"20": _sym("20", "a")}
    wires = [Wire("w1", [_pr(), _nc("5", "en")]), Wire("w2", [_ic("20"), _nc("5", "x")])]
    network = _call_net(wires, accesses)
    network.source.parts.clear()
    network.source.calls["5"].negated_pins.append("x")
    logic = fold.fold_network(network)
    assert isinstance(logic.statements[0].params["x"], ir.Not)
    assert logic.warnings == []


@pytest.mark.parametrize(
    ("name", "set_pin", "reset_pin", "last"), [("Rs", "s1", "r", "TRUE"), ("Sr", "s", "r1", "FALSE")]
)
def test_flip_flop_priority_follows_the_pin_marked_1(name, set_pin, reset_pin, last):
    """Siemens marks the dominant input with 1: RS has S1 (set wins), SR has R1."""
    parts = {"1": model.Part(uid="1", name=name)}
    accesses = {"10": _sym("10", "s"), "11": _sym("11", "r"), "12": _sym("12", "q")}
    wires = [
        Wire("w1", [_ic("10"), _nc("1", set_pin)]),
        Wire("w2", [_ic("11"), _nc("1", reset_pin)]),
        Wire("w3", [_ic("12"), _nc("1", "operand")]),
    ]
    logic = fold.fold_network(_net(parts, accesses, wires))
    assert logic.statements[0].reset_priority is (last == "FALSE")
    block = ir.DecodedBlock(name="B", kind="FC", interface=model.Interface(), networks=[logic])
    text = emit.emit_scl(block)
    assert text.rfind("#q := ") == text.rfind(f"#q := {last};")


def test_coil_on_another_tag_after_a_set_coil_gets_the_same_power_flow():
    parts = {"1": model.Part(uid="1", name="SCoil"), "2": model.Part(uid="2", name="Coil")}
    accesses = {"10": _sym("10", "a"), "11": _sym("11", "x"), "12": _sym("12", "y")}
    wires = [
        Wire("w1", [_ic("10"), _nc("1", "in")]),
        Wire("w2", [_ic("11"), _nc("1", "operand")]),
        Wire("w3", [_nc("1", "out"), _nc("2", "in")]),
        Wire("w4", [_ic("12"), _nc("2", "operand")]),
    ]
    logic = fold.fold_network(_net(parts, accesses, wires))
    assert logic.statements[-1].value.name == "#a"
    assert logic.warnings == []


# --------------------------------------------------------------------------- #
# Direct I/O access                                                            #
# --------------------------------------------------------------------------- #
def _global(uid, name, modifier="None"):
    component = model.Component(name=name, simple_access_modifier=modifier)
    return model.Access(uid=uid, scope="GlobalVariable", operand=model.Symbol([component]))


def _bit(uid, area, offset):
    address = model.Address(area=area, type="Bool", bit_offset=offset)
    return model.Access(uid=uid, scope="Address", operand=address)


def _statements(net):
    block = ir.DecodedBlock(name="B", kind="FB", interface=model.Interface())
    block.networks.append(fold.fold_network(net))
    lines = emit.emit_scl(block).splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("// Network"))
    return [line.strip() for line in lines[start + 1 :] if line.strip()]


def test_process_image_and_direct_reads_do_not_share_an_if():
    parts = {
        "1": model.Part(uid="1", name="Contact"),
        "2": model.Part(uid="2", name="SCoil"),
        "3": model.Part(uid="3", name="Contact"),
        "4": model.Part(uid="4", name="SCoil"),
    }
    accesses = {
        "10": _global("10", "Start"),
        "11": _global("11", "A"),
        "12": _global("12", "Start", "Periphery"),
        "13": _global("13", "B"),
    }
    wires = [
        Wire(uid="w1", endpoints=[_pr(), _nc("1", "in"), _nc("3", "in")]),
        Wire(uid="w2", endpoints=[_ic("10"), _nc("1", "operand")]),
        Wire(uid="w3", endpoints=[_nc("1", "out"), _nc("2", "in")]),
        Wire(uid="w4", endpoints=[_ic("11"), _nc("2", "operand")]),
        Wire(uid="w5", endpoints=[_ic("12"), _nc("3", "operand")]),
        Wire(uid="w6", endpoints=[_nc("3", "out"), _nc("4", "in")]),
        Wire(uid="w7", endpoints=[_ic("13"), _nc("4", "operand")]),
    ]
    assert _statements(_net(parts, accesses, wires)) == [
        'IF "Start" THEN',
        '"A" := TRUE;',
        "END_IF;",
        'IF "Start":P THEN',
        '"B" := TRUE;',
        "END_IF;",
    ]


def _reset_and_copy(contact, reset):
    """Split the contact's power flow between a reset coil and an ordinary coil."""
    parts = {
        "1": model.Part(uid="1", name="Contact"),
        "2": model.Part(uid="2", name="RCoil"),
        "3": model.Part(uid="3", name="Coil"),
    }
    accesses = {contact.uid: contact, reset.uid: reset, "12": _global("12", "Y")}
    wires = [
        Wire(uid="w1", endpoints=[_pr(), _nc("1", "in")]),
        Wire(uid="w2", endpoints=[_ic(contact.uid), _nc("1", "operand")]),
        Wire(uid="w3", endpoints=[_nc("1", "out"), _nc("2", "in"), _nc("3", "in")]),
        Wire(uid="w4", endpoints=[_ic(reset.uid), _nc("2", "operand")]),
        Wire(uid="w5", endpoints=[_ic("12"), _nc("3", "operand")]),
    ]
    return _statements(_net(parts, accesses, wires))


def test_direct_output_write_does_not_change_power_already_read():
    """Writing %Q0.5:P also writes %Q0.5, so the coil after it needs the old value."""
    assert _reset_and_copy(_bit("10", "Output", 5), _bit("11", "PeripheryOutput", 5)) == [
        "#w1 := %Q0.5;",
        "IF #w1 THEN",
        "%Q0.5:P := FALSE;",
        "END_IF;",
        '"Y" := #w1;',
    ]


def test_periphery_overlap_follows_the_process_image():
    def path(area, offset):
        return expr.tag_ref(_bit("1", area, offset)).path

    assert expr.overlaps(path("PeripheryOutput", 5), path("Output", 5))
    assert expr.overlaps(path("PeripheryInput", 5), path("Input", 5))
    assert not expr.overlaps(path("PeripheryOutput", 5), path("Output", 6))
    assert not expr.overlaps(path("PeripheryOutput", 5), path("Input", 5))


# --------------------------------------------------------------------------- #
# Indexed operands                                                            #
# --------------------------------------------------------------------------- #
def _buffer(uid, index, **modifiers):
    component = model.Component("buf", access_modifier="Array", indices=[index], **modifiers)
    return model.Access(uid, "LocalVariable", model.Symbol([component]))


def _literal_index(value):
    return model.Access("21", "LiteralConstant", model.Constant(value=value))


@pytest.mark.parametrize(
    ("scope", "value", "display"),
    [
        ("LocalConstant", "5", "#IDX"),
        ("GlobalConstant", "5", '"IDX"'),
        ("LocalConstant", None, "#IDX"),
        ("GlobalConstant", "INT#5", '"IDX"'),
    ],
)
def test_reset_preserves_power_read_through_named_index(scope, value, display):
    index = model.Access("20", scope, model.Constant(name="IDX", value=value))
    assert _reset_and_copy(_buffer("10", index), _buffer("11", _literal_index("5"))) == [
        f"#w1 := #buf[{display}];",
        "IF #w1 THEN",
        "#buf[5] := FALSE;",
        "END_IF;",
        '"Y" := #w1;',
    ]


@pytest.mark.parametrize(("value", "literal"), [("+005", "5"), ("-02", "-2"), ("-0", "0")])
def test_known_index_distinguishes_array_elements(value, literal):
    index = model.Access("20", "LocalConstant", model.Constant(name="IDX", value=value))
    named = expr.tag_ref(_buffer("10", index))
    assert named.path == expr.tag_ref(_buffer("11", _literal_index(literal))).path
    assert not expr.overlaps(named.path, expr.tag_ref(_buffer("11", _literal_index("6"))).path)


@pytest.mark.parametrize("scope", ["LocalConstant", "GlobalConstant"])
def test_seal_in_recognizes_named_and_literal_indices(scope):
    index = model.Access("20", scope, model.Constant(name="IDX", value="5"))
    contact = _buffer("11", index)
    coil = _buffer("12", _literal_index("5"))
    assert _feedback_assignment(contact, coil).is_latch
    assert _feedback_assignment(coil, contact).is_latch


def test_seal_in_recognizes_both_forms_of_a_quoted_local_constant_index():
    symbol = model.Access("20", "LocalConstant", model.Symbol([model.Component("Idx 1")]))
    constant = model.Access("21", "LocalConstant", model.Constant(name="Idx 1", value="5"))
    contact = _buffer("11", symbol)
    coil = _buffer("12", constant)
    assert _feedback_assignment(contact, coil).is_latch
    assert _feedback_assignment(coil, contact).is_latch


@pytest.mark.parametrize(
    ("contact", "coil"),
    [
        (_buffer("11", _literal_index("5")), _buffer("12", _literal_index("6"))),
        (_buffer("11", _sym("20", "i")), _buffer("12", _sym("21", "j"))),
        (
            _buffer("11", model.Access("20", "LocalConstant", model.Constant(name="IDX"))),
            _buffer("12", _literal_index("5")),
        ),
        (
            _buffer("11", _literal_index("5"), slice_access="x0"),
            _buffer("12", _literal_index("5"), slice_access="x1"),
        ),
        (_global("11", "Y", "Periphery"), _global("12", "Y")),
        (_bit("11", "PeripheryOutput", 5), _bit("12", "Output", 5)),
    ],
)
def test_seal_in_requires_the_same_operand(contact, coil):
    assert not _feedback_assignment(contact, coil).is_latch
