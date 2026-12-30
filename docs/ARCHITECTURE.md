# Architecture

This document describes the current `simaticml-decoder` architecture: block decoding, project
indexing, filesystem and input-safety boundaries, deterministic outputs, and the evidence used to
make capability claims.

## 1. Product boundary

The decoder is an offline analysis tool for already-exported TIA Portal artifacts. It does not
attach to TIA Portal, invoke Openness, compile PLC software, write a TIA project, or promise that
its output can be imported back into TIA Portal.

There are two public processing modes:

- block mode decodes one exported block XML file, or a directory of independent block XML files,
  into readability-first SCL and/or JSON sidecars;
- project mode discovers a V21 export tree, adapts recognized XML artifacts, resolves conservative
  block and UDT references, and writes one analysis-only `project-manifest.json`.

The modes share hardened discovery and XML boundaries but have different outputs and failure
contracts. See [PROJECT_INPUT_CONTRACT.md](PROJECT_INPUT_CONTRACT.md) for normative project-mode
behavior.

## 2. Block decode pipeline

```mermaid
flowchart LR
    Input["bounded XML input"] --> Parse["parse.py"]
    Parse --> Model["model.py\nstable XML model"]
    Model --> Fold["fold.py\nFlgNet folder"]
    Fold --> IR["ir.py\nsemantic IR"]
    IR --> Emit["emit.py\nSCL and JSON"]
    Model --> SCL["scl_reconstruct.py\nSCL token reconstruction"]
    SCL --> Emit
```

### Parse and stable model

`parse.py` turns bounded XML into the typed syntax model in `model.py`. The model retains XML-facing
identity such as `UId`, programming language, interface sections, parts, calls, accesses, wires,
comments, and attributes needed for later diagnostics. Unknown source data is preserved where the
model has an explicit preservation field; it is not silently interpreted as executable logic.

### Fold and semantic IR

`fold.py` indexes the `FlgNet` graph, resolves driver/sink relationships, and folds supported LAD
and FBD forms into the expression and statement types in `ir.py`. `instructions.py` is a catalog of
known part shapes and pin vocabularies; it does not by itself prove that an instruction is
semantically qualified.

A network is treated as a sequence, because a later write overrides an earlier one. Folding has
three passes:

1. `order.py` puts the parts in execution order. The order comes from the wiring: depth-first from
   the power rail, branches from top to bottom, and never from `UId` values. Cyclic wiring raises a
   warning.
2. `fold.py` visits the parts in that order and builds one statement per write. Power flow stays an
   inline expression while that is exact. Just before a statement writes a tag that a still-needed
   expression reads, the expression is stored in a generated temporary such as `#w1`. `expr.py`
   decides whether two tags can share storage (members, array elements, slices, addresses).
3. `group.py` puts consecutive statements with the same condition into one IF and moves an edge
   expression into its only user when that does not change the result.

Named array indices keep their names in SCL. When the XML supplies a signed or unsigned decimal
`ConstantValue` of `5` for `IDX`, the folder treats `#buf[#IDX]` and `#buf[5]` as the same element.
An unresolved index or an unsupported value spelling makes any element under the known prefix a
possible match for a write. Seal-in detection requires stronger evidence to match differently
spelled operands. Their scopes, members, modifiers, slices and resolved indices must all agree.

The resulting rules are:

| Ladder element | SCL |
| --- | --- |
| Coil, negated coil | Plain assignment that always executes, never inside an IF |
| Set/reset coil | Assignment of `TRUE`/`FALSE` inside an IF; a coil wired after it receives the power flow that arrived at the set/reset coil |
| `Rs`, `Sr` | Two IFs; the dominant input is last (set for `Rs`, reset for `Sr`) |
| Box with `EN` | Statement inside an IF |
| Edge contact, box, or coil | Explicit logic; the memory bit is updated in every cycle |

`tests/test_ladder_equivalence.py` checks these rules by running a ladder simulator and the
translated statements side by side, on fixture networks and on generated ones. The simulator encodes
the same agreed rules, so it proves that the translation is consistent with them, not that they
match a real controller.

The folder keeps source identifiers on emitted IR and returns visible `Unhandled` values and
warnings when it cannot justify a translation. Readability and traceability take precedence over
producing plausible-looking SCL.

### Emit and SCL reconstruction

`emit.py` renders readability-first SCL and a JSON sidecar containing interface data, instruction
inventory, warnings, cross-references, and source trace information. Trace keys have the form
`<network>:<UId>`, because a `UId` is unique only within its network. Generated temporaries are
announced in the block header and are not part of the block interface. Native SCL compile units take
a separate reconstruction path through `scl_reconstruct.py`; they are not folded as `FlgNet`.

The JSON `xref` keys omit the leading `#` for plain local names such as `start`. A quoted
local root keeps its prefix so that `#"Motor 1"` and the global tag `"Motor 1"` have separate
entries.

When an `OpenCon` is the sole driver of an input, the network's JSON includes `unconnected_inputs`
in wire order. Each entry gives the receiving call or part `uid`, its `pin`, and the terminal's
`open_con_uid` (null if absent). This preserves the wiring even when the SCL omits an optional
FB argument. Networks without such inputs omit the field. If another wire targets the same
pin as an `OpenCon`, the decoder reports the conflict instead of treating the input as unused.

Output is analysis-only. Formatting, diagram layout, and importable source fidelity are outside the
current contract.

## 3. Project-index pipeline

```mermaid
flowchart LR
    Root["project export root"] --> Discover["project_discovery.py\nbounded deterministic walk"]
    Discover --> Adapt["project_xml.py\nV21 XML adaptation"]
    Adapt --> Records["project_model.py\nimmutable artifacts and diagnostics"]
    Records --> Resolve["project_index.py\nidentity and reference resolution"]
    Resolve --> Manifest["project_emit.py\natomic deterministic manifest"]
    CLI["cli.py --project"] --> Discover
```

`project.py` orchestrates the pipeline without widening the single-block parser's public contract.
Recognized V21 blocks and PLC types become immutable project artifacts. Unsupported artifact kinds,
non-V21 exports, missing versions, malformed inputs, and unresolved or ambiguous references remain
visible as structured diagnostics instead of aborting unrelated artifacts.

Resolution is conservative: an edge is emitted only when the target identity is unique under the
documented origin and path rules. Duplicate, ambiguous, and unresolved relationships are reported
deterministically. Cycles remain represented as ordinary edges and do not produce a dedicated
diagnostic.

`project_emit.py` writes the manifest through a temporary file and atomic replacement. The manifest
contains POSIX-normalized root-relative paths and declares its analysis-only, non-re-importable
output contract.

## 4. Filesystem and untrusted-input boundary

All input is untrusted. Block and project discovery share the policies in `input_policy.py`:

- bounded file size, tree depth, file count, XML element count, XML depth, text, attributes, and
  `FlgNet` counts;
- DTD/entity rejection and bounded, sanitized diagnostics;
- deterministic path ordering and per-artifact failure isolation;
- no fallback from secure traversal to ordinary path re-resolution.

`discovery.py` holds the one directory search. What varies is passed in:

- the platform, through the handle types in `handles.py`. `windows_handles.py` uses native handles
  and `posix_handles.py` uses directory descriptors with `O_NOFOLLOW`. Both open every child
  relative to its parent's open handle and reject links and reparse points;
- the reaction to a link or an exceeded limit. Block mode rejects the whole tree. Project mode
  records a diagnostic and continues.

Only the root and the folders on the current path are open at any time. The search notes the
identity, size and modification time of each file. Reading opens the file again from the root
handle and rejects it if any of these changed. A platform without the required primitives rejects
directory input rather than weakening the boundary.

Single-block/directory input may discover SIMATIC SD files so the tool can report their unsupported
or unpaired state, but their content is not parsed by a SIMATIC SD adapter today. Project mode
discovers XML files only; it does not currently inventory SIMATIC SD files.

## 5. Determinism and partial success

Discovery order, identities, reference edges, diagnostics, cross-references, and serialized
manifests are stable for unchanged input and configuration. Batch and project processing isolate
malformed or unsupported artifacts so useful independent results survive.

Partial success is explicit. Project artifacts use `complete`, `partial`, `preserved`, or `failed`
status, with structured diagnostics for every non-complete result. A failure to record an artifact
or write the manifest still produces a non-zero process result.

## 6. Evidence model

The repository distinguishes implementation evidence from format qualification:

- unit tests prove focused parser, folder, emitter, resolver, and policy behavior;
- integration tests prove the CLI and deterministic project pipeline against tracked fixtures;
- a native-format support claim additionally requires a representative, sanitized,
  redistributable fixture with provenance, expected output, and a non-skipping CI regression;
- manual inspection or an untracked production export may guide development but does not qualify a
  format.

The current status is maintained in [CAPABILITIES.md](CAPABILITIES.md). Dated plans and reports in
[`superpowers/`](superpowers/README.md) explain historical decisions but are not current behavior
authorities.
