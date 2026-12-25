"""The folded output must leave every tag with the value the ladder leaves.

Three layers: SCL texts approved by the maintainer, the real fixture networks run
against random inputs, and randomly wired networks that are full of tags which are
read and written several times.
"""

from __future__ import annotations

import random

import pytest

from ladder_sim import run_ir, run_ladder
from simaticml_decoder import emit, fold, ir, model, parse
from simaticml_decoder.model import Endpoint
from simaticml_decoder.model import EndpointKind as EK

GOLDEN = "golden/scl"
APPROVED = {
    "time_counter_network_1": ("PLC_1/Program blocks/999_MISC/TIME_COUNTER_FB.xml", 1),
    "device_state_network_1": ("Types/Blocks/deviceState.xml", 1),
    "motor_softstart_network_6": ("PLC_1/Program blocks/999_MISC/MotorSoftstart.xml", 6),
}


def _network(root, relative: str, index: int) -> model.Network:
    return parse.parse_file(str(root / "SimaticML" / relative)).block.networks[index - 1]


def _text(network: model.Network) -> str:
    """The statements of a network as SCL, without the header lines."""
    block = ir.DecodedBlock(name="B", kind="FB", interface=model.Interface())
    block.networks.append(fold.fold_network(network))
    lines = emit.emit_scl(block).splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("// Network"))
    return "\n".join(lines[start + 1 :]) + "\n"


@pytest.mark.parametrize("name", APPROVED)
def test_real_network_matches_the_approved_scl(project_fixture_root, name):
    expected = (project_fixture_root / GOLDEN / f"{name}.scl").read_text(encoding="utf-8")
    assert _text(_network(project_fixture_root, *APPROVED[name])) == expected


def test_reset_coil_and_coil_on_parallel_branches_match_the_approved_scl(project_fixture_root):
    net = Builder()
    contact = net.contact(net.rail, "X")
    net.part("RCoil", {"in": contact}, operand="X")
    net.part("Coil", {"in": contact}, operand="Y")
    expected = project_fixture_root / GOLDEN / "reset_coil_and_coil.scl"
    assert _text(net.build()) == expected.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# Side by side execution                                                       #
# --------------------------------------------------------------------------- #
def _assert_equivalent(network: model.Network, rng: random.Random, runs: int, scans: int):
    logic = fold.fold_network(network)
    names = _tags(network.source)
    for _ in range(runs):
        ladder = {name: _random_value(name, rng) for name in names}
        folded = dict(ladder)
        for _ in range(scans):
            for name in names:
                if rng.random() < 0.2:
                    ladder[name] = folded[name] = _random_value(name, rng)
            run_ladder(network.source, ladder)
            run_ir(logic.statements, folded)
            different = {n: (ladder[n], folded[n]) for n in names if ladder[n] != folded[n]}
            assert not different, f"(ladder, folded) = {different}\n{_text(network)}"


def _tags(net: model.FlgNet) -> list[str]:
    names: set[str] = set()
    for access in net.accesses.values():
        if isinstance(access.operand, model.Symbol) and access.operand.components:
            name = fold.ex.tag_ref(access).name
            if name == "#arr[#i]":
                continue
            names.add(name)
    if "#i" in names:
        names.update(f"#arr[{n}]" for n in range(3))
    return sorted(names)


def _random_value(name: str, rng: random.Random):
    if name == "#i":
        return rng.randrange(2)  # one Inc keeps it inside the array
    if name.endswith((".S", ".M", ".H")):
        return rng.choice([0, 1, 58, 59, 60])
    if name.startswith("#n") or name == "#deviceIcon":
        return rng.randrange(3)
    return rng.random() < 0.5


@pytest.mark.parametrize(
    ("relative", "index"),
    [
        *APPROVED.values(),
        ("PLC_1/Program blocks/999_MISC/TIME_COUNTER_FB.xml", 2),
        ("PLC_1/Program blocks/200_Alarms/AlarmsContainer.xml", 2),
        *(("PLC_1/Program blocks/999_MISC/MotorSoftstart.xml", i) for i in (1, 3, 4, 7, 12, 15)),
        *(("PLC_1/Program blocks/100_Inputs/Inputs_FB.xml", i) for i in (2, 3, 4)),
    ],
)
def test_real_network_behaves_like_the_ladder(project_fixture_root, relative, index):
    network = _network(project_fixture_root, relative, index)
    _assert_equivalent(network, random.Random(1), runs=60, scans=10)


@pytest.mark.parametrize("seed", range(300))
def test_random_network_behaves_like_the_ladder(seed):
    rng = random.Random(seed)
    _assert_equivalent(_random_network(rng), rng, runs=12, scans=6)


# --------------------------------------------------------------------------- #
# Building networks                                                            #
# --------------------------------------------------------------------------- #
class Builder:
    """Wires parts together. UIds are shuffled so that order can only come from wiring."""

    rail = ("rail", "")

    def __init__(self, rng: random.Random | None = None) -> None:
        self._uids = [str(uid) for uid in range(1, 400)]
        if rng:
            rng.shuffle(self._uids)
        self.net = model.FlgNet()
        self._sinks: dict[tuple[str, str], list[Endpoint]] = {self.rail: []}
        self._data: list[model.Wire] = []

    def access(self, name: str) -> str:
        uid = self._uids.pop()
        if name.isdecimal():
            target: model.Operand = model.Constant(value=name)
        elif name.startswith("arr["):
            index = name[4:-1]
            inner = model.Constant(value=index) if index.isdecimal() else _symbol(index)
            entry = model.Access(uid="", scope="LocalVariable", operand=inner)
            target = model.Symbol([model.Component("arr", access_modifier="Array", indices=[entry])])
        else:
            target = _symbol(name)
        self.net.accesses[uid] = model.Access(uid=uid, scope="LocalVariable", operand=target)
        return uid

    def part(self, name, power, negated=(), writes=None, **data) -> str:
        uid = self._uids.pop()
        self.net.parts[uid] = model.Part(uid=uid, name=name, negated_pins=list(negated))
        for pin, source in power.items():
            self._sinks.setdefault(source, []).append(Endpoint(EK.NAME_CON, uid, pin))
        for pin, tag in data.items():
            ends = [Endpoint(EK.IDENT_CON, self.access(tag)), Endpoint(EK.NAME_CON, uid, pin)]
            self._data.append(model.Wire("", ends))
        for pin, tag in (writes or {}).items():
            sink = Endpoint(EK.IDENT_CON, self.access(tag))
            self._sinks.setdefault((uid, pin), []).append(sink)
        return uid

    def contact(self, source, tag: str, negated: bool = False):
        pins = ["operand"] if negated else []
        return (self.part("Contact", {"in": source}, pins, operand=tag), "out")

    def build(self) -> model.Network:
        for (uid, pin), sinks in self._sinks.items():
            start = Endpoint(EK.POWERRAIL) if uid == "rail" else Endpoint(EK.NAME_CON, uid, pin)
            self.net.wires.append(model.Wire("", [start, *sinks]))
        self.net.wires += self._data
        return model.Network(index=1, language=model.Language.LAD, source=self.net)


def _symbol(name: str) -> model.Symbol:
    return model.Symbol([model.Component(name)])


def _random_network(rng: random.Random) -> model.Network:
    net = Builder(rng)
    bits = ["a", "b", "c", "arr[0]", "arr[1]", "arr[i]"]
    numbers = ["n1", "n2", "i"]
    flows = [net.rail]

    def bit():
        return rng.choice(bits)

    def flow():
        return rng.choice(flows[-4:])

    def flip(pin):
        return [pin] if rng.random() < 0.3 else []

    for _ in range(rng.randint(4, 14)):
        kind = rng.choice(
            "Contact Contact Contact O PContact NContact PBox Eq Coil Coil SCoil RCoil Rs Sr Inc "
            "Move".split()
        )
        if kind == "Contact":
            flows.append(net.contact(flow(), bit(), negated=rng.random() < 0.4))
        elif kind == "O":
            pins = {f"in{i}": flow() for i in range(1, rng.randint(3, 4))}
            flows.append((net.part("O", pins, flip("in1") + flip("out")), "out"))
        elif kind in ("PContact", "NContact"):
            flows.append((net.part(kind, {"pre": flow()}, operand=bit(), bit=bit()), "out"))
        elif kind == "PBox":
            flows.append((net.part(kind, {"in": flow()}, bit=bit()), "out"))
        elif kind == "Eq":
            data = {"in1": rng.choice(numbers), "in2": rng.choice(["0", "1", "n1"])}
            flows.append((net.part(kind, {"pre": flow()}, **data), "out"))
        elif kind == "Coil":
            uid = net.part(kind, {"in": flow()}, flip("operand"), operand=bit())
            flows.append((uid, "out"))
        elif kind in ("SCoil", "RCoil"):
            flows.append((net.part(kind, {"in": flow()}, operand=bit()), "out"))
        elif kind == "Rs":
            pins = {"r": flow(), "s1": flow()}
            flows.append((net.part(kind, pins, flip("r"), operand=bit()), "q"))
        elif kind == "Sr":
            flows.append((net.part(kind, {"s": flow(), "r1": flow()}, operand=bit()), "q"))
        elif kind == "Inc":
            flows.append((net.part(kind, {"en": flow()}, operand=rng.choice(["n1", "n2"])), "eno"))
        else:
            source = {"in": rng.choice(["0", "1"])}
            target = {"out1": rng.choice(["n1", "n2", "i"])}
            flows.append((net.part(kind, {"en": flow()}, writes=target, **source), "eno"))
    # Something to observe at the end of every open flow.
    net.part("Coil", {"in": flows[-1]}, operand="y")
    net.access("i")
    return net.build()
