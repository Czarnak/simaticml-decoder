"""Execution order of a LAD/FBD network, derived from its wiring.

A network runs from the power rail, top branch first, and finishes a branch before
starting the next one. A node waits until everything wired into it has been
evaluated. That is a depth-first topological order in which the wire list gives the
top-to-bottom order of the branches.

UIds are only a fallback for nodes that no power rail reaches (FBD networks). They
usually follow the drawing order, but the format does not promise it.
"""

from __future__ import annotations

from . import model


def execution_order(net: model.FlgNet) -> tuple[list[str], list[str]]:
    """Return ``(order, cyclic)``: every Part/Call UId in execution order, and the
    UIds that never became ready because they sit on a wire cycle. The latter are
    also appended to ``order`` so that nothing disappears from the output."""
    nodes = {**net.parts, **net.calls}
    waiting = dict.fromkeys(nodes, 0)
    successors: dict[str, list[str]] = {uid: [] for uid in nodes}
    roots: list[str] = []

    for wire in net.wires:
        if not wire.endpoints:
            continue
        source, *sinks = wire.endpoints
        for sink in sinks:
            if sink.kind != model.EndpointKind.NAME_CON or sink.uid not in nodes:
                continue
            if source.kind == model.EndpointKind.POWERRAIL:
                roots.append(sink.uid)
            elif source.kind == model.EndpointKind.NAME_CON and source.uid in nodes:
                waiting[sink.uid] += 1
                successors[source.uid].append(sink.uid)

    by_uid = sorted(nodes, key=_uid_key)
    order: list[str] = []
    done: set[str] = set()
    # An explicit stack: a long series of contacts must not hit Python's recursion limit.
    stack = [*reversed(by_uid), *reversed(roots)]
    while stack:
        uid = stack.pop()
        if uid in done or waiting[uid] > 0:
            continue
        done.add(uid)
        order.append(uid)
        for successor in successors[uid]:
            waiting[successor] -= 1
        stack.extend(reversed(successors[uid]))

    cyclic = [uid for uid in by_uid if uid not in done]
    return order + cyclic, cyclic


def _uid_key(uid: str) -> tuple[int, str]:
    return (int(uid), uid) if uid.isdecimal() else (1 << 62, uid)
