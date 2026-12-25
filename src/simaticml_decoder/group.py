"""Readability passes over the ordered statements of one network.

Both passes keep the result of the network unchanged:

* ``inline_edges`` removes the temporary of an edge that is used only once, by
  moving the memory-bit update behind the statement that uses the edge.
* ``nest`` puts consecutive statements with the same condition into one ``IF``.

Only guarded statements (set/reset coils, boxes and calls with EN) are nested. A
normal coil has no guard, so it always stays outside.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from . import expr as ex
from . import ir


# --------------------------------------------------------------------------- #
# What a statement reads and writes                                            #
# --------------------------------------------------------------------------- #
def writes(stmt: ir.Statement) -> tuple[ex.Path, ...]:
    """Storage paths a statement may change."""
    if isinstance(stmt, (ir.Assign, ir.TempAssign, ir.FlipFlop)):
        return (ex.path_of(stmt.target),)
    if isinstance(stmt, (ir.BoxCall, ir.UserCall)):
        return stmt.writes
    return ()


def _map(stmt: ir.Statement, fn: Callable[[ir.Expr], ir.Expr]) -> ir.Statement:
    """Rebuild a flat statement with ``fn`` applied to every expression it reads."""
    if isinstance(stmt, ir.TempAssign):
        return replace(stmt, value=fn(stmt.value))
    if isinstance(stmt, ir.FlipFlop):
        return replace(stmt, set_expr=fn(stmt.set_expr), reset_expr=fn(stmt.reset_expr))
    if isinstance(stmt, ir.Unhandled):
        return stmt
    enable = None if stmt.enable is None else fn(stmt.enable)
    if isinstance(stmt, ir.Assign):
        return replace(stmt, value=fn(stmt.value), enable=enable)
    if isinstance(stmt, ir.BoxCall):
        return replace(stmt, inputs={p: fn(e) for p, e in stmt.inputs.items()}, enable=enable)
    return replace(stmt, params={p: fn(e) for p, e in stmt.params.items()}, enable=enable)


def _names_read(stmt: ir.Statement) -> list[str]:
    names: list[str] = []

    def collect(expression: ir.Expr) -> ir.Expr:
        names.extend(ref.name for ref in ex.refs(expression))
        return expression

    _map(stmt, collect)
    return names


# --------------------------------------------------------------------------- #
# Edges                                                                        #
# --------------------------------------------------------------------------- #
def inline_edges(stmts: list[ir.Statement]) -> list[ir.Statement]:
    """``#w1 := e; #bit := s; X(#w1)``  ->  ``X(e); #bit := s``.

    Allowed only when X is the single user of ``#w1``, follows directly, and
    neither changes what ``e`` and ``s`` read nor reads the memory bit itself.
    """
    uses = Counter(name for stmt in stmts for name in _names_read(stmt))
    out: list[ir.Statement] = []
    i = 0
    while i < len(stmts):
        temp, following = stmts[i], stmts[i + 1 : i + 3]
        if (
            isinstance(temp, ir.TempAssign)
            and temp.edge_memory
            and len(following) == 2
            and uses[temp.target.name] == 1
            and _can_inline(temp, *following)
        ):
            memory, user = following
            name, edge = temp.target.name, temp.value
            out.append(_map(user, lambda e, name=name, edge=edge: ex.substitute(e, name, edge)))
            out.append(replace(memory, note=temp.note))
            i += 3
        else:
            out.append(temp)
            i += 1
    return out


def _can_inline(temp: ir.TempAssign, memory: ir.Statement, user: ir.Statement) -> bool:
    bit = writes(memory)
    changed = writes(user)
    if isinstance(user, ir.TempAssign) and user.edge_memory:
        return False  # must stay next to its own memory update
    if temp.target.name not in _names_read(user):
        return False
    if ex.any_overlap(changed, (*ex.reads(temp.value), *ex.reads(memory.value), *bit)):
        return False
    touched: list[ex.Path] = []

    def collect(expression: ir.Expr) -> ir.Expr:
        touched.extend(ex.reads(expression))
        return expression

    _map(user, collect)
    return not ex.any_overlap(touched, bit)


# --------------------------------------------------------------------------- #
# Shared IF blocks                                                             #
# --------------------------------------------------------------------------- #
@dataclass
class _OpenIf:
    block: ir.IfBlock
    keys: list[tuple]
    changed: list[ex.Path] = field(default_factory=list)

    def still_holds(self) -> bool:
        """False once the body may have changed the condition's own operands."""
        return not ex.any_overlap(self.changed, ex.reads(self.block.condition))


def nest(stmts: list[ir.Statement]) -> list[ir.Statement]:
    """Turn guarded statements into nested IF blocks.

    A statement joins an open IF when that IF's condition is a leading part of its
    own condition and nothing executed since could have changed it.
    """
    root: list[ir.Statement] = []
    stack: list[_OpenIf] = []
    for stmt in stmts:
        condition = getattr(stmt, "enable", None)
        if condition is None:
            stack.clear()
            root.append(stmt)
            continue

        parts = ex.terms(condition)
        keys = [ex.key(part) for part in parts]
        used = depth = 0
        for frame in stack:
            size = len(frame.keys)
            if keys[used : used + size] != frame.keys or not frame.still_holds():
                break
            used += size
            depth += 1
        del stack[depth:]

        if used < len(parts):
            block = ir.IfBlock(condition=ex.and_(parts[used:]))
            (stack[-1].block.body if stack else root).append(block)
            stack.append(_OpenIf(block, keys[used:]))
        bare = replace(stmt, enable=None)
        stack[-1].block.body.append(bare)
        for frame in stack:
            frame.changed.extend(writes(bare))
    return root
