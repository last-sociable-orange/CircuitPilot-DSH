#!/usr/bin/env python3
"""kicad_lib_gate.py — deterministic conformance gate for kicad_lib/.

A single-file, stdlib-only checker that turns the footprint/symbol rules in
.dsh/agents/worker.md ("Library Format Requirements") into pass/fail verdicts.

Two writes are deliberate: `check` strips every graphic on the user-drawings
layer (``Dwgs.User`` / ``User.Drawings``) out of the footprint it is checking
before it judges it (``--no-strip`` reports instead), and `tree --strip` does the
same for the whole library. Nothing on a user-drawings layer belongs in a
library footprint, so the gate deletes it rather than asking. `baseline` writes
its output file; no other command touches the library.

    python kicad_lib_gate.py check IC_TPS7A2033PDQNR-TP
    python kicad_lib_gate.py check --mpn TPS7A2033PDQNR-TP --require-db
    python kicad_lib_gate.py tree --summary
    python kicad_lib_gate.py tree --baseline kicad_lib_gate.baseline.json
    python kicad_lib_gate.py baseline kicad_lib_gate.baseline.json --errors-only

Exit status: 0 = no error-severity finding, 1 = at least one error,
2 = the gate could not run (missing library, bad arguments).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

# --------------------------------------------------------------------------
# library layout


def find_project_root() -> Path:
    here = Path(__file__).resolve()
    for parent in [here, *here.parents]:
        if (parent / "kicad_lib" / "components.db").exists() or (
            parent / ".dsh" / "skills"
        ).is_dir():
            if (parent / "kicad_lib").is_dir():
                return parent
    return Path.cwd()


ROOT = find_project_root()
LIB = ROOT / "kicad_lib"
SYMBOLS = LIB / "Symbol" / "Symbol"
STD_SYMBOLS = LIB / "Symbol" / "Standard" / "Standard.kicad_sym"
FOOTPRINTS = LIB / "Footprint" / "Footprint.pretty"
STD_FOOTPRINTS = LIB / "Footprint" / "Standard.pretty"
STEP = LIB / "Step"
MANIFEST = LIB / "manifest.json"
DB = LIB / "components.db"

PRODUCT_TYPES = {
    "R", "RN", "RT", "C", "IC", "D", "L", "Q", "CON", "SW", "XTAL", "RLY",
    "M", "TP", "FB", "F", "BAT", "XFMR", "SPK", "MIC", "ANT", "DIO",
}

DEFAULT_FIELDS = {"Reference", "Value", "Footprint", "Datasheet", "Description"}

# The user-drawings layer under both its KiCad 7+ name and the older spelling,
# and the footprint nodes that draw something (pads and properties are not
# graphics, so they are never candidates).
DRAWING_LAYERS = ("Dwgs.User", "User.Drawings")
GRAPHIC_OPS = ("fp_line", "fp_poly", "fp_arc", "fp_circle", "fp_rect", "fp_curve",
               "fp_text")

# --------------------------------------------------------------------------
# severity policy


@dataclass
class Policy:
    severity: dict[str, str] = field(default_factory=dict)

    def level(self, rule: str) -> str:
        return self.severity.get(rule, "error")


DEFAULT_POLICY = {
    # A gate that fails on everything is a gate nobody runs. These encode the
    # current project decision: the rules the user has actually enforced are
    # errors, the ones deferred ("report only") are warnings.
    "FP_FAB_REF_TEXT": "error",
    "FP_FAB_POLY": "error",
    "FP_DWGS_GRAPHICS": "warn",
    "FP_REF_SILKS": "warn",
    "FP_VALUE_HIDDEN": "warn",
    "FP_VALUE_MISMATCH": "warn",
    "FP_PROP_BLANK": "warn",
    "FP_COURTYARD": "warn",
    "FP_PAD_LAYERS": "error",
    "FP_MODEL_PATH": "warn",
    "FP_MODEL_MISSING": "warn",
    "FP_PADS_VS_PINS": "error",
    "SYM_NAME_MISMATCH": "error",
    "SYM_ONE_PER_FILE": "error",
    "SYM_EXTRA_FIELD": "warn",
    "SYM_FOOTPRINT_FIELD": "warn",
    "SYM_DATASHEET_FIELD": "warn",
    "SYM_DESC_FIELD": "warn",
    "SYM_VALUE_EMPTY": "error",
    "SYM_PIN_UNSPECIFIED": "warn",
    "NAME_PREFIX": "warn",
    "MANIFEST_ENTRY": "error",
    "MANIFEST_LIB_ID": "error",
    "MANIFEST_PINS": "error",
    "DB_ROW": "warn",
    "PARSE_ERROR": "error",
}


def load_policy() -> Policy:
    cfg = Path(__file__).with_name("gate.json")
    if not cfg.exists():
        return Policy(dict(DEFAULT_POLICY))
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Policy(dict(DEFAULT_POLICY))
    merged = dict(DEFAULT_POLICY)
    merged.update({str(k): str(v) for k, v in (data.get("severity") or {}).items()})
    return Policy(merged)


# --------------------------------------------------------------------------
# s-expression reader


def tokenize(text: str):
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
        elif ch == "(" or ch == ")":
            yield ch
            i += 1
        elif ch == '"':
            j = i + 1
            buf = []
            while j < n:
                c = text[j]
                if c == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                    continue
                if c == '"':
                    j += 1
                    break
                buf.append(c)
                j += 1
            yield ("str", "".join(buf))
            i = j
        else:
            j = i
            while j < n and text[j] not in ' \t\r\n()"':
                j += 1
            yield ("atom", text[i:j])
            i = j


def parse(text: str):
    """Parse into nested lists of ('atom'|'str', value). Returns list of nodes."""
    stack: list[list] = [[]]
    for tok in tokenize(text):
        if tok == "(":
            stack.append([])
        elif tok == ")":
            if len(stack) == 1:
                raise ValueError("unbalanced ) in file")
            node = stack.pop()
            stack[-1].append(node)
        else:
            stack[-1].append(tok)
    if len(stack) != 1:
        raise ValueError("unbalanced ( in file")
    return stack[0]


def head(node) -> str | None:
    if isinstance(node, list) and node and isinstance(node[0], tuple) and node[0][0] == "atom":
        return node[0][1]
    return None


def children(node, name: str):
    for child in node:
        if head(child) == name:
            yield child


def atom(node, index=1) -> str | None:
    if isinstance(node, list) and len(node) > index:
        v = node[index]
        if isinstance(v, tuple):
            return v[1]
    return None


def find_pairs(node, name: str):
    """[(key, value)] for `(name "k" "v" ...)` children."""
    for child in children(node, name):
        k = atom(child, 1)
        v = atom(child, 2)
        if k is not None:
            yield k, (v if v is not None else "")


def numeric(node, name: str) -> float | None:
    for child in children(node, name):
        if len(child) > 1 and isinstance(child[1], tuple):
            try:
                return float(child[1][1])
            except ValueError:
                return None
    return None


def walk(node):
    """Depth-first walk over every list node."""
    if isinstance(node, list):
        for child in node:
            yield child
            yield from walk(child)


def size_pair(node) -> tuple[float, float] | None:
    for child in walk(node):
        if head(child) == "size":
            vals = [c[1] for c in child[1:] if isinstance(c, tuple)]
            if len(vals) >= 2:
                try:
                    return float(vals[0]), float(vals[1])
                except ValueError:
                    return None
    return None


def thickness(node) -> float | None:
    for child in walk(node):
        if head(child) == "thickness":
            try:
                return float(atom(child, 1) or "")
            except ValueError:
                return None
    return None


# --------------------------------------------------------------------------
# findings


@dataclass
class Finding:
    rule: str
    target: str
    message: str
    severity: str = "error"

    def as_dict(self) -> dict:
        return {"rule": self.rule, "severity": self.severity, "target": self.target,
                "message": self.message}


# --------------------------------------------------------------------------
# symbol model


@dataclass
class SymbolInfo:
    path: Path
    name: str | None = None
    props: dict[str, str] = field(default_factory=dict)
    pins: dict[str, tuple[str, str]] = field(default_factory=dict)  # number -> (name, type)
    top_level_symbols: int = 0


def read_symbol(path: Path) -> SymbolInfo:
    info = SymbolInfo(path=path)
    text = path.read_text(encoding="utf-8", errors="replace")
    tree = parse(text)
    roots = [n for n in tree if head(n) == "kicad_symbol_lib"]
    if not roots:
        raise ValueError("no (kicad_symbol_lib …) root")
    for node in roots:
        for sym in children(node, "symbol"):
            name = atom(sym, 1) or ""
            # unit symbols are named "<top>_<unit>_<style>"
            if re.search(r"_\d+_\d+$", name):
                continue
            info.top_level_symbols += 1
            if info.name is None:
                info.name = name
                for k, v in find_pairs(sym, "property"):
                    info.props.setdefault(k, v)
            for unit in children(sym, "symbol"):
                for pin in children(unit, "pin"):
                    ptype = atom(pin, 1) or "unspecified"
                    number = None
                    pname = ""
                    for sub in pin:
                        if head(sub) == "number":
                            number = atom(sub, 1)
                        elif head(sub) == "name":
                            pname = atom(sub, 1) or ""
                    if number is not None:
                        info.pins[number] = (pname, ptype)
    return info


# --------------------------------------------------------------------------
# user-drawings layer: detection and removal


def is_drawing_graphic(head: str, block: str) -> bool:
    """True when this footprint node draws something on a user-drawings layer."""
    if head not in GRAPHIC_OPS:
        return False
    if head == "fp_text" and not re.match(r"\(\s*fp_text\s+user\b", block):
        return False  # reference/value texts are fields, not graphics
    layers = "|".join(re.escape(name) for name in DRAWING_LAYERS)
    return re.search(r'\(layer\s+"(?:' + layers + r')"', block) is not None


def child_spans(text: str) -> list[tuple[int, int]]:
    """Character spans of every direct child of the root list, strings aware."""
    spans: list[tuple[int, int]] = []
    depth = 0
    start: int | None = None
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == "(":
            depth += 1
            if depth == 2:
                start = i
        elif ch == ")":
            if depth == 2 and start is not None:
                spans.append((start, i + 1))
                start = None
            depth = max(0, depth - 1)
        i += 1
    return spans


def strip_drawing_graphics(text: str) -> tuple[str, list[str]]:
    """Delete every user-drawings graphic from footprint source text.

    Returns the new text and the list of node heads that were removed. The rest
    of the file is left byte-identical: only the removed blocks and the blank
    line they sat on disappear.
    """
    removals: list[tuple[int, int]] = []
    heads: list[str] = []
    for start, end in child_spans(text):
        block = text[start:end]
        m = re.match(r"\(\s*([A-Za-z_][\w-]*)", block)
        if not m or not is_drawing_graphic(m.group(1), block):
            continue
        removals.append((start, end))
        heads.append(m.group(1))
    if not removals:
        return text, []
    out: list[str] = []
    cursor = 0
    for start, end in removals:
        s = start
        while s > cursor and text[s - 1] in " \t":
            s -= 1
        e = end
        while e < len(text) and text[e] in " \t":
            e += 1
        if e + 1 < len(text) and text[e:e + 2] == "\r\n":
            e += 2
        elif e < len(text) and text[e] in "\r\n":
            e += 1
        out.append(text[cursor:s])
        cursor = e
    out.append(text[cursor:])
    return "".join(out), heads


def strip_footprint_file(path: Path) -> tuple[int, list[str]]:
    """Strip a footprint in place, preserving its line endings exactly."""
    with open(path, encoding="utf-8", newline="") as fh:
        text = fh.read()
    new_text, heads = strip_drawing_graphics(text)
    if heads:
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(new_text)
    return len(heads), heads


# --------------------------------------------------------------------------
# footprint model


@dataclass
class Pad:
    number: str
    kind: str
    layers: list[str]


@dataclass
class FootprintInfo:
    path: Path
    name: str | None = None
    props: dict[str, str] = field(default_factory=dict)
    pads: list[Pad] = field(default_factory=list)
    fab_texts: list[tuple[str | None, tuple[float, float] | None, float | None]] = field(
        default_factory=list)
    fab_polys: int = 0
    courtyard_prims: int = 0
    ref_texts: list[tuple[str | None, str, bool]] = field(default_factory=list)
    model_path: str | None = None
    drawing_graphics: dict[str, int] = field(default_factory=dict)


def layer_of(node) -> str | None:
    for child in children(node, "layer"):
        return atom(child, 1)
    return None


def read_footprint(path: Path) -> FootprintInfo:
    info = FootprintInfo(path=path)
    text = path.read_text(encoding="utf-8", errors="replace")
    tree = parse(text)
    roots = [n for n in tree if head(n) in ("footprint", "module")]
    if not roots:
        raise ValueError("no (footprint …) root")
    root = roots[0]
    info.name = atom(root, 1)
    for k, v in find_pairs(root, "property"):
        info.props.setdefault(k, v)
    for pad in children(root, "pad"):
        number = atom(pad, 1) or ""
        kind = atom(pad, 2) or ""
        layers = []
        for sub in children(pad, "layers"):
            layers = [c[1] for c in sub[1:] if isinstance(c, tuple)]
        info.pads.append(Pad(number=number, kind=kind, layers=layers))
    for op in ("fp_poly", "fp_line", "fp_arc", "fp_circle", "fp_rect", "fp_curve"):
        for blk in children(root, op):
            if layer_of(blk) == "F.Fab":
                if op == "fp_poly":
                    info.fab_polys += 1
            if layer_of(blk) == "F.CrtYd":
                info.courtyard_prims += 1
            if layer_of(blk) in DRAWING_LAYERS:
                info.drawing_graphics[op] = info.drawing_graphics.get(op, 0) + 1
    for txt in children(root, "fp_text"):
        if layer_of(txt) in DRAWING_LAYERS and (atom(txt, 1) or "") == "user":
            info.drawing_graphics["fp_text"] = info.drawing_graphics.get("fp_text", 0) + 1
    for txt in children(root, "fp_text"):
        kind = atom(txt, 1) or ""
        body = atom(txt, 2) or ""
        lay = layer_of(txt)
        if kind == "user" and "${REFERENCE}" in body:
            info.fab_texts.append((lay, size_pair(txt), thickness(txt)))
        elif kind in ("reference", "value"):
            hidden = any(isinstance(c, tuple) and c[1] in ("hide", "hide_yes") for c in txt) or any(
                head(c) == "hide" and (atom(c, 1) in (None, "yes")) for c in txt
            )
            info.ref_texts.append((lay, kind + ":" + body, hidden))
    # KiCad 10 stores reference/value as properties with an implicit layer
    for key in ("Reference", "Value"):
        for node in children(root, "property"):
            if atom(node, 1) == key:
                lay = layer_of(node)
                hidden = any(head(c) == "hide" and atom(c, 1) in (None, "yes") for c in node)
                info.ref_texts.append((lay, key + ":" + (atom(node, 2) or ""), hidden))
    for model in children(root, "model"):
        info.model_path = atom(model, 1)
    return info


# --------------------------------------------------------------------------
# rule implementations


def check_symbol(info: SymbolInfo, stem: str, policy: Policy, out: list[Finding]) -> None:
    tgt = info.path.name

    if info.top_level_symbols != 1:
        out.append(Finding("SYM_ONE_PER_FILE", tgt,
                           f"{info.top_level_symbols} top-level symbols; exactly one required",
                           policy.level("SYM_ONE_PER_FILE")))
    if info.name != stem:
        out.append(Finding("SYM_NAME_MISMATCH", tgt,
                           f"symbol declares '{info.name}', file is '{stem}.kicad_sym'",
                           policy.level("SYM_NAME_MISMATCH")))

    extra = sorted(set(info.props) - DEFAULT_FIELDS)
    if extra:
        out.append(Finding("SYM_EXTRA_FIELD", tgt,
                           "non-standard fields: " + ", ".join(extra),
                           policy.level("SYM_EXTRA_FIELD")))
    for key, rule in (("Footprint", "SYM_FOOTPRINT_FIELD"), ("Datasheet", "SYM_DATASHEET_FIELD"),
                      ("Description", "SYM_DESC_FIELD")):
        if info.props.get(key, "").strip():
            out.append(Finding(rule, tgt, f"{key} must be blank, is '{info.props[key]}'",
                               policy.level(rule)))
    if not info.props.get("Value", "").strip():
        out.append(Finding("SYM_VALUE_EMPTY", tgt, "Value (product number) is empty",
                           policy.level("SYM_VALUE_EMPTY")))
    unspecified = [n for n, (_, t) in info.pins.items() if t == "unspecified"]
    if unspecified:
        out.append(Finding("SYM_PIN_UNSPECIFIED", tgt,
                           f"{len(unspecified)}/{len(info.pins)} pins still 'unspecified': "
                           + ", ".join(unspecified[:8]) + ("…" if len(unspecified) > 8 else ""),
                           policy.level("SYM_PIN_UNSPECIFIED")))


def check_footprint(info: FootprintInfo, stem: str, mpn: str, policy: Policy,
                    out: list[Finding]) -> None:
    tgt = info.path.name

    if info.name != stem:
        out.append(Finding("SYM_NAME_MISMATCH", tgt,
                           f"footprint declares '{info.name}', file is '{stem}.kicad_mod'",
                           policy.level("SYM_NAME_MISMATCH")))

    # ${REFERENCE} on F.Fab, one, 1.27/0.254
    if not info.fab_texts:
        out.append(Finding("FP_FAB_REF_TEXT", tgt,
                           'no (fp_text user "${REFERENCE}" …) block',
                           policy.level("FP_FAB_REF_TEXT")))
    else:
        if len(info.fab_texts) > 1:
            out.append(Finding("FP_FAB_REF_TEXT", tgt,
                               f"{len(info.fab_texts)} ${'{'}REFERENCE{'}'} blocks; exactly one allowed",
                               policy.level("FP_FAB_REF_TEXT")))
        for lay, size, thick in info.fab_texts:
            if lay != "F.Fab":
                out.append(Finding("FP_FAB_REF_TEXT", tgt,
                                   f'${{REFERENCE}} on layer {lay}, must be F.Fab',
                                   policy.level("FP_FAB_REF_TEXT")))
            if size is None or abs(size[0] - 1.27) > 0.005 or abs(size[1] - 1.27) > 0.005:
                out.append(Finding("FP_FAB_REF_TEXT", tgt,
                                   f"${{REFERENCE}} font size {size}, worker.md requires 1.27 1.27",
                                   policy.level("FP_FAB_REF_TEXT")))
            elif thick is None or abs(thick - 0.254) > 0.0005:
                out.append(Finding("FP_FAB_REF_TEXT", tgt,
                                   f"${{REFERENCE}} stroke {thick}, worker.md requires 0.254",
                                   policy.level("FP_FAB_REF_TEXT")))

    if info.fab_polys:
        out.append(Finding("FP_FAB_POLY", tgt,
                           f"{info.fab_polys} fp_poly on F.Fab; F.Fab must carry no polygon",
                           policy.level("FP_FAB_POLY")))

    if info.drawing_graphics:
        total = sum(info.drawing_graphics.values())
        detail = ", ".join(f"{n} {op}" for op, n in sorted(info.drawing_graphics.items()))
        out.append(Finding("FP_DWGS_GRAPHICS", tgt,
                           f"{total} graphic(s) on the user-drawings layer ({detail}); "
                           f"the gate removes these, run without --no-strip",
                           policy.level("FP_DWGS_GRAPHICS")))

    # Reference silk text
    ref_silk = [t for t in info.ref_texts if t[1].startswith("reference:") or
                t[1].startswith("Reference:")]
    if not any(lay in ("F.SilkS", None) for lay, _, _ in ref_silk):
        out.append(Finding("FP_REF_SILKS", tgt, "no reference text on F.SilkS",
                           policy.level("FP_REF_SILKS")))

    # Value hidden and equal to the MPN
    val = [t for t in info.ref_texts if t[1].lower().startswith("value:")]
    if not val:
        out.append(Finding("FP_VALUE_HIDDEN", tgt, "no Value text/property in footprint",
                           policy.level("FP_VALUE_HIDDEN")))
    else:
        if not all(h for _, _, h in val):
            out.append(Finding("FP_VALUE_HIDDEN", tgt, "Value text is visible; worker.md says hide it",
                               policy.level("FP_VALUE_HIDDEN")))
        shown = val[0][1].split(":", 1)[1].strip()
        if mpn and shown and shown != mpn:
            out.append(Finding("FP_VALUE_MISMATCH", tgt,
                               f"Value '{shown}' != symbol Value '{mpn}'",
                               policy.level("FP_VALUE_MISMATCH")))

    for key in ("Description", "Datasheet", "Keywords"):
        if info.props.get(key, "").strip():
            out.append(Finding("FP_PROP_BLANK", tgt,
                               f"{key} must be blank, is '{info.props[key]}'",
                               policy.level("FP_PROP_BLANK")))

    if info.courtyard_prims == 0:
        out.append(Finding("FP_COURTYARD", tgt, "no F.CrtYd primitives (courtyard missing)",
                           policy.level("FP_COURTYARD")))

    for pad in info.pads:
        present = set(pad.layers)

        def has(layer: str) -> bool:
            suffix = layer.split(".", 1)[1]
            return layer in present or any(
                l.startswith("*.") and l.split(".", 1)[1] == suffix for l in present
            )

        if not has("F.Cu"):
            out.append(Finding("FP_PAD_LAYERS", tgt,
                               f"pad {pad.number} has no F.Cu layer ({', '.join(pad.layers)})",
                               policy.level("FP_PAD_LAYERS")))
        if pad.kind in ("smd", "connect"):
            missing = [l for l in ("F.Paste", "F.Mask") if not has(l)]
            if missing:
                out.append(Finding("FP_PAD_LAYERS", tgt,
                                   f"SMD pad {pad.number} missing {', '.join(missing)}",
                                   policy.level("FP_PAD_LAYERS")))

    # model path
    if not info.model_path:
        out.append(Finding("FP_MODEL_PATH", tgt, "no (model …) block",
                           policy.level("FP_MODEL_PATH")))
    else:
        want = f"${{KIPRJMOD}}/../kicad_lib/Step/{stem}"
        if not info.model_path.startswith("${KIPRJMOD}/../kicad_lib/Step/"):
            out.append(Finding("FP_MODEL_PATH", tgt,
                               f"model path '{info.model_path}' is not ${'{'}KIPRJMOD{'}'}/../kicad_lib/Step/…",
                               policy.level("FP_MODEL_PATH")))
        elif not info.model_path.rsplit("/", 1)[-1].startswith(stem + "."):
            out.append(Finding("FP_MODEL_PATH", tgt,
                               f"model file '{info.model_path.rsplit('/', 1)[-1]}' is not named after '{stem}'",
                               policy.level("FP_MODEL_PATH")))
        stepfile = resolve_model_path(info.model_path)
        if not stepfile.exists():
            out.append(Finding("FP_MODEL_MISSING", tgt,
                               f"referenced STEP does not exist: {stepfile.relative_to(ROOT)}",
                               policy.level("FP_MODEL_MISSING")))


def check_pads_vs_pins(sym: SymbolInfo, fp: FootprintInfo, policy: Policy,
                       out: list[Finding]) -> None:
    pins = set(sym.pins)
    pads = {p.number for p in fp.pads if p.number}
    if not pins or not pads:
        return
    if pins != pads:
        only_sym = sorted(pins - pads)
        only_pad = sorted(pads - pins)
        bits = []
        if only_sym:
            bits.append("pins without pad: " + ", ".join(only_sym))
        if only_pad:
            bits.append("pads without pin: " + ", ".join(only_pad))
        out.append(Finding("FP_PADS_VS_PINS", fp.path.name,
                           f"{len(pins)} symbol pins vs {len(pads)} pads — " + "; ".join(bits),
                           policy.level("FP_PADS_VS_PINS")))


def resolve_model_path(model: str) -> Path:
    """Map a footprint (model …) path onto a real file on disk."""
    p = model.strip()
    if p.startswith("${KIPRJMOD}/../"):
        return ROOT / p[len("${KIPRJMOD}/../"):]
    if p.startswith("${KIPRJMOD}/"):
        return ROOT / p[len("${KIPRJMOD}/"):]
    if p.startswith("${KISYS3DMOD}/") or p.startswith("${KICAD"):
        return ROOT / p  # not a project path; caller only checks exit conditions
    return ROOT / p


def check_naming(stem: str, policy: Policy, out: list[Finding], target: str) -> None:
    prefix = stem.split("_", 1)[0]
    if "_" not in stem or prefix not in PRODUCT_TYPES:
        out.append(Finding("NAME_PREFIX", target,
                           f"'{stem}' does not follow <ProductType>_<FullProductNumber> "
                           f"(known types: {', '.join(sorted(PRODUCT_TYPES))})",
                           policy.level("NAME_PREFIX")))


def check_manifest(mpn: str, stem: str, sym: SymbolInfo, policy: Policy,
                   out: list[Finding], required: bool = True) -> None:
    if not MANIFEST.exists():
        out.append(Finding("MANIFEST_ENTRY", "manifest.json", "manifest.json does not exist",
                           policy.level("MANIFEST_ENTRY")))
        return
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    key = None
    for k, entry in data.items():
        if k == mpn or entry.get("lib_id", "").split(":", 1)[-1] == stem:
            key = k
            break
    if key is None:
        if required:
            out.append(Finding("MANIFEST_ENTRY", "manifest.json",
                               f"no entry for '{mpn}' / '{stem}'",
                               policy.level("MANIFEST_ENTRY")))
        return
    entry = data[key]
    want_lib = f"Symbol:{stem}"
    if entry.get("lib_id") != want_lib:
        out.append(Finding("MANIFEST_LIB_ID", "manifest.json",
                           f"lib_id '{entry.get('lib_id')}' != '{want_lib}'",
                           policy.level("MANIFEST_LIB_ID")))
    if entry.get("footprint") != f"Footprint:{stem}":
        out.append(Finding("MANIFEST_LIB_ID", "manifest.json",
                           f"footprint '{entry.get('footprint')}' != 'Footprint:{stem}'",
                           policy.level("MANIFEST_LIB_ID")))
    pins = {str(p.get("number")): (str(p.get("name", "")), str(p.get("type", "")))
            for p in entry.get("pins", [])}
    if pins != sym.pins:
        diff = []
        for num in sorted(set(pins) | set(sym.pins), key=lambda x: (len(x), x)):
            a = pins.get(num)
            b = sym.pins.get(num)
            if a != b:
                diff.append(f"{num}: manifest={a} symbol={b}")
        out.append(Finding("MANIFEST_PINS", "manifest.json",
                           "manifest pins != symbol pins — " + "; ".join(diff[:6]),
                           policy.level("MANIFEST_PINS")))


def check_db(mpn: str, policy: Policy, out: list[Finding], target: str) -> None:
    if not DB.exists():
        return
    try:
        import sqlite3
        con = sqlite3.connect(str(DB))
        row = con.execute(
            "select KicadSymbolLibrary, KicadFootprintLibrary from components "
            "where ManufacturerProductNumber=?", (mpn,)).fetchone()
        con.close()
    except Exception as exc:  # noqa: BLE001 - a broken DB is a finding, not a crash
        out.append(Finding("DB_ROW", target, f"database unreadable: {exc}",
                           policy.level("DB_ROW")))
        return
    if row is None:
        out.append(Finding("DB_ROW", target, f"no components.db row for MPN '{mpn}'",
                           policy.level("DB_ROW")))


# --------------------------------------------------------------------------
# target resolution


def resolve_stem(target: str) -> str:
    """Accept a file stem, an MPN, or a C-number and return the symbol stem."""
    if (SYMBOLS / f"{target}.kicad_sym").exists():
        return target
    if MANIFEST.exists():
        data = json.loads(MANIFEST.read_text(encoding="utf-8"))
        for key, entry in data.items():
            if target in (key, entry.get("lcsc"), entry.get("lib_id", "").split(":", 1)[-1]):
                return entry.get("lib_id", "").split(":", 1)[-1] or target
    for f in SYMBOLS.glob("*.kicad_sym"):
        try:
            info = read_symbol(f)
        except (OSError, ValueError):
            continue
        if info.props.get("Value", "") == target:
            return f.stem
    return target


def check_part(target: str, policy: Policy, require_db: bool,
               tree_mode: bool = False, strip: bool = False,
               notes: list[str] | None = None) -> list[Finding]:
    out: list[Finding] = []
    stem = resolve_stem(target)
    sym_path = SYMBOLS / f"{stem}.kicad_sym"
    fp_path = FOOTPRINTS / f"{stem}.kicad_mod"
    # The user-drawings layer is never allowed to carry a graphic: remove it
    # before judging the part, so what the gate reports is what the file is.
    # This runs before the orphan guard below, because a footprint-only stem is
    # still a footprint that must not ship vendor drawings.
    if strip and fp_path.exists():
        try:
            removed, heads = strip_footprint_file(fp_path)
        except OSError as exc:
            out.append(Finding("PARSE_ERROR", fp_path.name, f"unreadable: {exc}",
                               policy.level("PARSE_ERROR")))
            removed, heads = 0, []
        if removed and notes is not None:
            kinds = ", ".join(f"{heads.count(h)} {h}" for h in sorted(set(heads)))
            notes.append(
                f"{fp_path.relative_to(ROOT)}: removed {removed} graphic(s) on the "
                f"user-drawings layer ({kinds})")

    if tree_mode and (not sym_path.exists() or not fp_path.exists()):
        # a footprint-only or symbol-only stem is a legacy orphan, not a gate
        # target (its footprint was already cleaned above)
        return out

    check_naming(stem, policy, out, stem)

    sym = None
    if not sym_path.exists():
        out.append(Finding("PARSE_ERROR", stem, f"missing symbol {sym_path.name}",
                           policy.level("PARSE_ERROR")))
    else:
        try:
            sym = read_symbol(sym_path)
            check_symbol(sym, stem, policy, out)
        except (OSError, ValueError) as exc:
            out.append(Finding("PARSE_ERROR", sym_path.name, f"unparseable: {exc}",
                               policy.level("PARSE_ERROR")))

    fp = None
    if not fp_path.exists():
        out.append(Finding("PARSE_ERROR", stem, f"missing footprint {fp_path.name}",
                           policy.level("PARSE_ERROR")))
    else:
        try:
            fp = read_footprint(fp_path)
        except (OSError, ValueError) as exc:
            out.append(Finding("PARSE_ERROR", fp_path.name, f"unparseable: {exc}",
                               policy.level("PARSE_ERROR")))

    mpn = (sym.props.get("Value") if sym else None) or target
    if fp is not None:
        check_footprint(fp, stem, mpn, policy, out)
    if sym is not None and fp is not None:
        check_pads_vs_pins(sym, fp, policy, out)
    if sym is not None:
        check_manifest(mpn, stem, sym, policy, out, required=not tree_mode)
    if require_db:
        check_db(mpn, policy, out, stem)
    return out


def check_tree(policy: Policy, baseline: set[str] | None,
               strip: bool = False, notes: list[str] | None = None) -> list[Finding]:
    out: list[Finding] = []
    stems = {f.stem for f in SYMBOLS.glob("*.kicad_sym")}
    stems |= {f.stem for f in FOOTPRINTS.glob("*.kicad_mod")}
    for stem in sorted(stems):
        found = check_part(stem, policy, require_db=False, tree_mode=True,
                          strip=strip, notes=notes)
        if baseline:
            found = [f for f in found if f"{f.rule}|{f.target}" not in baseline]
        out.extend(found)
    return out


# --------------------------------------------------------------------------
# reporting


SELF_SYMBOL = """(kicad_symbol_lib
\t(version 20241209)
\t(generator "kicad_symbol_editor")
\t(symbol "IC_TESTPART"
\t\t(pin_names (offset 1.016))
\t\t(property "Reference" "U")
\t\t(property "Value" "TEST-MPN")
\t\t(property "Footprint" "")
\t\t(property "Datasheet" "")
\t\t(property "Description" "")
\t\t(symbol "IC_TESTPART_0_1"
\t\t\t(pin passive line (at -2.54 0 0) (length 2.54) (name "1") (number "1"))
\t\t\t(pin passive line (at 2.54 0 180) (length 2.54) (name "2") (number "2"))
\t\t)
\t\t(embedded_fonts no)
\t)
)
"""

SELF_FOOTPRINT = """(footprint "IC_TESTPART"
\t(version 20260206)
\t(generator "pcbnew")
\t(layer "F.Cu")
\t(property "Reference" "REF**" (at 0 -1.5 0) (layer "F.SilkS") (uuid "11111111-1111-1111-1111-111111111111") (effects (font (size 1.27 1.27) (thickness 0.254))))
\t(property "Value" "TEST-MPN" (at 0 1.5 0) (layer "F.SilkS") (hide yes) (uuid "22222222-2222-2222-2222-222222222222") (effects (font (size 1.27 1.27) (thickness 0.254))))
\t(fp_line (start -1 1) (end 1 1) (layer "F.CrtYd") (stroke (width 0.05)) (uuid "33333333-3333-3333-3333-333333333333"))
\t(fp_line (start -1 -1) (end 1 -1) (layer "F.Fab") (stroke (width 0.1)) (uuid "44444444-4444-4444-4444-444444444444"))
\t(fp_text user "${REFERENCE}" (at 0 0 0) (layer "F.Fab") (uuid "55555555-5555-5555-5555-555555555555") (effects (font (size 1.27 1.27) (thickness 0.254))))
\t(pad "1" smd rect (at -1 0) (size 0.6 0.6) (layers "F.Cu" "F.Paste" "F.Mask") (uuid "66666666-6666-6666-6666-666666666666"))
\t(pad "2" smd rect (at 1 0) (size 0.6 0.6) (layers "F.Cu" "F.Paste" "F.Mask") (uuid "77777777-7777-7777-7777-777777777777"))
\t(model "${KIPRJMOD}/../kicad_lib/Step/IC_TESTPART.step")
\t(embedded_fonts no)
)
"""

SELF_MANIFEST = {
    "TEST-MPN": {
        "lcsc": "C99999",
        "lib_id": "Symbol:IC_TESTPART",
        "symbol_file": "kicad_lib/Symbol/Symbol/IC_TESTPART.kicad_sym",
        "footprint": "Footprint:IC_TESTPART",
        "pins": [{"number": "1", "name": "1", "type": "passive"},
                 {"number": "2", "name": "2", "type": "passive"}],
    }
}


def selftest() -> int:
    """Build a scratch library, prove the good fixture passes and each mould fails."""
    global ROOT, LIB, SYMBOLS, FOOTPRINTS, STEP, MANIFEST, DB

    saved = (ROOT, LIB, SYMBOLS, FOOTPRINTS, STEP, MANIFEST, DB)
    import shutil
    base = Path.cwd() / ".wip"
    base.mkdir(exist_ok=True)
    scratch = base / "gate-selftest"
    shutil.rmtree(scratch, ignore_errors=True)
    (scratch / "kicad_lib" / "Symbol" / "Symbol").mkdir(parents=True)
    (scratch / "kicad_lib" / "Footprint" / "Footprint.pretty").mkdir(parents=True)
    (scratch / "kicad_lib" / "Step").mkdir(parents=True)
    ROOT = scratch
    LIB = scratch / "kicad_lib"
    SYMBOLS = LIB / "Symbol" / "Symbol"
    FOOTPRINTS = LIB / "Footprint" / "Footprint.pretty"
    STEP = LIB / "Step"
    MANIFEST = LIB / "manifest.json"
    DB = LIB / "components.db"

    sym = SYMBOLS / "IC_TESTPART.kicad_sym"
    fp = FOOTPRINTS / "IC_TESTPART.kicad_mod"

    def clean():
        sym.write_text(SELF_SYMBOL, encoding="utf-8")
        fp.write_text(SELF_FOOTPRINT, encoding="utf-8")
        (STEP / "IC_TESTPART.step").write_text("dummy", encoding="utf-8")
        MANIFEST.write_text(json.dumps(SELF_MANIFEST, indent=2), encoding="utf-8")

    def rules() -> set[str]:
        policy = Policy(dict(DEFAULT_POLICY))
        return {f.rule for f in check_part("IC_TESTPART", policy, require_db=False)}

    checks: list[tuple[str, bool, str]] = []

    clean()
    fired = rules()
    checks.append(("clean fixture passes", not fired, f"unexpected: {sorted(fired)}"))

    clean()
    fp.write_text(SELF_FOOTPRINT.replace("(size 1.27 1.27) (thickness 0.254))))",
                                           "(size 1.0 1.0) (thickness 0.254))))"),
                  encoding="utf-8")
    checks.append(("F.Fab text 1.0 fails", "FP_FAB_REF_TEXT" in rules(), str(rules())))

    clean()
    fp.write_text(SELF_FOOTPRINT.replace(
        "\t(embedded_fonts no)",
        '\t(fp_poly (pts (xy -1 -1) (xy 1 -1) (xy 1 1)) (stroke (width 0)) (fill yes) '
        '(layer "F.Fab") (uuid "88888888-8888-8888-8888-888888888888"))\n\t(embedded_fonts no)'),
        encoding="utf-8")
    checks.append(("F.Fab polygon fails", "FP_FAB_POLY" in rules(), str(rules())))

    # The user-drawings layer: reported when the gate is told not to write,
    # removed (and then absent) when it strips, which is the default of `check`.
    clean()
    fp.write_text(SELF_FOOTPRINT.replace(
        "\t(embedded_fonts no)",
        '\t(fp_poly (pts (xy -1 -1) (xy 1 -1) (xy 1 1)) (stroke (width 0)) (fill no) '
        '(layer "Dwgs.User") (uuid "99999999-9999-9999-9999-999999999999"))\n'
        '\t(fp_text user "note" (at 0 0 0) (layer "Dwgs.User") '
        '(uuid "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa") (effects (font (size 1 1))))\n'
        "\t(embedded_fonts no)"), encoding="utf-8")
    reported = "FP_DWGS_GRAPHICS" in rules()
    still_there = fp.read_text(encoding="utf-8").count('"Dwgs.User"')
    after = check_part("IC_TESTPART", Policy(dict(DEFAULT_POLICY)), require_db=False, strip=True)
    left = fp.read_text(encoding="utf-8").count('"Dwgs.User"')
    checks.append(("Dwgs.User graphics reported, then stripped by check",
                   reported and still_there == 2 and left == 0 and not after,
                   f"reported={reported} before={still_there} after={left} "
                   f"left={[f.rule for f in after]}"))

    clean()
    crlf_text = SELF_FOOTPRINT.replace(
        "\t(embedded_fonts no)",
        '\t(fp_line (start -2 -2) (end 2 2) (layer "Dwgs.User") (stroke (width 0.1)))\n'
        "\t(embedded_fonts no)").replace("\n", "\r\n")
    fp.write_bytes(crlf_text.encode("utf-8"))
    removed, heads = strip_footprint_file(fp)
    raw = fp.read_bytes()
    crlf_kept = b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")
    checks.append(("Dwgs.User graphic removed with CRLF line endings kept",
                   removed == 1 and crlf_kept and b'Dwgs.User' not in raw,
                   f"removed={removed} heads={heads} crlf_kept={crlf_kept}"))

    # A footprint with no symbol is a legacy orphan the tree walk skips, but its
    # user-drawings graphics must still go.
    clean()
    fp.write_text(SELF_FOOTPRINT.replace(
        "\t(embedded_fonts no)",
        '\t(fp_line (start -2 -2) (end 2 2) (layer "Dwgs.User") (stroke (width 0.1)))\n'
        "\t(embedded_fonts no)"), encoding="utf-8")
    sym.unlink()
    orphan = check_part("IC_TESTPART", Policy(dict(DEFAULT_POLICY)), require_db=False,
                        tree_mode=True, strip=True)
    left_orphan = fp.read_text(encoding="utf-8").count('"Dwgs.User"')
    checks.append(("footprint-only orphan is stripped in tree mode",
                   left_orphan == 0 and not orphan,
                   f"left={left_orphan} findings={[f.rule for f in orphan]}"))
    clean()

    clean()
    fp.write_text(SELF_FOOTPRINT.replace(
        '\t(fp_line (start -1 1) (end 1 1) (layer "F.CrtYd") (stroke (width 0.05)) '
        '(uuid "33333333-3333-3333-3333-333333333333"))\n', ""), encoding="utf-8")
    checks.append(("missing courtyard warns", "FP_COURTYARD" in rules(), str(rules())))

    clean()
    fp.write_text(SELF_FOOTPRINT.replace('"F.Cu" "F.Paste" "F.Mask"', '"F.Cu" "F.Mask"'),
                  encoding="utf-8")
    checks.append(("SMD pad without paste fails", "FP_PAD_LAYERS" in rules(), str(rules())))

    clean()
    fp.write_text(SELF_FOOTPRINT.replace(
        '\t(pad "2" smd rect (at 1 0) (size 0.6 0.6) (layers "F.Cu" "F.Paste" "F.Mask") '
        '(uuid "77777777-7777-7777-7777-777777777777"))\n', ""), encoding="utf-8")
    checks.append(("pad/pin mismatch fails", "FP_PADS_VS_PINS" in rules(), str(rules())))

    clean()
    sym.write_text(SELF_SYMBOL.replace('(symbol "IC_TESTPART"', '(symbol "IC_OTHER"'),
                   encoding="utf-8")
    checks.append(("symbol name mismatch fails", "SYM_NAME_MISMATCH" in rules(), str(rules())))

    clean()
    sym.write_text(SELF_SYMBOL.replace('\t\t(property "Datasheet" "")',
                                       '\t\t(property "Datasheet" "")\n\t\t(property "Supplier" "acme")'),
                   encoding="utf-8")
    checks.append(("extra symbol field warns", "SYM_EXTRA_FIELD" in rules(), str(rules())))

    clean()
    bad = json.loads(json.dumps(SELF_MANIFEST))
    bad["TEST-MPN"]["pins"][0]["type"] = "power_in"
    MANIFEST.write_text(json.dumps(bad, indent=2), encoding="utf-8")
    checks.append(("manifest pin drift fails", "MANIFEST_PINS" in rules(), str(rules())))

    failures = 0
    for name, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"   [{detail}]"))
        failures += 0 if ok else 1

    import shutil
    shutil.rmtree(scratch, ignore_errors=True)
    ROOT, LIB, SYMBOLS, FOOTPRINTS, STEP, MANIFEST, DB = saved
    print(f"\n{len(checks) - failures}/{len(checks)} checks passed")
    return 0 if failures == 0 else 1


def emit_notes(notes: list[str], stream) -> None:
    for line in notes:
        print(f"[INFO ] {line}", file=stream)


def emit(findings: list[Finding], stream, summary: bool) -> None:
    order = {"error": 0, "warn": 1, "off": 2}
    findings = sorted(findings, key=lambda f: (order.get(f.severity, 9), f.rule, f.target))
    if not summary:
        for f in findings:
            print(f"[{f.severity.upper():5s}] {f.rule:22s} {f.target:44s} {f.message}", file=stream)
    errors = sum(1 for f in findings if f.severity == "error")
    warns = sum(1 for f in findings if f.severity == "warn")
    if summary:
        from collections import Counter
        by_rule = Counter(f.rule for f in findings)
        for rule, n in sorted(by_rule.items(), key=lambda kv: -kv[1]):
            print(f"  {rule:22s} {n:4d}", file=stream)
    print(f"\n{errors} error(s), {warns} warning(s)", file=stream)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    pc = sub.add_parser("check", help="gate one or more parts")
    pc.add_argument("targets", nargs="+", help="file stem, MPN or C-number")
    pc.add_argument("--mpn", action="store_true", help="targets are MPNs")
    pc.add_argument("--require-db", action="store_true", help="a components.db row must exist")
    pc.add_argument("--strict", action="store_true", help="warnings also fail the gate")
    pc.add_argument("--no-strip", action="store_true",
                    help="report graphics on the user-drawings layer instead of removing them")
    pc.add_argument("--json", action="store_true")
    pc.add_argument("--summary", action="store_true")

    pt = sub.add_parser("tree", help="gate the whole library")
    pt.add_argument("--baseline", type=Path, help="json file of findings to ignore")
    pt.add_argument("--strict", action="store_true")
    pt.add_argument("--strip", action="store_true",
                    help="remove graphics on the user-drawings layer from every footprint")
    pt.add_argument("--json", action="store_true")
    pt.add_argument("--summary", action="store_true")

    pb = sub.add_parser("baseline", help="record current findings as a baseline")
    pb.add_argument("out", type=Path)
    pb.add_argument("--errors-only", action="store_true")

    sub.add_parser("selftest", help="prove the gate fires on a scratch library")

    args = p.parse_args(argv)
    if args.cmd == "selftest":
        return selftest()
    policy = load_policy()
    if args.cmd in ("check", "tree") and args.strict:
        policy = Policy({**policy.severity, **{k: "error" for k, v in policy.severity.items() if v == "warn"}})

    if not LIB.exists():
        print(f"error: no kicad_lib under {ROOT}", file=sys.stderr)
        return 2

    if args.cmd == "check":
        findings = []
        notes: list[str] = []
        for target in args.targets:
            findings.extend(check_part(target, policy, args.require_db,
                                       strip=not args.no_strip, notes=notes))
        emit_notes(notes, sys.stderr if args.json else sys.stdout)
    elif args.cmd == "tree":
        baseline = None
        if args.baseline:
            raw = json.loads(args.baseline.read_text(encoding="utf-8"))
            baseline = {f"{f['rule']}|{f['target']}" for f in raw}
        notes = []
        findings = check_tree(policy, baseline, strip=args.strip, notes=notes)
        emit_notes(notes, sys.stderr if args.json else sys.stdout)
    else:  # baseline
        findings = check_tree(policy, None)
        if args.errors_only:
            findings = [f for f in findings if f.severity == "error"]
        args.out.write_text(json.dumps([f.as_dict() for f in findings], indent=2), encoding="utf-8")
        print(f"wrote {args.out} ({len(findings)} finding(s))")
        return 0

    if args.json:
        json.dump([f.as_dict() for f in findings], sys.stdout, indent=2)
        print()
    else:
        emit(findings, sys.stdout, args.summary)
    errors = sum(1 for f in findings if f.severity == "error")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
