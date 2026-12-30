"""Phase 2: model.* -> ir.* (the folding — the heart of the tool).

A network is a sequence, not a set of equations: a later write overrides an earlier
one, and power flow is computed once at the point where it is drawn. Folding keeps
both properties, in three passes:

1. ``order.execution_order`` puts the parts in execution order.
2. ``_NetFolder`` (here) visits them in that order and builds statements. Power flow
   stays an inline expression for as long as that is exact. Just before a statement
   writes a tag that a still-needed expression reads, that expression is stored in a
   generated temporary (``#w1``).
3. ``group`` puts consecutive statements with the same condition into one IF.

How each element translates:

* Coil -> a plain assignment that always executes.
* Set/reset coil, box with EN -> a statement guarded by its rung condition.
* Rs / Sr -> the dominant input is written last, so it wins (S1 for Rs, R1 for Sr).
* Edge -> explicit logic on its memory bit, which is updated in every cycle.

Every pin that is wired but not understood raises a warning. SCL networks are handed
to scl_reconstruct; STL/GRAPH networks are recorded as warnings.

Also builds the cross-reference table and instruction inventory for the sidecar.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from . import expr as ex
from . import group, instructions, ir, model, operand, scl_reconstruct
from .instructions import Category
from .order import execution_order

_COIL_KIND = {
    "Coil": ir.AssignKind.NORMAL,
    "SCoil": ir.AssignKind.SET,
    "RCoil": ir.AssignKind.RESET,
}

# (set, reset) input pins; the pin with the "1" is the dominant one.
_FLIPFLOP_PINS = {
    "Rs": ("s1", "r"),
    "Sr": ("s", "r1"),
}

# Render hints of boxes that become an operator instead of a call.
_OPERATOR_HINTS = frozenset({":=", "+", "-", "*", "/", "+1", "-1", "equation"})

# A shared expression with more tag references than this is stored in a temporary,
# because repeating it at every use can grow exponentially.
_MAX_SHARED_WEIGHT = 40


# --------------------------------------------------------------------------- #
# Block + network entry points                                                #
# --------------------------------------------------------------------------- #


def fold_block(doc: model.Document) -> ir.DecodedBlock:
    """model.Document -> ir.DecodedBlock (folded networks + xref + inventory)."""
    block = doc.block
    decoded = ir.DecodedBlock(
        name=block.name,
        kind=block.kind.value,
        interface=block.interface,
    )
    declared = {
        member.name.casefold() for section in block.interface.sections for member in section.members
    }

    for network in block.networks:
        logic, folder = _fold(network, declared)
        decoded.networks.append(logic)
        decoded.warnings.extend(logic.warnings)
        if folder is not None:
            for tag, refs in folder.xref.items():
                decoded.xref.setdefault(tag, []).extend(refs)
            for name, count in folder.inventory.items():
                decoded.instruction_inventory[name] = (
                    decoded.instruction_inventory.get(name, 0) + count
                )

    return decoded


def fold_network(net: model.Network) -> ir.NetworkLogic:
    """Fold one network into statements (or reconstructed SCL text)."""
    logic, _folder = _fold(net, set())
    return logic


def _fold(net: model.Network, declared: set[str]) -> tuple[ir.NetworkLogic, _NetFolder | None]:
    """Fold a network once, returning the logic and (for FlgNet) its folder so
    fold_block can harvest xref/inventory without re-folding."""
    logic = ir.NetworkLogic(
        index=net.index,
        language=net.language.value,
        title=net.title,
        comment=net.comment,
    )

    source = net.source
    if source is None:
        return logic, None  # empty network — nothing to render

    if isinstance(source, model.StructuredText):
        logic.scl_text = scl_reconstruct.reconstruct(source)
        return logic, None

    if isinstance(source, model.FlgNet):
        folder = _NetFolder(net.index, source, declared)
        logic.statements = group.nest(group.inline_edges(folder.statements))
        logic.warnings = folder.warnings
        logic.unconnected_inputs = list(folder.unconnected_inputs.values())
        return logic, folder

    # RawSource: STL / GRAPH / DB — parsed losslessly, rendering deferred in v0.
    lang = getattr(getattr(source, "language", None), "value", net.language.value)
    logic.warnings.append(
        f"Network {net.index}: {lang} network parsed but rendering is deferred in v0"
    )
    return logic, None


# --------------------------------------------------------------------------- #
# Per-network folder                                                          #
# --------------------------------------------------------------------------- #


@dataclass
class _Value:
    """The result on an output pin, and how many wired inputs still need it."""

    expr: ir.Expr
    pending: int
    note: str | None = None
    edge_memory: bool = False


class _NetFolder:
    """Visits the parts of one FlgNet in execution order and emits flat statements."""

    def __init__(self, index: int, net: model.FlgNet, declared: set[str]) -> None:
        self.index = index
        self.net = net
        self.statements: list[ir.Statement] = []
        self.warnings: list[str] = []
        self.xref: dict[str, list[ir.TagRef]] = {}
        self.inventory: dict[str, int] = {}

        # Wiring: what drives each input pin, and where each output pin goes.
        self.driver: dict[tuple[str, str], model.Endpoint] = {}
        self.unconnected_inputs: dict[tuple[str, str], ir.UnconnectedInput] = {}
        self._conflicting_inputs: set[tuple[str, str]] = set()
        self.sinks: dict[tuple[str, str], list[model.Endpoint]] = {}
        self.inputs: dict[str, list[str]] = {}
        self.outputs: dict[str, list[str]] = {}

        self._values: dict[tuple[str, str], _Value] = {}
        self._handled: set[tuple[str, str]] = set()  # input pins and negations used
        self._temp_values: dict[str, ir.Expr] = {}
        self._taken = declared | {
            component.name.casefold()
            for access in net.accesses.values()
            if isinstance(access.operand, model.Symbol)
            for component in access.operand.components[:1]
        }
        self._temp_count = 0

        self._index_wires()
        self._build_inventory()
        self._build_xref()
        self._visit_all()

    def _index_wires(self) -> None:
        for wire in self.net.wires:
            if not wire.endpoints:
                continue
            source, *sinks = wire.endpoints
            for sink in sinks:
                if sink.kind == model.EndpointKind.NAME_CON and sink.uid is not None:
                    self._index_input(sink.uid, sink.pin or "", source)
            if source.kind == model.EndpointKind.NAME_CON and source.uid is not None:
                out = (source.uid, source.pin or "")
                if out not in self.sinks:
                    self.outputs.setdefault(source.uid, []).append(out[1])
                self.sinks.setdefault(out, []).extend(sinks)

    def _index_input(self, uid: str, pin: str, source: model.Endpoint) -> None:
        key = (uid, pin)
        if key in self._conflicting_inputs:
            return
        is_open = source.kind == model.EndpointKind.OPEN_CON
        if key in self.driver and (is_open or key in self.unconnected_inputs):
            # A second wire makes omission unsafe, regardless of wire order.
            self._conflicting_inputs.add(key)
            self.unconnected_inputs.pop(key, None)
            self._warn(f"input '{pin}' of UId {uid} has conflicting wires including OpenCon")
            return
        self.driver[key] = source
        self.inputs.setdefault(uid, []).append(pin)
        if is_open:
            self.unconnected_inputs[key] = ir.UnconnectedInput(uid, pin, source.uid)

    def _build_inventory(self) -> None:
        for part in self.net.parts.values():
            self.inventory[part.name] = self.inventory.get(part.name, 0) + 1

    def _warn(self, message: str) -> None:
        self.warnings.append(f"Network {self.index}: {message}")

    # -- visiting ----------------------------------------------------------- #
    def _visit_all(self) -> None:
        order, cyclic = execution_order(self.net)
        if cyclic:
            self._warn(f"cyclic wiring at UId {', '.join(cyclic)}; order is not reliable")
        if self.net.labels:
            names = ", ".join(label.name for label in self.net.labels)
            self._warn(f"jump label(s) {names} are not shown in the output")
        for uid in order:
            if uid in self.net.calls:
                self._visit_call(uid, self.net.calls[uid])
            else:
                self._visit_part(uid, self.net.parts[uid])
            self._check_pins(uid)

    def _visit_part(self, uid: str, part: model.Part) -> None:
        spec = instructions.lookup(part.name)
        if spec is None:
            self._unhandled(uid, part.name, f"unknown instruction '{part.name}'")
            return
        visit = {
            Category.POWER_FLOW: self._visit_contact,
            Category.COMPARISON: self._visit_compare,
            Category.EDGE: self._visit_edge,
            Category.OR_JUNCTION: self._visit_junction,
            Category.AND_JUNCTION: self._visit_junction,
            Category.COIL: self._visit_coil,
            Category.FLIPFLOP: self._visit_flipflop,
            Category.BOX: self._visit_box,
        }[spec.category]
        visit(uid, part, spec)

    def _unhandled(self, uid: str, name: str, note: str) -> None:
        """Emit a visible marker, and assume the part may write whatever it touches."""
        self._warn(f"{note} (UId {uid})")
        touched = [ex.path_of(ref) for ref in self._connected_tags(uid)]
        self._protect(uid, [ex.ANY_GLOBAL, *touched])
        self.statements.append(ir.Unhandled(part_name=name, uid=uid, note=note))
        for pin in self.inputs.get(uid, []):
            self._handled.add((uid, pin))
        for pin in self.outputs.get(uid, []):
            self._set(uid, pin, ir.Unhandled(part_name=name, uid=uid))

    def _connected_tags(self, uid: str) -> Iterator[ir.VarRef]:
        endpoints = [self.driver[(uid, pin)] for pin in self.inputs.get(uid, [])]
        for pin in self.outputs.get(uid, []):
            endpoints += self.sinks[(uid, pin)]
        for endpoint in endpoints:
            if endpoint.kind == model.EndpointKind.IDENT_CON:
                value = self._access(endpoint.uid)
                if isinstance(value, ir.VarRef):
                    yield value

    def _check_pins(self, uid: str) -> None:
        """Anything wired or negated that no rule looked at must not vanish."""
        node = self.net.parts.get(uid) or self.net.calls[uid]
        for pin in self.inputs.get(uid, []):
            if (uid, pin) not in self._handled:
                self._warn(f"input '{pin}' of {node.name} (UId {uid}) is not translated")
        for pin in self.outputs.get(uid, []):
            if (uid, pin) not in self._values and self._consumers(uid, pin):
                self._warn(f"output '{pin}' of {node.name} (UId {uid}) is not translated")
                self._set(uid, pin, ir.Unhandled(part_name=node.name, uid=uid))
        if isinstance(node, model.Call) or instructions.lookup(node.name) is not None:
            for pin in node.negated_pins:
                if (uid, f"!{pin}") not in self._handled:
                    self._warn(f"negated pin '{pin}' of {node.name} (UId {uid}) is not translated")

    # -- reading pins -------------------------------------------------------- #
    def _access(self, uid: str | None) -> ir.Expr:
        access = self.net.accesses.get(uid or "")
        if access is None:
            return ir.Unhandled("Access", uid, "unresolved access reference")
        return ex.value_of(access)

    def _negated(self, uid: str, pin: str) -> bool:
        node = self.net.parts.get(uid) or self.net.calls.get(uid)
        if node is None or pin not in node.negated_pins:
            return False
        self._handled.add((uid, f"!{pin}"))
        return True

    def _read(self, uid: str, pin: str | None, unwired: ir.Expr | None = None) -> ir.Expr:
        """The value arriving at an input pin, including the pin's own negation.

        An unwired power-flow input counts as connected to the rail. Data inputs pass
        no default and become a visible marker instead.
        """
        if pin is None:
            return ex.POWER
        source = self.driver.get((uid, pin))
        self._handled.add((uid, pin))
        if (uid, pin) in self._conflicting_inputs:
            value = ir.Unhandled("conflicting input wires", uid)
        elif source is None:
            value = unwired
            if value is None:
                self._warn(f"input '{pin}' of UId {uid} is not wired")
                value = ir.Unhandled("open input", uid)
        elif source.kind == model.EndpointKind.POWERRAIL:
            value = ex.POWER
        elif source.kind == model.EndpointKind.IDENT_CON:
            value = self._access(source.uid)
        elif source.kind == model.EndpointKind.NAME_CON:
            value = self._take(source.uid or "", source.pin or "")
        elif source.kind == model.EndpointKind.OPEN_CON:
            self._warn(f"input '{pin}' of UId {uid} is unconnected (OpenCon)")
            value = self.unconnected_inputs[uid, pin]
        else:
            self._warn(f"input '{pin}' of UId {uid} is wired to an open branch")
            value = ir.Unhandled("open branch", uid)
        if self._negated(uid, pin):
            value = ir.Not(operand=value)
        return value

    def _take(self, uid: str, pin: str) -> ir.Expr:
        value = self._values.get((uid, pin))
        if value is None:
            return ir.Unhandled("unresolved power flow", uid)
        value.pending -= 1
        return value.expr

    def _operand(self, uid: str, pin: str = "operand") -> ir.VarRef | None:
        """The tag wired directly to a pin, or None."""
        if (uid, pin) in self._conflicting_inputs:
            return None
        source = self.driver.get((uid, pin))
        if source is None or source.kind != model.EndpointKind.IDENT_CON:
            return None
        value = self._access(source.uid)
        if not isinstance(value, ir.VarRef):
            return None
        self._handled.add((uid, pin))
        return value

    # -- writing pins and tags ------------------------------------------------ #
    def _consumers(self, uid: str, pin: str) -> int:
        nodes = (self.net.parts, self.net.calls)
        return sum(
            sink.kind == model.EndpointKind.NAME_CON and any(sink.uid in n for n in nodes)
            for sink in self.sinks.get((uid, pin), [])
        )

    def _destinations(self, uid: str, pin: str) -> list[ir.VarRef]:
        found = []
        for sink in self.sinks.get((uid, pin), []):
            if sink.kind == model.EndpointKind.IDENT_CON:
                value = self._access(sink.uid)
                if isinstance(value, ir.VarRef):
                    found.append(value)
                else:
                    self._warn(f"output '{pin}' of UId {uid} has no usable destination")
        return found

    def _set(
        self,
        uid: str,
        pin: str,
        expression: ir.Expr,
        note: str | None = None,
        edge_memory: bool = False,
    ) -> None:
        """Publish the result on an output pin for the inputs wired to it."""
        if self._negated(uid, pin):
            expression = ir.Not(operand=expression)
        value = _Value(expression, self._consumers(uid, pin), note, edge_memory)
        self._values[(uid, pin)] = value
        if value.pending > 1 and ex.weight(expression) > _MAX_SHARED_WEIGHT:
            self._store(value, uid)

    def _new_temp(self) -> ir.VarRef:
        while True:
            self._temp_count += 1
            name = f"w{self._temp_count}"
            if name not in self._taken:
                return ir.VarRef(name=f"#{name}", path=("#", name))

    def _store(self, value: _Value, uid: str | None) -> None:
        """Move a pending value into a temporary."""
        temp = self._new_temp()
        self._temp_values[temp.name] = value.expr
        self.statements.append(
            ir.TempAssign(
                target=temp,
                value=value.expr,
                note=value.note,
                edge_memory=value.edge_memory,
                uid=uid,
            )
        )
        value.expr = temp

    def _protect(self, uid: str, paths: Iterable[ex.Path], inputs_read: bool = False) -> None:
        """Call before node ``uid`` writes ``paths``.

        Stores every value that depends on them and is still needed by a *later*
        node. A value needed only by this node is read before it writes, so unless
        ``inputs_read`` says that already happened, its own inputs do not count.
        """
        paths = tuple(paths)
        own: dict[tuple[str, str], int] = {}
        for pin in [] if inputs_read else self.inputs.get(uid, []):
            source = self.driver[(uid, pin)]
            if source.kind == model.EndpointKind.NAME_CON:
                source_pin = (source.uid or "", source.pin or "")
                own[source_pin] = own.get(source_pin, 0) + 1
        for source_pin, value in self._values.items():
            if value.pending > own.get(source_pin, 0) and ex.any_overlap(
                ex.reads(value.expr), paths
            ):
                self._store(value, source_pin[0])

    def _hold(self, expression: ir.Expr, paths: Iterable[ex.Path], uid: str) -> ir.Expr:
        """An already-read value that must survive a write to ``paths``."""
        if not ex.any_overlap(ex.reads(expression), paths):
            return expression
        value = _Value(expression, 1)
        self._store(value, uid)
        return value.expr

    # -- contacts, comparisons, junctions -------------------------------------- #
    def _visit_contact(self, uid: str, part: model.Part, spec: instructions.Spec) -> None:
        incoming = self._read(uid, spec.power_in, ex.POWER)
        self._set(uid, "out", ex.and_([incoming, self._read(uid, "operand")]))

    def _visit_compare(self, uid: str, part: model.Part, spec: instructions.Spec) -> None:
        incoming = self._read(uid, spec.power_in, ex.POWER)
        compare = ir.Compare(
            op=spec.render or "=",
            left=self._read(uid, "in1"),
            right=self._read(uid, "in2"),
            uid=uid,
        )
        self._set(uid, "out", ex.and_([incoming, compare]))

    def _visit_junction(self, uid: str, part: model.Part, spec: instructions.Spec) -> None:
        pins = sorted(self.inputs.get(uid, []), key=operand.pin_sort_key)
        branches = [self._read(uid, pin) for pin in pins]
        if not branches:
            self._set(uid, "out", ex.POWER)
        elif spec.category == Category.OR_JUNCTION:
            self._set(uid, "out", ex.or_(branches))
        else:
            self._set(uid, "out", ex.and_(branches))

    # -- edges ------------------------------------------------------------------ #
    def _visit_edge(self, uid: str, part: model.Part, spec: instructions.Spec) -> None:
        bit = self._operand(uid, "bit")
        if bit is None:
            self._unhandled(uid, part.name, f"edge '{part.name}' has no memory bit")
            return
        if spec.power_in == "in":
            # PBox/NBox: the incoming power flow *is* the monitored signal.
            incoming, signal = ex.POWER, self._read(uid, "in", ex.POWER)
        else:
            incoming, signal = self._read(uid, spec.power_in, ex.POWER), self._read(uid, "operand")
        if ex.weight(signal) > 1:  # used twice below, so give it a name
            shared = _Value(signal, 2)
            self._store(shared, uid)
            signal = shared.expr

        falling = spec.render == "falling"
        now = ir.Not(operand=signal) if falling else signal
        before = bit if falling else ir.Not(operand=bit)
        described = f" of {signal.name}" if isinstance(signal, ir.VarRef) else ""
        self._set(
            uid,
            "out",
            ex.and_([incoming, now, before]),
            note=f"{spec.render} edge{described}",
            edge_memory=True,
        )
        # The memory bit follows the signal in every cycle, also when the contact in
        # front is open: a signal that is already TRUE gives no late pulse.
        self._protect(uid, [ex.path_of(bit)], inputs_read=True)
        self.statements.append(ir.Assign(target=bit, value=signal, uid=uid))

    # -- coils and flip-flops ------------------------------------------------------ #
    def _visit_coil(self, uid: str, part: model.Part, spec: instructions.Spec) -> None:
        target = self._operand(uid)
        kind = _COIL_KIND[part.name]
        if target is None:
            self._unhandled(uid, part.name, f"coil '{part.name}' has no operand")
            return
        if "operand" in part.negated_pins and kind is ir.AssignKind.NORMAL:
            self._negated(uid, "operand")
            kind = ir.AssignKind.NEGATED

        written = [ex.path_of(target)]
        self._protect(uid, written)
        value = self._read(uid, spec.power_in, ex.POWER)

        if kind in (ir.AssignKind.SET, ir.AssignKind.RESET):
            if self._consumers(uid, "out"):
                # A set/reset coil passes its incoming power flow on, not its stored state.
                value = self._hold(value, written, uid)
            stored = ir.Literal("TRUE" if kind is ir.AssignKind.SET else "FALSE")
            self.statements.append(
                ir.Assign(target=target, value=stored, kind=kind, enable=_guard(value), uid=uid)
            )
            self._set(uid, "out", value)
            return

        is_latch = kind is ir.AssignKind.NORMAL and self._seals_in(value, target)
        note = f"seal-in latch: {target.name} feeds back into its own rung" if is_latch else None
        self.statements.append(
            ir.Assign(target=target, value=value, kind=kind, is_latch=is_latch, note=note, uid=uid)
        )
        # The coil has just stored the power flow, so the tag reads back the same value.
        through = target if kind is ir.AssignKind.NORMAL else ir.Not(operand=target)
        self._set(uid, "out", through)

    def _same_tag(self, left: ir.VarRef, right: ir.VarRef) -> bool:
        if left.name == right.name:
            return True
        # A shared storage path alone cannot prove feedback (e.g. two bit slices).
        if left.path != right.path or left.uid is None or right.uid is None:
            return False
        key = ex.static_symbol_key(self.net.accesses.get(left.uid))
        return key is not None and key == ex.static_symbol_key(self.net.accesses.get(right.uid))

    def _seals_in(self, expression: ir.Expr, target: ir.VarRef, under_or: bool = False) -> bool:
        """Does the tag hold itself through a non-negated contact in a parallel branch?"""
        if isinstance(expression, ir.VarRef):
            if expression.name in self._temp_values:
                return self._seals_in(self._temp_values[expression.name], target, under_or)
            return under_or and self._same_tag(expression, target)
        if isinstance(expression, (ir.And, ir.Or)):
            inside = under_or or isinstance(expression, ir.Or)
            return any(self._seals_in(o, target, inside) for o in expression.operands)
        return False

    def _visit_flipflop(self, uid: str, part: model.Part, spec: instructions.Spec) -> None:
        target = self._operand(uid)
        if target is None:
            self._unhandled(uid, part.name, f"flip-flop '{part.name}' has no operand")
            return
        written = [ex.path_of(target)]
        self._protect(uid, written)
        values = {}
        for role, pin in zip(("set", "reset"), _FLIPFLOP_PINS[part.name], strict=True):
            if (uid, pin) not in self.driver:
                self._warn(f"input '{pin}' of {part.name} (UId {uid}) is not wired")
            values[role] = self._read(uid, pin, ir.Literal("FALSE"))
        # Both inputs are sampled before the first write; only the second one can see it.
        dominant = "reset" if part.name == "Sr" else "set"
        values[dominant] = self._hold(values[dominant], written, uid)
        self.statements.append(
            ir.FlipFlop(
                target=target,
                set_expr=values["set"],
                reset_expr=values["reset"],
                reset_priority=dominant == "reset",
                uid=uid,
            )
        )
        self._set(uid, "q", target)

    # -- boxes ------------------------------------------------------------------------ #
    def _visit_box(self, uid: str, part: model.Part, spec: instructions.Spec) -> None:
        as_operator = spec.render in _OPERATOR_HINTS
        instance = _instance_ref(part.instance) if part.instance else None
        in_place = self._operand(uid) if spec.render in ("+1", "-1") else None
        if spec.render in ("+1", "-1") and in_place is None:
            self._unhandled(uid, part.name, f"box '{part.name}' has no operand")
            return

        outputs: dict[str, list[ir.VarRef]] = {}
        results: dict[str, ir.VarRef] = {}
        for pin in self.outputs.get(uid, []):
            if pin == spec.power_out:
                continue
            targets = self._result_targets(uid, pin, instance, results)
            if targets:
                outputs[pin] = targets
        written = [ex.path_of(target) for targets in outputs.values() for target in targets]
        if in_place is not None:
            written.append(ex.path_of(in_place))
        if instance is not None:
            written.append(ex.path_of(instance))
        eno_wired = bool(self.sinks.get((uid, "eno"))) and spec.power_out == "eno"
        eno = None
        if eno_wired and not as_operator and not part.disabled_eno:
            eno = self._new_temp()
        if not as_operator and instance is None:
            # The catalog does not say which pins of a system function are in/out.
            written += [ex.path_of(ref) for ref in self._connected_tags(uid)]

        self._protect(uid, written)
        enable = self._read(uid, spec.power_in, ex.POWER) if spec.power_in == "en" else ex.POWER
        if eno_wired:
            enable = self._hold(enable, written, uid)
        inputs = {pin: self._read(uid, pin) for pin in self.inputs.get(uid, []) if pin != "en"}
        self.statements.append(
            ir.BoxCall(
                instruction=part.name,
                inputs=inputs,
                outputs={**outputs, "ENO": [eno]} if eno else outputs,
                instance=instance.name if instance else None,
                enable=_guard(enable),
                equation=part.equation,
                writes=tuple(written),
                uid=uid,
            )
        )
        self._publish(uid, results)
        if eno_wired:
            if eno is None and not part.disabled_eno:
                self._warn(
                    f"ENO of {part.name} (UId {uid}) is shown as its EN condition; "
                    "a runtime error that clears ENO is not shown"
                )
            self._publish_eno(uid, ex.and_([enable, eno]) if eno else enable)

    def _publish_eno(self, uid: str, value: ir.Expr) -> None:
        for target in self._destinations(uid, "eno"):
            self._protect(uid, [ex.path_of(target)], inputs_read=True)
            value = self._hold(value, [ex.path_of(target)], uid)
            self.statements.append(ir.Assign(target=target, value=value, uid=uid))
        self._set(uid, "eno", value)

    def _result_targets(
        self,
        uid: str,
        pin: str,
        instance: ir.VarRef | None,
        results: dict[str, ir.VarRef],
    ) -> list[ir.VarRef]:
        """Destinations of an output pin. If other parts read the pin, ``results`` gets
        the tag they should read: the instance member, the first destination, or a new
        temporary. The caller publishes it once the statement has been emitted."""
        targets = self._destinations(uid, pin)
        node = self.net.parts.get(uid) or self.net.calls[uid]
        if targets and pin in node.negated_pins:
            self._warn(f"negated output '{pin}' of UId {uid} is written without the negation")
            self._handled.add((uid, f"!{pin}"))
        if self._consumers(uid, pin):
            if instance is not None:
                results[pin] = ir.VarRef(name=f"{instance.name}.{pin}", path=(*instance.path, pin))
            else:
                targets = targets or [self._new_temp()]
                results[pin] = targets[0]
        return targets

    def _publish(self, uid: str, results: dict[str, ir.VarRef]) -> None:
        for pin, result in results.items():
            self._set(uid, pin, result)

    # -- user calls --------------------------------------------------------------------- #
    def _visit_call(self, uid: str, call: model.Call) -> None:
        instance = _instance_ref(call.instance) if call.instance else None
        sections = {param.name: param.section for param in call.parameters}
        outputs: dict[str, list[ir.VarRef]] = {}
        results: dict[str, ir.VarRef] = {}
        returned: list[ir.VarRef] = []
        for pin in self.outputs.get(uid, []):
            if pin == "eno":
                continue
            targets = self._result_targets(uid, pin, instance, results)
            if sections.get(pin) == "Return":
                returned = targets
            elif targets:
                outputs[pin] = targets
        eno_wired = bool(self.sinks.get((uid, "eno")))
        if eno_wired:
            outputs["ENO"] = [self._new_temp()]

        # The called block may change any global tag, and everything passed in/out.
        written: list[ex.Path] = [ex.ANY_GLOBAL]
        written += [ex.path_of(target) for targets in outputs.values() for target in targets]
        written += [ex.path_of(target) for target in returned]
        if instance is not None:
            written.append(ex.path_of(instance))
        for name, section in sections.items():
            in_out = self._operand(uid, name) if section == "InOut" else None
            if in_out is not None:
                written.append(ex.path_of(in_out))

        self._protect(uid, written)
        enable = self._read(uid, "en", ex.POWER)
        if eno_wired:
            enable = self._hold(enable, written, uid)
        wired = [pin for pin in self.inputs.get(uid, []) if pin != "en"]
        ordered = [name for name in sections if name in wired]
        ordered += [pin for pin in wired if pin not in sections]
        params = {}
        for pin in ordered:
            # Only ordinary FB inputs can be omitted without losing a required
            # argument or a negation. The instance value is unknown to the decoder.
            if (
                (uid, pin) in self.unconnected_inputs
                and call.block_type == "FB"
                and sections.get(pin) == "Input"
                and pin not in call.negated_pins
            ):
                self._handled.add((uid, pin))
                continue
            params[pin] = self._read(uid, pin)
        self.statements.append(
            ir.UserCall(
                name=call.name,
                block_type=call.block_type,
                instance=instance.name if instance else None,
                params=params,
                outputs=outputs,
                result=returned,
                enable=_guard(enable),
                writes=tuple(written),
                uid=uid,
            )
        )
        self._publish(uid, results)
        if eno_wired:
            self._publish_eno(uid, ex.and_([enable, outputs["ENO"][0]]))

    # -- cross-reference --------------------------------------------------- #
    def _build_xref(self) -> None:
        for wire in self.net.wires:
            if not wire.endpoints:
                continue
            src, *sinks = wire.endpoints
            if src.kind == model.EndpointKind.IDENT_CON:
                for sink in sinks:
                    if sink.kind == model.EndpointKind.NAME_CON and sink.uid is not None:
                        role = self._role_for_input(sink.uid, sink.pin or "")
                        self._add_xref(src.uid, role)
            elif src.kind == model.EndpointKind.NAME_CON:
                for sink in sinks:
                    if sink.kind == model.EndpointKind.IDENT_CON:
                        self._add_xref(sink.uid, "write")

    def _role_for_input(self, target_uid: str, pin: str) -> str:
        call = self.net.calls.get(target_uid)
        if call is not None:
            section = next((p.section for p in call.parameters if p.name == pin), "")
            return {
                "Input": "read",
                "Output": "write",
                "InOut": "readwrite",
                "Return": "write",
            }.get(section, "read")

        part = self.net.parts.get(target_uid)
        spec = instructions.lookup(part.name) if part is not None else None
        if spec is not None and spec.category == Category.EDGE and pin == "bit":
            return "readwrite"
        if part is not None and pin == "operand":
            if spec is not None and spec.category in (Category.COIL, Category.FLIPFLOP):
                return "write"
            if part.name in ("Inc", "Dec"):
                return "readwrite"
        return "read"

    def _add_xref(self, access_uid: str | None, role: str) -> None:
        access = self.net.accesses.get(access_uid or "")
        if access is None or isinstance(access.operand, model.Constant):
            return  # constants are not tags
        if access.operand is None:
            return
        tag = _tag_name(access)
        self.xref.setdefault(tag, []).append(
            ir.TagRef(network_index=self.index, uid=access.uid, role=role)
        )


# --------------------------------------------------------------------------- #
# Small leaf helpers                                                           #
# --------------------------------------------------------------------------- #


def _guard(condition: ir.Expr) -> ir.Expr | None:
    """A statement condition; None when the statement always executes."""
    return None if condition is ex.POWER else condition


def _instance_ref(instance: model.Instance) -> ir.VarRef:
    """The tag that holds the data of a system FB or FB call."""
    return ex.tag_ref(
        model.Access(
            uid="",
            scope=instance.scope or "LocalVariable",
            operand=model.Symbol(components=instance.components),
        )
    )


def _tag_name(access: model.Access) -> str:
    name = operand.render(access)
    # A quoted local root needs its prefix to distinguish it from a global tag.
    return name if name.startswith('#"') else name.removeprefix("#")
