---
name: kicad-lib-gate
description: "Deterministic conformance gate for kicad_lib — checks a staged part or the whole library against the footprint/symbol rules in .dsh/agents/worker.md (${REFERENCE} on F.Fab at 1.27/0.254, no F.Fab polygons, courtyard, pad layers, model path, pad↔pin match, symbol name = file name, allowed fields, manifest pins == symbol pins) and exits non-zero on any error. It also deletes every graphic on the user-drawings layer (Dwgs.User / User.Drawings) from the footprint it checks. Use before accepting a staged library part, before adding a components.db row, after any library edit, or when asked 'does this part pass the library rules / is the library consistent / verify the footprint format'."
allowed-tools: Bash(python:*), Bash(python3:*), Bash(uv:*)
---

# kicad-lib-gate — make "the worker checked it" a machine verdict

`worker.md` states a list of footprint/symbol format rules, and an agent that "looks at
it" will miss some of them — every claim of compliance should come from this script, not
from reading the rules. It parses the library, applies the rules, and exits **1** if any
rule at `error` severity fails.

It writes in exactly two situations, both of them the same deliberate edit: `check` removes
every graphic on the **user-drawings layer** (`Dwgs.User`, or the older `User.Drawings`)
from the footprint before judging it, and `tree --strip` does the same across the library.
`baseline` writes its output file. Nothing else is written.

Nothing here is judgement: no LLM, no network, no KiCad. Stdlib Python 3.10+.

## Run it

```pwsh
$py = ".venv\Scripts\python.exe"
$G  = ".dsh/skills/kicad-lib-gate/scripts/kicad_lib_gate.py"

# gate the part you are staging (file stem, MPN or C-number all work)
& $py $G check IC_TPS7A2033PDQNR-TP
& $py $G check --mpn TPS7A2033PDQNR-TP --require-db      # after the DB row exists
& $py $G check D_AOZ8844DT-TP C55191371 --json           # several at once, machine-readable

# the whole tree, with the historical debt grandfathered
& $py $G tree --baseline kicad_lib_gate.baseline.json --summary
& $py $G baseline kicad_lib_gate.baseline.json --errors-only   # re-record after a cleanup
```

Exit codes: **0** = no error-severity finding (warnings may still be printed),
**1** = at least one error, **2** = the gate could not run.

## Where it belongs in the workflow

| Step | Who runs it | Command |
|---|---|---|
| Worker finishes staging a part | worker, before it reports | `check <stem>` — must exit 0 |
| Lead before writing the `components.db` row | lead | `check --mpn <MPN>` |
| Lead after the row is written | lead | `check --mpn <MPN> --require-db` |
| After any bulk library edit | whoever edited | `tree --baseline …` — no new errors |
| First time a batch of footprints arrives | lead / worker | `tree --strip` once, then `tree --baseline …` |
| Reviewer / user asks "is this part OK" | anyone | `check <stem>` and paste the table |

An agent that returns a library part without a passing `check` has not done the job — the
gate output is the evidence, and its absence is the same as a failing one.

## What it checks

Rules are encoded from `.dsh/agents/worker.md` → *Library Format Requirements*.

**Footprint**

| Rule id | Requirement |
|---|---|
| `FP_FAB_REF_TEXT` | exactly one `(fp_text user "${REFERENCE}" …)` on **F.Fab**, font **1.27 1.27**, thickness **0.254** |
| `FP_FAB_POLY` | **no `fp_poly` on F.Fab** (lines, arcs, circles, rects are allowed) |
| `FP_DWGS_GRAPHICS` | **no graphics on the user-drawings layer** (`Dwgs.User` / `User.Drawings`) — the gate deletes them, see below |
| `FP_REF_SILKS` | a reference text on F.SilkS |
| `FP_VALUE_HIDDEN` | Value present and **hidden** |
| `FP_VALUE_MISMATCH` | footprint Value equals the symbol Value |
| `FP_PROP_BLANK` | `Description` / `Datasheet` / `Keywords` blank |
| `FP_COURTYARD` | at least one `F.CrtYd` primitive |
| `FP_PAD_LAYERS` | every pad on `F.Cu` (or `*.Cu`); **SMD pads also `F.Paste` + `F.Mask`** |
| `FP_MODEL_PATH` / `FP_MODEL_MISSING` | `${KIPRJMOD}/../kicad_lib/Step/<stem>.stp|.step`, file exists |
| `FP_PADS_VS_PINS` | pad numbers == symbol pin numbers |

**Symbol**

| Rule id | Requirement |
|---|---|
| `SYM_NAME_MISMATCH` | `(symbol "X")` matches `<X>.kicad_sym`, same for the footprint |
| `SYM_ONE_PER_FILE` | exactly one top-level symbol |
| `SYM_EXTRA_FIELD` | only Reference/Value/Footprint/Datasheet/Description |
| `SYM_FOOTPRINT_FIELD`, `SYM_DATASHEET_FIELD`, `SYM_DESC_FIELD` | those fields blank |
| `SYM_VALUE_EMPTY` | Value (product number) not empty |
| `SYM_PIN_UNSPECIFIED` | warn when pins are still `unspecified` (legitimate only when the datasheet has no pin table — say so in the report) |

**Cross-checks and naming**

| Rule id | Requirement |
|---|---|
| `NAME_PREFIX` | `<ProductType>_<FullProductNumber>` with a type from `worker.md`'s table |
| `MANIFEST_ENTRY` / `MANIFEST_LIB_ID` / `MANIFEST_PINS` | the `manifest.json` entry exists, its `lib_id`/`footprint` match the files, and **its pins equal the symbol's pins** (name + electrical type) |
| `DB_ROW` | with `--require-db`: a `components.db` row exists for the MPN |

`SYM_PIN_UNSPECIFIED` and `MANIFEST_PINS` are what catch the usual silent drift: a symbol
whose pin types were changed afterwards while the manifest still advertises the old ones.

## User-drawings graphics are deleted, not judged

Nothing belongs on a footprint's user-drawings layer in a library part: it is the board
designer's annotation layer, so vendor body outlines, corner marks and free text there are
noise that ships with every placement. The gate therefore **removes** them instead of
failing the part:

| Command | Behaviour |
|---|---|
| `check <stem>` | deletes every `fp_line` / `fp_poly` / `fp_arc` / `fp_circle` / `fp_rect` / `fp_curve` / `fp_text user` whose own `(layer …)` is `Dwgs.User` or `User.Drawings`, prints one `[INFO ]` line per file it changed, then gates what is left |
| `check --no-strip` | read-only: reports them as `FP_DWGS_GRAPHICS` and leaves the file alone |
| `tree` | survey, read-only: `FP_DWGS_GRAPHICS` findings show what is still in the tree |
| `tree --strip` | removes them across the library, one `[INFO ]` line per changed footprint |

Only the named block and the blank line it occupied disappear; every other byte — including
CRLF line endings, 150 of the 186 footprints use them — is preserved. Reference and Value
texts are never touched even if someone put them on that layer.

Because `check` now writes, a part reviewed by the gate is no longer byte-identical to what
the worker staged. That is intended: the removal is reported, so the change is never silent.

## Severity policy

`scripts/gate.json` holds one severity per rule: `error`, `warn` or `off`. Defaults make the
rules this project has enforced errors (F.Fab text and polygons, pad layers, pad↔pin,
name match, manifest agreement) and the deferred ones warnings (courtyard, hidden Value,
symbol extra fields/blank fields, pin types, model path). Change the file — never edit the
script to silence a rule. `--strict` turns every warning into an error for a clean library
sweep.

## Baseline: living with historical debt

The tree has pre-existing violations (41 footprints without a courtyard, 57 symbols with
vendor fields, older parts with drifted manifests). A gate that fails on day one is a gate
nobody runs, so record them once and only fail on **new** damage:

```pwsh
& $py $G baseline kicad_lib_gate.baseline.json --errors-only     # record
& $py $G tree --baseline kicad_lib_gate.baseline.json            # gate with them ignored
```

The baseline is `rule|target` pairs. Re-record it after each intentional cleanup, and check
the diff of the file — a growing baseline means the library is getting worse.

## Limits

- **`check` is the gate**; `tree` is a survey. A part is "gated" only when `check <stem>`
  exits 0; `tree --summary` output is for planning cleanups, not for accepting a part.
- It reads format, not engineering: it cannot tell whether a land pattern is right, a pin
  type is electrically true, or the datasheet matches. Those stay human/agent judgement.
- KiCad's own parse acceptance is not part of this gate (`kicad-cli fp/sym upgrade` remains
  a separate, optional check).
