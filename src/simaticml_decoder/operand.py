"""Render a model.Access into its TIA display string.

Split out because it is needed in two phases (fold labels its nodes; emit prints
them) and is a self-contained pile of display conventions. Conventions applied
(SIMATICML_READING_GUIDE.md "Display Conventions"):

    LocalVariable scope        -> "#name"
    GlobalVariable scope       -> '"DB".field'
    Address scope              -> "%MW100" (area letter + offset)
    SliceAccessModifier "x0"   -> ".%X0"
    direct I/O access          -> '"Start":P', "%IW256:P"
    multi-component symbol     -> dotted path "System.CLK100ms"
    array AccessModifier       -> "name[<index>]"
    LiteralConstant            -> the value verbatim ("0", "TRUE", "T#3s")
    LocalConstant / GlobalConstant -> "#MAX" / '"PI"' (by name)

Phase 1 (parse) is implemented first; this is filled alongside it so folded
networks have readable names.
"""

from __future__ import annotations

import re
from dataclasses import replace

from . import model

# Address Area -> TIA display prefix (SIMATICML_READING_GUIDE.md "Area values").
_AREA_PREFIX: dict[str, str] = {
    "Input": "%I",
    "Output": "%Q",
    "Memory": "%M",
    "Timer": "%T",
    "Counter": "%C",
    "Local": "%L",
    "DB": "%DB",
    "DI": "%DI",
}

# Direct I/O areas -> the process-image area with the same byte numbers. TIA Portal
# writes them as that area plus ":P" instead of the classic STEP 7 "%PIW256".
PROCESS_IMAGE_AREA: dict[str, str] = {
    "PeripheryInput": "Input",
    "PeripheryOutput": "Output",
}

# Component SimpleAccessModifier -> suffix at the end of the operand.
_ACCESS_SUFFIX: dict[str, str] = {
    "None": "",
    "Periphery": ":P",
}

# Address Type -> width letter used in the absolute display (%MW, %MB, ...).
# Bool is special-cased to the byte.bit form and is not in this table.
_TYPE_WIDTH: dict[str, str] = {
    "byte": "B",
    "sint": "B",
    "usint": "B",
    "char": "B",
    "word": "W",
    "int": "W",
    "uint": "W",
    "s5time": "W",
    "date": "W",
    "wchar": "W",
    "dword": "D",
    "dint": "D",
    "udint": "D",
    "real": "D",
    "time": "D",
    "time_of_day": "D",
    "tod": "D",
    "lword": "L",
    "lint": "L",
    "ulint": "L",
    "lreal": "L",
    "ltime": "L",
    "ltime_of_day": "L",
    "ltod": "L",
    "date_and_ltime": "L",
    "ldt": "L",
}


def render(access: model.Access) -> str:
    """model.Access -> display string (TIA conventions; see module docstring)."""
    operand = access.operand
    if isinstance(operand, model.Symbol):
        return _render_symbol(operand, access.scope)
    if isinstance(operand, model.Constant):
        return _render_constant(operand, access.scope)
    if isinstance(operand, model.Address):
        return _render_address(operand)
    # Undef / Unnamed / scopes whose child landed in raw (Expression, CallInfo,
    # ...): no readable operand. Fail visibly rather than silently — a wrong name
    # is worse than an obvious placeholder.
    return f"<{access.scope or 'Undef'}#{access.uid}>"


# --------------------------------------------------------------------------- #
# Symbols                                                                      #
# --------------------------------------------------------------------------- #
def _render_symbol(symbol: model.Symbol, scope: str | None) -> str:
    if not symbol.components:
        return f"<{scope or 'Symbol'}>"
    is_global = scope in ("GlobalVariable", "GlobalConstant")
    parts = [
        _render_component(comp, quote=(is_global and i == 0))
        for i, comp in enumerate(symbol.components)
    ]
    # The suffix qualifies the whole access, so it closes the path: "Tag".Field:P
    path = ".".join(parts) + "".join(_access_suffix(comp) for comp in symbol.components)
    # Local/interface variables get the '#' prefix; global access is already
    # quoted at its root ('"DB".field') and takes no prefix.
    if scope in ("LocalVariable", "LocalConstant"):
        return "#" + path
    return path


def _access_suffix(comp: model.Component) -> str:
    modifier = comp.simple_access_modifier
    # Any other modifier has no TIA suffix: show the XML value as is.
    return _ACCESS_SUFFIX.get(modifier, f":<{modifier}>")


# A name TIA shows without quotes: a letter or underscore, then letters, digits
# and underscores. Any other name (a space, a leading digit, ...) is quoted.
_PLAIN_NAME = re.compile(r"[^\W\d]\w*")


def _render_name(name: str, *, quote: bool = False) -> str:
    if quote or not _PLAIN_NAME.fullmatch(name):
        return f'"{name}"'
    return name


def _render_component(comp: model.Component, quote: bool = False) -> str:
    text = _render_name(comp.name, quote=quote)
    # Array subscripts: one or more Access children rendered recursively.
    if comp.access_modifier in ("Array", "ReferenceToArray") and comp.indices:
        subs = ", ".join(render(idx) for idx in comp.indices)
        text += f"[{subs}]"
    # Bit/byte/word/dword slice: "x0" -> ".%X0", "b1" -> ".%B1".
    if comp.slice_access:
        letter = comp.slice_access[0].upper()
        number = comp.slice_access[1:]
        text += f".%{letter}{number}"
    return text


# --------------------------------------------------------------------------- #
# Constants                                                                    #
# --------------------------------------------------------------------------- #
def _render_constant(const: model.Constant, scope: str | None = None) -> str:
    # Named constants display like variables: #LOCAL_CONST and "GLOBAL_CONST".
    if const.name is not None and scope == "LocalConstant":
        return "#" + _render_name(const.name)
    if const.name is not None and scope == "GlobalConstant":
        return _render_name(const.name, quote=True)
    if const.value is not None:
        return const.value
    if const.name is not None:
        return const.name
    return "<const>"


# --------------------------------------------------------------------------- #
# Absolute addresses                                                           #
# --------------------------------------------------------------------------- #
def _render_address(addr: model.Address) -> str:
    image_area = PROCESS_IMAGE_AREA.get(addr.area)
    if image_area:
        return _render_address(replace(addr, area=image_area)) + ":P"

    prefix = _AREA_PREFIX.get(addr.area, "%" + (addr.area or "?"))
    # DB-qualified access carries a block number: DB10.DBW0-style.
    db_qualifier = ""
    if addr.block_number is not None and addr.area in ("DB", "DI"):
        prefix = f"%DB{addr.block_number}" if addr.area == "DB" else f"%DI{addr.block_number}"
        db_qualifier = ".DB" if addr.area == "DB" else ".DI"

    if addr.bit_offset is None:
        return prefix + db_qualifier

    byte, bit = divmod(addr.bit_offset, 8)
    type_lc = (addr.type or "").lower()
    if type_lc in ("bool", "bit", ""):
        return f"{prefix}{db_qualifier}{'X' if db_qualifier else ''}{byte}.{bit}"
    width = _TYPE_WIDTH.get(type_lc)
    if width:
        return f"{prefix}{db_qualifier}{width}{byte}"
    # No width letter (String, DTL, ...): keep the position and type visible, but do
    # not print something that reads as a plain bit address.
    return f"<{prefix}{db_qualifier}{byte}.{bit} {addr.type}>"


# --------------------------------------------------------------------------- #
# Pins                                                                         #
# --------------------------------------------------------------------------- #
def pin_sort_key(pin: str) -> tuple[str, int]:
    """Order numbered pins naturally: in1 < in2 < in10."""
    base = pin.rstrip("0123456789")
    return (base, int(pin[len(base) :] or -1))
