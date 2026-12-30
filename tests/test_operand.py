"""Unit tests for operand.render — the Access -> TIA display-string conventions."""

from __future__ import annotations

import pytest

from simaticml_decoder import model, operand


def _access(scope, oper, uid="1"):
    return model.Access(uid=uid, scope=scope, operand=oper)


def test_local_variable_symbol():
    acc = _access("LocalVariable", model.Symbol([model.Component(name="FI_Forward")]))
    assert operand.render(acc) == "#FI_Forward"


def test_dotted_local_path():
    acc = _access(
        "LocalVariable",
        model.Symbol([model.Component(name="System"), model.Component(name="CLK100ms")]),
    )
    assert operand.render(acc) == "#System.CLK100ms"


def test_names_that_are_not_identifiers_are_quoted():
    local = _access("LocalVariable", model.Symbol([model.Component(name="Motor 1")]))
    assert operand.render(local) == '#"Motor 1"'
    glob = _access(
        "GlobalVariable",
        model.Symbol([model.Component(name="Line DB"), model.Component(name="1st value")]),
    )
    assert operand.render(glob) == '"Line DB"."1st value"'
    plain = _access("LocalVariable", model.Symbol([model.Component(name="Tür_1")]))
    assert operand.render(plain) == "#Tür_1"


def test_global_variable_quotes_root_only():
    acc = _access(
        "GlobalVariable",
        model.Symbol([model.Component(name="DB_Data"), model.Component(name="field")]),
    )
    assert operand.render(acc) == '"DB_Data".field'


def test_bit_slice_renders_percent_x():
    acc = _access(
        "LocalVariable", model.Symbol([model.Component(name="Clock_Byte", slice_access="x0")])
    )
    assert operand.render(acc) == "#Clock_Byte.%X0"


def test_array_index():
    idx = _access("LiteralConstant", model.Constant(value="5"), uid="2")
    acc = _access(
        "LocalVariable",
        model.Symbol([model.Component(name="buf", access_modifier="Array", indices=[idx])]),
    )
    assert operand.render(acc) == "#buf[5]"


def test_address_word():
    acc = _access("Address", model.Address(area="Memory", type="word", bit_offset=800))
    assert operand.render(acc) == "%MW100"


def test_address_bool_byte_bit():
    acc = _access("Address", model.Address(area="Output", type="bool", bit_offset=5))
    assert operand.render(acc) == "%Q0.5"


def test_literal_constant_verbatim():
    acc = _access("LiteralConstant", model.Constant(value="TRUE"))
    assert operand.render(acc) == "TRUE"


def test_local_constant_gets_hash_prefix():
    acc = _access("LocalConstant", model.Constant(name="MAX_COUNT"))
    assert operand.render(acc) == "#MAX_COUNT"
    # A value next to the name does not replace it; TIA shows the name.
    acc = _access("LocalConstant", model.Constant(type="Int", value="10", name="MAX_COUNT"))
    assert operand.render(acc) == "#MAX_COUNT"


@pytest.mark.parametrize("name", ["Idx 1", "1st"])
def test_local_constant_quoting_matches_its_symbol_form(name):
    constant = _access("LocalConstant", model.Constant(name=name, value="5"))
    symbol = _access("LocalConstant", model.Symbol([model.Component(name=name)]))
    assert operand.render(constant) == operand.render(symbol) == f'#"{name}"'


def test_global_constant_is_quoted():
    acc = _access("GlobalConstant", model.Constant(name="PI"))
    assert operand.render(acc) == '"PI"'
    sym = _access("GlobalConstant", model.Symbol([model.Component(name="PI")]))
    assert operand.render(sym) == '"PI"'
    sym = _access("LocalConstant", model.Symbol([model.Component(name="MAX_COUNT")]))
    assert operand.render(sym) == "#MAX_COUNT"


def test_unresolved_scope_is_loud_placeholder():
    acc = _access("Undef", None, uid="9")
    assert operand.render(acc) == "<Undef#9>"


def _tag(modifier, *names, scope="GlobalVariable", **last):
    components = [model.Component(name=name) for name in names[:-1]]
    components.append(model.Component(name=names[-1], simple_access_modifier=modifier, **last))
    return _access(scope, model.Symbol(components))


@pytest.mark.parametrize(
    ("access", "expected"),
    [
        (_tag("Periphery", "Start"), '"Start":P'),
        (_tag("Periphery", "Structured_Tag", "Component"), '"Structured_Tag".Component:P'),
        (_tag("Periphery", "Inputs", slice_access="x3"), '"Inputs".%X3:P'),
        (_tag("Periphery", "in", scope="LocalVariable"), "#in:P"),
    ],
)
def test_simple_access_modifier_becomes_a_suffix(access, expected):
    assert operand.render(access) == expected


@pytest.mark.parametrize(
    "modifier", ["QualityInformation", "Periphery, QualityInformation", "SomethingNew"]
)
def test_modifier_without_a_suffix_stays_visible(modifier):
    assert operand.render(_tag(modifier, "Start")) == f'"Start":<{modifier}>'


@pytest.mark.parametrize(
    ("type_", "expected"),
    [
        ("Date", "%MW10"),
        ("WChar", "%MW10"),
        ("Time_Of_Day", "%MD10"),
        ("TOD", "%MD10"),
        ("LTime", "%ML10"),
        ("LTime_Of_Day", "%ML10"),
        ("LTOD", "%ML10"),
        ("Date_And_LTime", "%ML10"),
        ("LDT", "%ML10"),
    ],
)
def test_date_time_and_wide_char_addresses_use_their_width(type_, expected):
    acc = _access("Address", model.Address(area="Memory", type=type_, bit_offset=80))
    assert operand.render(acc) == expected


def test_data_block_address_with_a_date():
    address = model.Address(area="DB", type="Date", bit_offset=80, block_number=10)
    assert operand.render(_access("Address", address)) == "%DB10.DBW10"


def test_address_of_a_type_without_width_letter_is_not_shown_as_a_bit():
    acc = _access("Address", model.Address(area="Memory", type="String", bit_offset=80))
    assert operand.render(acc) == "<%M10.0 String>"


@pytest.mark.parametrize(
    ("area", "type_", "offset", "expected"),
    [
        ("PeripheryInput", "Word", 2048, "%IW256:P"),
        ("PeripheryInput", "Bool", 3, "%I0.3:P"),
        ("PeripheryOutput", "Bool", 5, "%Q0.5:P"),
        ("PeripheryOutput", None, None, "%Q:P"),
    ],
)
def test_periphery_address_uses_the_tia_suffix(area, type_, offset, expected):
    acc = _access("Address", model.Address(area=area, type=type_, bit_offset=offset))
    assert operand.render(acc) == expected
