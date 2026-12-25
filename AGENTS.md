# Project overview

`simaticml-decoder` is an offline Python CLI for translating already-exported Siemens TIA Portal
SimaticML into readable SCL plus structured JSON. It also has a separate project-index mode for
inventorying an exported V21 tree and resolving conservative block and UDT references.

The tool is analysis-only. It does not attach to TIA Portal, use Openness, compile PLC software,
write a TIA project, or produce artifacts claimed to be re-importable.

## Processing architecture

There are two public modes with different output and failure contracts.

### Block decoding

```text
bounded XML -> parse.py -> model.py -> fold.py -> ir.py -> emit.py -> SCL + JSON
```

- `parse.py` and `model.py` preserve the relevant source structure and identity.
- `fold.py` converts supported LAD/FBD `FlgNet` forms into the semantic types in `ir.py`.
- `emit.py` renders readability-first SCL and the JSON sidecar.
- Native SCL compile units use `scl_reconstruct.py`; they are not folded as `FlgNet`.
- Unsupported constructs must remain visible through warnings or `Unhandled` output. Never invent
  plausible executable logic to hide an unsupported source form.

### Project indexing

```text
export root -> project_discovery.py -> project_xml.py -> project_model.py
            -> project_index.py -> project_emit.py -> project-manifest.json
```

- `project.py` coordinates this pipeline without widening the single-block parser contract.
- Discovery is bounded, deterministic, and anchored to securely opened filesystem objects.
- V21 block and PLC-type artifacts are adapted into immutable project records.
- References resolve only when the target identity is unique under the documented rules.
- The manifest is deterministic, analysis-only, and written by atomic replacement.

Keep the two modes separate. Block decoding produces per-block output; project mode produces one
inventory and reference manifest. See `docs/ARCHITECTURE.md` and
`docs/PROJECT_INPUT_CONTRACT.md` before changing either contract.

## Source layout

| Path | Role |
| --- | --- |
| `src/simaticml_decoder/parse.py` | Secure XML parsing and block extraction |
| `src/simaticml_decoder/model.py` | Stable XML-facing block model |
| `src/simaticml_decoder/order.py` | Execution order of the parts in a network |
| `src/simaticml_decoder/fold.py` | `FlgNet` graph folding in execution order |
| `src/simaticml_decoder/expr.py` | Expression helpers and storage-overlap checks |
| `src/simaticml_decoder/group.py` | Shared IF blocks and edge inlining |
| `src/simaticml_decoder/ir.py` | Semantic expression and statement model |
| `src/simaticml_decoder/emit.py` | SCL and JSON rendering |
| `src/simaticml_decoder/input_policy.py` | Shared untrusted-input limits and XML checks |
| `src/simaticml_decoder/discovery.py` | The one directory search, used by both modes |
| `src/simaticml_decoder/handles.py` | What the search needs from a platform |
| `src/simaticml_decoder/posix_handles.py` | POSIX descriptor-anchored traversal |
| `src/simaticml_decoder/windows_handles.py` | Windows handle-anchored traversal |
| `src/simaticml_decoder/project.py`, `project_*.py` | Project coordination, discovery, adaptation, indexing, and emission |
| `src/simaticml_decoder/cli.py` | Command-line interface and exit behavior |
| `tests/` | Unit, integration, corpus, CLI, and platform-gated tests |

## Development and verification

The package supports Python 3.11 and newer and intentionally has no runtime dependencies.

```powershell
python -m pip install -e ".[dev]"
python -m ruff check .
python -m pytest -q --cov=simaticml_decoder --cov-report=term-missing --cov-fail-under=80
```

Release validation additionally uses:

```powershell
python -m build
python -m twine check dist/*.whl
```

For behavior changes and bug fixes, start with a focused failing test when feasible. Run the full
Ruff and pytest/coverage gates before claiming completion. `windows_handles.py` is excluded from
aggregate coverage because its dedicated tests are platform-gated; do not weaken those tests or
the repository-wide 80% floor.

## Security and determinism invariants

Every input file and directory is untrusted.

- Preserve handle- or descriptor-anchored traversal. Never fall back to ordinary path
  re-resolution after the secure boundary has been established.
- Continue rejecting reparse points/symlinks where required by the public contract.
- Keep file, tree, XML, text, attribute, `FlgNet`, and reference budgets enforced before expensive
  processing.
- Reject DTD/entity input and keep diagnostics bounded and sanitized.
- Do not silently truncate, skip, or reinterpret malformed or unsupported artifacts.
- Keep discovery order, diagnostics, references, sidecars, and manifests deterministic for
  unchanged input and configuration.
- Preserve per-artifact failure isolation and atomic manifest replacement.

## Capability and fixture evidence

Implementation evidence is not the same as native-format qualification. A public format claim is
qualified only when a representative native fixture is committed, sanitized, redistributable,
provenanced, exercised by a non-skipping CI test, and paired with expected output or diagnostics.

Unit or synthetic tests may justify **implemented, not corpus-qualified**. Unlicensed local data,
manual inspection, skipped tests, or an untracked export must not be presented as format support.
Keep `docs/CAPABILITIES.md` aligned with this vocabulary and follow the fixture policy in
`CONTRIBUTING.md`.

## Key conventions

- Keep the runtime standard-library-only unless a dependency solves a demonstrated need and the
  packaging/security consequences are accepted.
- Prefer immutable records and pure transformations across parse, fold, IR, and project stages.
- Preserve source identifiers and trace information across transformations.
- Make unsupported behavior explicit; visible partial output is preferable to confident-looking
  fabrication.
- Treat SCL and JSON as analysis output, not recompilable or round-trip source.
- Do not use live or proprietary project data as committed fixtures without explicit provenance,
  redistribution permission, and redaction review.

## Documentation layout

`docs/` is organized by authority and audience:

| Path | Purpose |
| --- | --- |
| `docs/README.md` | Documentation entry point; every new public document must be listed here |
| `docs/ARCHITECTURE.md` | Current design and evidence boundaries |
| `docs/CAPABILITIES.md` | Current evidence-qualified support matrix |
| `docs/PROJECT_INPUT_CONTRACT.md` | Normative project-mode behavior |
| `docs/SIMATICML_READING_GUIDE.md` | Technical SimaticML reference |
| `docs/roadmap/` | Detailed tactical direction and acceptance status |
| `docs/superpowers/` | Historical specs, plans, decisions, and reports; not current authority |

The root `README.md` is the landing page and package readme. Keep setup, quick-start, scope, and the
documentation map there; put detailed procedure and design material under `docs/`. When behavior,
CLI flags, evidence status, or public contracts change, update the corresponding current document
in the same change.
