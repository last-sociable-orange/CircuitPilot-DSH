#!/usr/bin/env python3
"""lcsc-libs — datasheet, KiCad symbol, footprint and STEP for an LCSC part.

Standard library only. Fetches the EasyEDA record for an LCSC part number, converts
the symbol and footprint to native KiCad 10 files, downloads the STEP model and the
datasheet, and writes a manifest describing exactly what it produced.

    python lcsc_libs.py fetch C25804 --out <project>/WIP
    python lcsc_libs.py fetch C8734 --parts symbol,footprint --json
    python lcsc_libs.py pins symbols/<bundle>.kicad_sym --apply pin-types.json
    python lcsc_libs.py selftest        # offline, no network
    python lcsc_libs.py check
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from easyeda import client as http  # noqa: E402
from libs.bundle import DEFAULT_MODEL_PREFIX, PARTS, Fetcher  # noqa: E402
from libs.cache import DEFAULT_TTL, ResponseCache, default_cache_dir  # noqa: E402

SKILL = SCRIPTS.parent
FIXTURES = SKILL / "tests" / "fixtures"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lcsc_libs.py",
        description="Download datasheet, KiCad symbol, footprint and STEP for an LCSC part.",
    )
    parser.add_argument("--out", default=".", help="output folder (default: current directory)")
    parser.add_argument("--cache-dir", default=None,
                        help=f"response cache folder (default: {default_cache_dir()})")
    parser.add_argument("--cache-ttl", type=float, default=DEFAULT_TTL,
                        help="seconds a cached response stays valid (0 disables caching)")
    parser.add_argument("--interval", type=float, default=http.DEFAULT_INTERVAL,
                        help="minimum seconds between requests (default: 0.35)")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--model-prefix", default=DEFAULT_MODEL_PREFIX,
                        help="path prefix written into the footprint's (model …) block")
    parser.add_argument("--offline", action="store_true",
                        help="use only cached responses; no network requests")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    sub = parser.add_subparsers(dest="command", required=True)

    fetch = sub.add_parser("fetch", help="fetch artefacts for one or more part numbers")
    fetch.add_argument("parts", nargs="+", help="LCSC part numbers, e.g. C25804 C8734")
    fetch.add_argument("--parts", dest="kinds", default=",".join(PARTS),
                       help=f"comma-separated subset of: {', '.join(PARTS)}")

    sub.add_parser("check", help="report interpreter, cache and output layout")
    sub.add_parser("selftest", help="offline checks against bundled fixtures, no network")

    pins = sub.add_parser(
        "pins",
        help="report or set symbol pin electrical types from the datasheet",
        description="Read the pins of a generated .kicad_sym, or set their electrical "
                    "types (and names) from a JSON map filled in from the part's datasheet.")
    pins.add_argument("symbol", help="path to the .kicad_sym file")
    pins.add_argument("--template", metavar="MAP",
                      help="write a pin map to fill in (one entry per pin, empty type)")
    pins.add_argument("--apply", dest="map_path", metavar="MAP",
                      help='apply a pin map: JSON {pin: type} or {"pins": '
                           '{pin: {"name": …, "type": …}}}')

    clear = sub.add_parser("clear-cache", help="delete cached responses")
    clear.add_argument("--yes", action="store_true", help="actually delete")
    return parser


class OfflineTransport:
    """The only transport ``--offline`` allows: none. The cache is the whole world.

    Without this, a cache miss under ``--offline`` silently went to the network —
    the opposite of the documented behaviour — and surfaced as a confusing
    connection error instead of "fetch it once first".
    """

    def __init__(self) -> None:
        self.calls = 0

    def get(self, url, *, max_bytes=None):
        raise http.NotFoundError(
            "not in the cache; --offline makes no network requests — "
            "fetch the part once without --offline, then retry")


def make_client(args) -> http.HttpClient | OfflineTransport:
    if args.offline:
        return OfflineTransport()
    return http.HttpClient(interval=args.interval, timeout=args.timeout)


def run_pins(args) -> int:
    """Report a symbol's pin types, or set them from a datasheet-derived map.

    Newline-preserving on purpose: the file may have been reformatted by KiCad's own
    editor before it reached the library, and rewriting its line endings would turn a
    one-token change into a whole-file diff.
    """
    from kicad.pinmap import PinError, entries_from_payload, read_pins, set_pins, template_for
    from kicad.sexpr import q

    path = Path(args.symbol).expanduser()
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            text = handle.read()
    except OSError as exc:
        print(f"{path}: {exc}", file=sys.stderr)
        return 1

    try:
        symbol = read_pins(text)
    except PinError as exc:
        print(f"{path}: {exc}", file=sys.stderr)
        return 1
    if not symbol.pins:
        print(f"{path}: no pins found — is this a footprint, or a graphics-only symbol?",
              file=sys.stderr)
        return 1

    changes = []
    if args.template:
        target = Path(args.template).expanduser()
        target.write_text(json.dumps(template_for(symbol), indent=2, ensure_ascii=False) + "\n",
                          encoding="utf-8")
        print(f"template: {target}  ({len(symbol.pins)} pins; fill `type` from the datasheet)")

    if args.map_path:
        try:
            payload = json.loads(Path(args.map_path).expanduser().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"{args.map_path}: {exc}", file=sys.stderr)
            return 1
        try:
            text, changes = set_pins(text, entries_from_payload(payload))
        except PinError as exc:
            print(f"{path}: {exc}", file=sys.stderr)
            print("nothing was written", file=sys.stderr)
            return 2
        if changes:  # an all-blank map must not touch the file's mtime
            with path.open("w", encoding="utf-8", newline="") as handle:
                handle.write(text)
            symbol = read_pins(text)

    undefined = symbol.unspecified
    if args.json:
        print(json.dumps({
            "symbol": symbol.name,
            "pins": [{"number": pin.number, "name": pin.name, "type": pin.etype}
                     for pin in symbol.pins],
            "changes": [vars(change) for change in changes],
        }, indent=2, ensure_ascii=False))
        return 0

    print(f"{symbol.name or path.stem}  —  {len(symbol.pins)} pins, "
          f"{len(symbol.pins) - len(undefined)} defined, {len(undefined)} unspecified")
    width = max(len(pin.number) for pin in symbol.pins)
    changed = {change.number: change for change in changes}
    for pin in symbol.pins:
        change = changed.get(pin.number)
        row = f"  pin {pin.number:<{width}}  {q(change.old_name if change else pin.name)}"
        if change is not None and change.renamed:
            row += f" -> {q(change.new_name)}"
        if change is not None and change.new_type != change.old_type:
            row += f"  {change.old_type} -> {change.new_type}"
        elif change is None:
            row += f"  {pin.etype}"
        print(row)

    if changes:
        renamed = sum(1 for change in changes if change.renamed)
        note = f"applied {len(changes)} pin(s)" + (f", {renamed} renamed" if renamed else "")
        print(f"{note}; wrote {path}")
    if undefined:
        print(f"{len(undefined)} pin(s) left `unspecified` "
              + ("(a blank map entry, or the datasheet does not define them)" if changes else
                 "and no type was set yet: read the datasheet pin table, fill a map "
                 "(`--template` writes one) and apply it"))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "pins":
        return run_pins(args)

    cache = ResponseCache(args.cache_dir, ttl=0.0 if args.offline else args.cache_ttl)
    if args.offline:
        cache.ttl = DEFAULT_TTL  # read through; OfflineTransport makes the fetch impossible

    if args.command == "check":
        print(f"python  : {sys.executable}")
        print(f"script  : {SCRIPTS}")
        print(f"cache   : {cache.directory} (ttl {cache.ttl:.0f}s)")
        print(f"fixtures: {FIXTURES if FIXTURES.exists() else 'MISSING'}")
        print(f"output  : {Path(args.out).resolve()}")
        return 0

    if args.command == "selftest":
        from libs.selftest import run_selftest

        return run_selftest(FIXTURES)

    if args.command == "clear-cache":
        if not args.yes:
            print(f"would delete cache in {cache.directory}; pass --yes to confirm")
            return 0
        print(f"removed {cache.clear()} files from {cache.directory}")
        return 0

    kinds = tuple(kind.strip() for kind in str(args.kinds).split(",") if kind.strip())
    unknown = [kind for kind in kinds if kind not in PARTS]
    if unknown:
        print(f"unknown --parts value(s): {', '.join(unknown)}; choose from {', '.join(PARTS)}",
              file=sys.stderr)
        return 2

    client = make_client(args)
    fetcher = Fetcher(client, cache, model_prefix=args.model_prefix)
    out = Path(args.out).expanduser()
    reports = []
    failures = 0
    for part in args.parts:
        try:
            manifest = fetcher.fetch(part, out, kinds)
            reports.append(manifest.as_dict())
            if not args.json:
                print(f"{manifest.part.part}  {manifest.part.mpn}  ({manifest.part.package})")
                for artefact in manifest.artefacts:
                    print(f"  {artefact.kind:9} {artefact.bytes:>10,} B  {artefact.path}")
                if not manifest.artefacts:
                    print("  (nothing produced)")
                for warning in manifest.warnings:
                    print(f"  ! {warning}")
                if args.offline:
                    print("  (offline: cached responses only)")
        except http.LibsError as exc:
            failures += 1
            reports.append({"part": part, "error": str(exc)})
            print(f"{part}: {exc}", file=sys.stderr)

    if args.json:
        print(json.dumps(reports if len(reports) > 1 else reports[0], indent=2,
                         ensure_ascii=False))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
