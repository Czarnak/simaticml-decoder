"""Phase 2 output: the folded *semantics*, with no memory of the XML.

A network becomes an ordered list of statements. Rung conditions become a boolean
expression tree. Two cross-cutting commitments live here from the start:

* Traceability — every node carries the source ``uid``(s) it came from, so emit
  can map any rendered claim back to the net it was derived from.
* Loud failure — anything the folder could not interpret becomes an ``Unhandled``
  node carrying its part name + uid, so emit can surface it visibly instead of a
  silent omission (the worst possible failure in authoritative-looking SCL).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


# --------------------------------------------------------------------------- #
# Boolean / value expressions (rung conditions, comparison operands)          #
# --------------------------------------------------------------------------- #
@dataclass
class VarRef:
    """A resolved operand, already rendered to its display form by operand.py."""

    name: str  # e.g. "#FI_Forward", '"DB".field', "%MW100"
    uid: str | None = None
    # Storage this reference touches, for overlap checks (see expr.py). ``path`` is
    # the tag itself; ``index_paths`` are tags read to compute an array index.
    path: tuple = field(default=(), compare=False, repr=False)
    index_paths: tuple = field(default=(), compare=False, repr=False)


@dataclass
class Literal:
    value: str  # rendered constant, e.g. "0", "TRUE", "T#3s"
    uid: str | None = None


@dataclass(frozen=True)
class UnconnectedInput:
    """An explicit OpenCon source, retained even when the argument is omitted."""

    uid: str  # receiving call or part
    pin: str
    open_con_uid: str | None


@dataclass
class Not:
    operand: Expr


@dataclass
class And:
    operands: list[Expr] = field(default_factory=list)


@dataclass
class Or:
    operands: list[Expr] = field(default_factory=list)  # n-ary, matches O cardinality


@dataclass
class Compare:
    op: str  # "<" | "<=" | "=" | ">=" | ">" | "<>"
    left: Expr
    right: Expr
    uid: str | None = None


@dataclass
class Unhandled:
    """A construct parsed but not folded. Rendered loudly by emit, never dropped."""

    part_name: str
    uid: str | None = None
    note: str = ""


Expr = VarRef | Literal | UnconnectedInput | Not | And | Or | Compare | Unhandled


# --------------------------------------------------------------------------- #
# Statements (one rung's effect)                                              #
# --------------------------------------------------------------------------- #
class AssignKind(str, Enum):
    NORMAL = "normal"  # Coil           ->  target := <value>;
    NEGATED = "negated"  # negated Coil   ->  target := NOT <value>;
    SET = "set"  # SCoil          ->  target := TRUE;   (guarded by its rung)
    RESET = "reset"  # RCoil          ->  target := FALSE;  (guarded by its rung)


@dataclass
class Assign:
    """A coil. For SET/RESET, ``enable`` is the rung condition until ``group``
    moves it into an enclosing ``IfBlock``."""

    target: VarRef
    value: Expr
    kind: AssignKind = AssignKind.NORMAL
    is_latch: bool = False  # set when a structural seal-in was detected
    note: str | None = None  # surfaced by emit when load-bearing
    enable: Expr | None = None
    uid: str | None = None


@dataclass
class TempAssign:
    """A generated temporary holding a power-flow result.

    ``edge_memory`` marks the temporary of an edge instruction: the assignment to
    that memory bit follows directly after it.
    """

    target: VarRef
    value: Expr
    note: str | None = None
    edge_memory: bool = False
    uid: str | None = None


@dataclass
class FlipFlop:
    """Rs / Sr bistable. Rs is set-dominant (S1), Sr is reset-dominant (R1)."""

    target: VarRef
    set_expr: Expr
    reset_expr: Expr
    reset_priority: bool = False
    uid: str | None = None


@dataclass
class BoxCall:
    """A system FB/FC box: TON/TOF/TP, Move/Add/Inc, RD_LOC_T, ..."""

    instruction: str  # "TON", "Move", ...
    inputs: dict[str, Expr] = field(default_factory=dict)  # pin -> expression
    outputs: dict[str, list[VarRef]] = field(default_factory=dict)  # pin -> destinations
    instance: str | None = None  # rendered instance name, for system FBs
    enable: Expr | None = None  # the EN condition; None = always executed
    equation: str | None = None  # Calculate box only, in terms of its pin names
    writes: tuple = field(default=(), repr=False)  # storage paths it may change
    uid: str | None = None


@dataclass
class UserCall:
    """A Call/CallInfo to a user FC/FB — parameters self-documented in the XML."""

    name: str
    block_type: str  # FC | FB
    instance: str | None = None
    params: dict[str, Expr] = field(default_factory=dict)  # Input and InOut
    outputs: dict[str, list[VarRef]] = field(default_factory=dict)  # Output, ENO
    result: list[VarRef] = field(default_factory=list)  # Return value destinations
    enable: Expr | None = None
    writes: tuple = field(default=(), repr=False)
    uid: str | None = None


@dataclass
class IfBlock:
    """Statements that execute only while ``condition`` is TRUE. A normal coil is
    never placed here: it must write FALSE when its rung is FALSE."""

    condition: Expr
    body: list[Statement] = field(default_factory=list)


Statement = Assign | TempAssign | FlipFlop | BoxCall | UserCall | IfBlock | Unhandled


# --------------------------------------------------------------------------- #
# Network + block level                                                        #
# --------------------------------------------------------------------------- #
@dataclass
class NetworkLogic:
    index: int
    language: str
    title: str | None = None
    comment: str | None = None
    statements: list[Statement] = field(default_factory=list)  # folded LAD/FBD
    scl_text: str | None = None  # set for reconstructed SCL networks
    warnings: list[str] = field(default_factory=list)
    unconnected_inputs: list[UnconnectedInput] = field(default_factory=list)


@dataclass
class TagRef:
    """One side of the cross-reference table: where a tag is written / read."""

    network_index: int
    uid: str | None = None
    role: str = ""  # "write" | "read" + context (pin/operand)


@dataclass
class DecodedBlock:
    name: str
    kind: str
    interface: object  # model.Interface, carried through for the sidecar
    networks: list[NetworkLogic] = field(default_factory=list)
    xref: dict[str, list[TagRef]] = field(default_factory=dict)  # tag -> uses
    instruction_inventory: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
