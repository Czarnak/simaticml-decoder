"""Pure helpers over ``ir`` expressions: building, comparing, and storage overlap.

Storage overlap is what makes ordered translation safe. Every ``VarRef`` carries a
path of storage segments, and two references may touch the same memory exactly when
one path is a prefix of the other:

    #a.b      -> ("#", "a", "b")        overlaps #a, #a.b.c; not #a.c
    #a[#i].b  -> ("#", "a")             index unknown, so the whole array
    "DB".x    -> ('"', "DB", "x")
    %MW10     -> ("%", "Memory", None, 80, 96)   compared as a bit range

An absolute address may alias any global tag, because the export does not say where
a tag lives. When in doubt the answer is "may overlap": that costs at most one
extra temporary, whereas a missed overlap changes the result.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import replace

from . import ir, model, operand

Path = tuple

# The left power rail. Compared by identity, so a literal TRUE in the source is
# still printed.
POWER = ir.Literal(value="TRUE")

ANY_GLOBAL: Path = ('"',)

_WIDTH_BITS = {"B": 8, "W": 16, "D": 32, "L": 64}


# --------------------------------------------------------------------------- #
# Operands                                                                     #
# --------------------------------------------------------------------------- #
def value_of(access: model.Access) -> ir.Expr:
    """An Access used as a value: a literal or a tag reference."""
    if isinstance(access.operand, model.Constant):
        return ir.Literal(value=operand.render(access), uid=access.uid)
    return tag_ref(access)


def tag_ref(access: model.Access) -> ir.VarRef:
    path, index_paths = _storage(access)
    return ir.VarRef(
        name=operand.render(access), uid=access.uid, path=path, index_paths=index_paths
    )


def _index_value(index: model.Access) -> str | None:
    """Canonical decimal subscript, independent of how the operand is displayed."""
    if not isinstance(index.operand, model.Constant):
        return None
    text = (index.operand.value or "").strip()
    if not re.fullmatch(r"[+-]?[0-9]+", text):
        return None  # An unresolved name or unsupported spelling may alias any element.
    # Normalize without converting unbounded input to a Python integer.
    digits = text.lstrip("+-0") or "0"
    return "-" + digits if text.startswith("-") and digits != "0" else digits


def static_symbol_key(access: model.Access | None) -> tuple | None:
    """Exact symbol identity, including details intentionally dropped by _storage."""
    if access is None or not isinstance(access.operand, model.Symbol):
        return None
    parts = []
    for component in access.operand.components:
        indices = tuple(_index_value(index) for index in component.indices)
        if None in indices:
            return None
        parts.append(
            (
                component.name,
                component.access_modifier,
                component.simple_access_modifier,
                component.slice_access,
                indices,
            )
        )
    return (access.scope, *parts) if parts else None


def _storage(access: model.Access) -> tuple[Path, tuple[Path, ...]]:
    target = access.operand
    if isinstance(target, model.Address):
        return _address_path(target), ()
    if not isinstance(target, model.Symbol):
        return (operand.render(access),), ()

    path: list = ['"' if access.scope == "GlobalVariable" else "#"]
    index_paths: list[Path] = []
    exact = True  # False once a segment cannot be told apart statically
    for component in target.components:
        if exact:
            path.append(component.name)
        for index in component.indices:
            value = _index_value(index)
            if value is None:
                exact = False
            elif exact:
                path.append(f"[{value}]")
            if not isinstance(index.operand, model.Constant):
                inner, nested = _storage(index)
                index_paths += [inner, *nested]
        if component.slice_access:
            exact = False  # %X0 and %B0 overlap; compare the whole variable
    return tuple(path), tuple(index_paths)


def _address_path(address: model.Address) -> Path:
    # Writing an output directly (%Q0.5:P) also updates its process image, so both
    # spellings share one path.
    area = operand.PROCESS_IMAGE_AREA.get(address.area, address.area)
    base = ("%", area, address.block_number)
    if address.bit_offset is None:
        return base
    kind = (address.type or "").lower()
    letter = operand._TYPE_WIDTH.get(kind)
    if kind in ("bool", "bit", ""):
        width = 1
    elif letter:
        width = _WIDTH_BITS[letter]
    else:
        return base
    return (*base, address.bit_offset, address.bit_offset + width)


def path_of(ref: ir.VarRef) -> Path:
    return ref.path or (ref.name,)


def overlaps(a: Path, b: Path) -> bool:
    """May these two paths refer to the same storage?"""
    if "%" in (a[0], b[0]):
        if a[0] != b[0]:
            return '"' in (a[0], b[0])
        if a[1:3] != b[1:3]:
            return False
        if len(a) == len(b) == 5:
            return a[3] < b[4] and b[3] < a[4]
        return True
    shared = min(len(a), len(b))
    return a[:shared] == b[:shared]


def any_overlap(left: Iterable[Path], right: Iterable[Path]) -> bool:
    right = tuple(right)
    return any(overlaps(a, b) for a in left for b in right)


# --------------------------------------------------------------------------- #
# Traversal                                                                    #
# --------------------------------------------------------------------------- #
def refs(expr: ir.Expr) -> Iterator[ir.VarRef]:
    """Every tag reference in an expression."""
    stack = [expr]
    while stack:
        node = stack.pop()
        if isinstance(node, ir.VarRef):
            yield node
        elif isinstance(node, ir.Not):
            stack.append(node.operand)
        elif isinstance(node, (ir.And, ir.Or)):
            stack.extend(node.operands)
        elif isinstance(node, ir.Compare):
            stack += [node.left, node.right]


def reads(expr: ir.Expr) -> tuple[Path, ...]:
    """Storage paths an expression depends on."""
    found: list[Path] = []
    for ref in refs(expr):
        found += [path_of(ref), *ref.index_paths]
    return tuple(found)


def weight(expr: ir.Expr) -> int:
    return sum(1 for _ in refs(expr))


def substitute(expr: ir.Expr, name: str, new: ir.Expr) -> ir.Expr:
    """Replace every reference to ``name``, keeping nested ANDs flat."""
    if isinstance(expr, ir.VarRef):
        return new if expr.name == name else expr
    if isinstance(expr, ir.Not):
        return ir.Not(operand=substitute(expr.operand, name, new))
    if isinstance(expr, ir.And):
        return and_([substitute(o, name, new) for o in expr.operands])
    if isinstance(expr, ir.Or):
        return ir.Or(operands=[substitute(o, name, new) for o in expr.operands])
    if isinstance(expr, ir.Compare):
        return replace(
            expr,
            left=substitute(expr.left, name, new),
            right=substitute(expr.right, name, new),
        )
    return expr


def key(expr: ir.Expr) -> tuple:
    """Structural signature that ignores source UIds."""
    if isinstance(expr, ir.VarRef):
        return ("var", expr.name)
    if isinstance(expr, ir.Literal):
        return ("lit", expr.value)
    if isinstance(expr, ir.UnconnectedInput):
        return ("unconnected", expr.uid, expr.pin)
    if isinstance(expr, ir.Not):
        return ("not", key(expr.operand))
    if isinstance(expr, (ir.And, ir.Or)):
        return (type(expr).__name__, tuple(key(o) for o in expr.operands))
    if isinstance(expr, ir.Compare):
        return ("cmp", expr.op, key(expr.left), key(expr.right))
    return ("unhandled", expr.part_name, expr.uid)


# --------------------------------------------------------------------------- #
# Construction                                                                 #
# --------------------------------------------------------------------------- #
def terms(expr: ir.Expr) -> list[ir.Expr]:
    """The AND-terms of an expression; the power rail has none."""
    if expr is POWER:
        return []
    return list(expr.operands) if isinstance(expr, ir.And) else [expr]


def and_(parts: Iterable[ir.Expr]) -> ir.Expr:
    """AND-combine, dropping the power rail and flattening nested ANDs."""
    flat = [term for part in parts for term in terms(part)]
    if not flat:
        return POWER
    return flat[0] if len(flat) == 1 else ir.And(operands=flat)


def or_(branches: list[ir.Expr]) -> ir.Expr:
    """OR the branches, factoring a shared leading AND-prefix out front.

    ``(A AND B AND C) OR (A AND B AND D)`` -> ``A AND B AND (C OR D)``, which reads
    the way TIA draws a branch behind a shared contact chain. Logically identical.
    """
    operands: list[ir.Expr] = []
    for branch in branches:
        operands.extend(branch.operands if isinstance(branch, ir.Or) else [branch])
    if len(operands) == 1:
        return operands[0]

    term_lists = [list(o.operands) if isinstance(o, ir.And) else [o] for o in operands]
    first = term_lists[0]
    shared = 0
    while all(len(t) > shared for t in term_lists) and all(
        key(t[shared]) == key(first[shared]) for t in term_lists
    ):
        shared += 1
    if not shared:
        return ir.Or(operands=operands)
    tails = [and_(t[shared:]) for t in term_lists]
    return ir.And(operands=[*first[:shared], ir.Or(operands=tails)])
