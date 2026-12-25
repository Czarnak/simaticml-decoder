"""Two small interpreters used to check that folding keeps a network's behaviour.

``run_ladder`` executes the wiring directly, one part at a time, the way a PLC scans
a network. ``run_ir`` executes the folded statements. Both change a plain
``{tag name: value}`` dict, so a test can run them side by side and compare.

They are deliberately naive and share no code with the folder: ``run_ladder`` has its
own idea of execution order, and neither knows about temporaries or grouping. This is
a model of the ladder, not of TIA Portal. The rules it encodes were agreed with the
maintainer: the last write wins, a P/N contact updates its memory bit in every scan,
and a set/reset coil passes its incoming power flow on (that last one is an assumption).
"""

from __future__ import annotations

import re

from simaticml_decoder import ir, model
from simaticml_decoder.model import EndpointKind as EK

_COMPARE = {
    "=": lambda a, b: a == b,
    "<>": lambda a, b: a != b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
}
_COMPARE_PART = {"Eq": "=", "Ne": "<>", "Lt": "<", "Le": "<=", "Gt": ">", "Ge": ">="}
_LITERALS = {"TRUE": True, "FALSE": False}


def _literal(text: str):
    return _LITERALS[text.upper()] if text.upper() in _LITERALS else int(text)


def _timer(state: dict, name: str, running) -> None:
    """A stand-in for TON: Q after three consecutive scans with IN."""
    count = state.get(f"{name}.#scans", 0) + 1 if running else 0
    state[f"{name}.#scans"] = count
    state[f"{name}.Q"] = count >= 3


# --------------------------------------------------------------------------- #
# Ladder                                                                       #
# --------------------------------------------------------------------------- #
def _tag(components, scope: str, state: dict) -> str:
    text = ".".join(
        (f'"{c.name}"' if scope == "GlobalVariable" and i == 0 else c.name)
        + "".join(f"[{_access(index, state)}]" for index in c.indices)
        for i, c in enumerate(components)
    )
    return text if scope == "GlobalVariable" else f"#{text}"


def _access(access: model.Access, state: dict):
    if isinstance(access.operand, model.Constant):
        try:
            return _literal(access.operand.value)
        except ValueError:
            return access.operand.value  # e.g. T#20s; the timer model ignores it
    return state.get(_tag(access.operand.components, access.scope, state))


def scan_order(net: model.FlgNet) -> list[str]:
    drivers = {
        uid: [
            w.endpoints[0].uid
            for w in net.wires
            for sink in w.endpoints[1:]
            if sink.kind == EK.NAME_CON and sink.uid == uid and w.endpoints[0].kind == EK.NAME_CON
        ]
        for uid in net.parts
    }
    order: list[str] = []

    def visit(uid: str) -> None:
        if uid in order or any(d not in order for d in drivers[uid]):
            return
        order.append(uid)
        for wire in net.wires:
            if wire.endpoints[0].kind == EK.NAME_CON and wire.endpoints[0].uid == uid:
                follow(wire)

    def follow(wire: model.Wire) -> None:
        for sink in wire.endpoints[1:]:
            if sink.kind == EK.NAME_CON:
                visit(sink.uid)

    for wire in net.wires:
        if wire.endpoints[0].kind == EK.POWERRAIL:
            follow(wire)
    assert len(order) == len(net.parts), "the simulator expects a network fed from the rail"
    return order


def run_ladder(net: model.FlgNet, state: dict) -> None:
    source = {
        (sink.uid, sink.pin): w.endpoints[0]
        for w in net.wires
        for sink in w.endpoints[1:]
        if sink.kind == EK.NAME_CON
    }
    flow: dict[tuple[str, str], object] = {}

    for uid in scan_order(net):
        part = net.parts[uid]
        pins = [pin for (owner, pin) in source if owner == uid]

        def value(pin: str, uid=uid, part=part):
            end = source[(uid, pin)]
            if end.kind == EK.POWERRAIL:
                result = True
            elif end.kind == EK.IDENT_CON:
                result = _access(net.accesses[end.uid], state)
            else:
                result = flow[(end.uid, end.pin)]
            return not result if pin in part.negated_pins else result

        def name(pin: str = "operand", uid=uid):
            access = net.accesses[source[(uid, pin)].uid]
            return _tag(access.operand.components, access.scope, state)

        def store(pin: str, result, uid=uid):
            for wire in net.wires:
                if (wire.endpoints[0].uid, wire.endpoints[0].pin) == (uid, pin):
                    for sink in wire.endpoints[1:]:
                        if sink.kind == EK.IDENT_CON:
                            target = net.accesses[sink.uid]
                            state[_tag(target.operand.components, target.scope, state)] = result

        kind = part.name
        if kind == "Contact":
            flow[(uid, "out")] = bool(value("in") and value("operand"))
        elif kind in _COMPARE_PART:
            result = _COMPARE[_COMPARE_PART[kind]](value("in1"), value("in2"))
            flow[(uid, "out")] = bool(value("pre") and result)
        elif kind in ("O", "A"):
            combined = (any if kind == "O" else all)([value(pin) for pin in pins])
            flow[(uid, "out")] = combined != ("out" in part.negated_pins)
        elif kind in ("PContact", "NContact", "PBox", "NBox"):
            contact = kind.endswith("Contact")
            signal = bool(value("operand" if contact else "in"))
            enabled = value("pre") if contact else True
            before = bool(state[name("bit")])
            changed = signal and not before if kind[0] == "P" else before and not signal
            flow[(uid, "out")] = bool(enabled and changed)
            state[name("bit")] = signal
        elif kind == "Coil":
            power = flow[(uid, "out")] = bool(
                flow[(source[(uid, "in")].uid, source[(uid, "in")].pin)]
                if source[(uid, "in")].kind == EK.NAME_CON
                else value("in")
            )
            state[name()] = power != ("operand" in part.negated_pins)
        elif kind in ("SCoil", "RCoil"):
            power = flow[(uid, "out")] = bool(value("in"))
            if power:
                state[name()] = kind == "SCoil"
        elif kind == "Rs":
            set_, reset = value("s1"), value("r")
            state[name()] = True if set_ else False if reset else state[name()]
            flow[(uid, "q")] = state[name()]
        elif kind == "Sr":
            set_, reset = value("s"), value("r1")
            state[name()] = False if reset else True if set_ else state[name()]
            flow[(uid, "q")] = state[name()]
        elif kind == "TON":
            timer = _tag(part.instance.components, part.instance.scope, state)
            _timer(state, timer, value("IN"))
            flow[(uid, "Q")] = state[f"{timer}.Q"]
        elif kind in ("Move", "Add", "Inc"):
            enabled = flow[(uid, "eno")] = bool(value("en"))
            if not enabled:
                continue
            if kind == "Move":
                store("out1", value("in"))
            elif kind == "Add":
                store("out", value("in1") + value("in2"))
            else:
                state[name()] += 1
        else:
            raise AssertionError(f"ladder simulator has no rule for {kind}")


# --------------------------------------------------------------------------- #
# Folded statements                                                            #
# --------------------------------------------------------------------------- #
def _resolve(name: str, state: dict) -> str:
    """Replace ``[#i]`` by the current index value."""
    return re.sub(r"\[(#\w+)\]", lambda m: f"[{state[m[1]]}]", name)


def _eval(expr: ir.Expr, state: dict):
    if isinstance(expr, ir.VarRef):
        return state[_resolve(expr.name, state)]
    if isinstance(expr, ir.Literal):
        try:
            return _literal(expr.value)
        except ValueError:
            return expr.value
    if isinstance(expr, ir.Not):
        return not _eval(expr.operand, state)
    if isinstance(expr, ir.And):
        return all(_eval(o, state) for o in expr.operands)
    if isinstance(expr, ir.Or):
        return any(_eval(o, state) for o in expr.operands)
    if isinstance(expr, ir.Compare):
        return _COMPARE[expr.op](_eval(expr.left, state), _eval(expr.right, state))
    raise AssertionError(f"unexpected expression {expr}")


def run_ir(statements: list[ir.Statement], state: dict) -> None:
    def write(target: ir.VarRef, value) -> None:
        state[_resolve(target.name, state)] = value

    for stmt in statements:
        if isinstance(stmt, ir.IfBlock):
            if _eval(stmt.condition, state):
                run_ir(stmt.body, state)
        elif isinstance(stmt, (ir.Assign, ir.TempAssign)):
            negate = isinstance(stmt, ir.Assign) and stmt.kind is ir.AssignKind.NEGATED
            value = _eval(stmt.value, state)
            write(stmt.target, not value if negate else value)
        elif isinstance(stmt, ir.FlipFlop):
            sequence = [(stmt.reset_expr, False), (stmt.set_expr, True)]
            for condition, value in reversed(sequence) if stmt.reset_priority else sequence:
                if _eval(condition, state):
                    write(stmt.target, value)
        elif isinstance(stmt, ir.BoxCall) and stmt.instruction == "TON":
            _timer(state, stmt.instance, _eval(stmt.inputs["IN"], state))
        elif isinstance(stmt, ir.BoxCall) and stmt.instruction == "Inc":
            target = stmt.inputs["operand"]
            write(target, _eval(target, state) + 1)
        elif isinstance(stmt, ir.BoxCall) and stmt.instruction in ("Move", "Add"):
            result = [_eval(value, state) for value in stmt.inputs.values()]
            for targets in stmt.outputs.values():
                for target in targets:
                    write(target, result[0] if stmt.instruction == "Move" else sum(result))
        else:
            raise AssertionError(f"unexpected statement {stmt}")
