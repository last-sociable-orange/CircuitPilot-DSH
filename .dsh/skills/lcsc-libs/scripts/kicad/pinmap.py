"""Pin electrical types in a ``.kicad_sym``: read them, then set them from a datasheet.

EasyEDA publishes an electrical code per pin and it is frequently ``0`` — KiCad's
``unspecified`` — so a converted symbol can arrive with every pin undefined. That is not
cosmetic: ERC reports "Pins of type Unspecified and Unspecified are connected" on every
net, and nothing downstream can tell a supply pin from an NC.

The type is a datasheet fact, not a conversion detail, so it is applied from a map
``{pin number: type}`` built by reading the part's pin table. This module is
token-precise: it rewrites only the electrical-type atom (and the name string, when a
rename is asked for) inside each ``(pin …)`` node and leaves every other byte alone, so
a file that KiCad's own editor reformatted survives exactly like one this skill wrote.

A pin whose role the datasheet does not state ends up ``unspecified``: the map says
``""``/``null`` to leave the published type alone, or ``"unspecified"`` to clear a
vendor type the datasheet does not support. An empty field is visible and reviewable; a
guessed type is neither, and it is the guess that ERC then trusts.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass

from kicad.sexpr import q
from kicad.validate import ValidationError, check_balanced

#: Every electrical type KiCad 10 accepts on a symbol pin, in KiCad's own order.
PIN_TYPES = (
    "input",
    "output",
    "bidirectional",
    "tri_state",
    "passive",
    "free",
    "unspecified",
    "power_in",
    "power_out",
    "open_collector",
    "open_emitter",
    "no_connect",
)


class PinError(Exception):
    """A pin map or a symbol file could not be used as given."""


# -- reading ---------------------------------------------------------------


@dataclass(frozen=True)
class Token:
    kind: str  # "open" | "close" | "atom" | "string"
    text: str  # decoded text; a string's text excludes its quotes
    start: int
    end: int


@dataclass
class Node:
    token: Token  # the opening "(" of this list
    children: list[Node | Token]

    @property
    def head(self) -> str:
        """The node's leading atom, or ``""`` when it starts with a nested list."""
        first = self.children[0] if self.children else None
        return first.text if isinstance(first, Token) else ""


@dataclass(frozen=True)
class Pin:
    number: str
    name: str
    etype: str
    type_span: tuple[int, int]
    name_span: tuple[int, int] | None


@dataclass(frozen=True)
class SymbolPins:
    name: str
    pins: list[Pin]

    @property
    def unspecified(self) -> list[Pin]:
        return [pin for pin in self.pins if pin.etype == "unspecified"]


def _tokenize(text: str) -> Iterator[Token]:
    index, length = 0, len(text)
    while index < length:
        char = text[index]
        if char in "()":
            yield Token("open" if char == "(" else "close", char, index, index + 1)
            index += 1
        elif char == '"':
            cursor, escaped = index + 1, False
            while cursor < length:
                current = text[cursor]
                if escaped:
                    escaped = False
                elif current == "\\":
                    escaped = True
                elif current == '"':
                    break
                cursor += 1
            if cursor >= length:
                raise PinError(f"unterminated string starting at offset {index}")
            decoded = text[index + 1:cursor].replace('\\"', '"').replace("\\\\", "\\")
            yield Token("string", decoded, index, cursor + 1)
            index = cursor + 1
        elif char.isspace():
            index += 1
        else:
            cursor = index
            while cursor < length and not text[cursor].isspace() and text[cursor] not in '()"':
                cursor += 1
            yield Token("atom", text[index:cursor], index, cursor)
            index = cursor


def _parse(text: str) -> list[Node | Token]:
    stack: list[list[Node | Token]] = [[]]
    for token in _tokenize(text):
        if token.kind == "open":
            node = Node(token, [])
            stack[-1].append(node)
            stack.append(node.children)
        elif token.kind == "close":
            if len(stack) == 1:
                raise PinError(f"unbalanced ')' at offset {token.start}")
            stack.pop()
        else:
            stack[-1].append(token)
    if len(stack) != 1:
        raise PinError(f"{len(stack) - 1} unclosed '(' in the symbol library")
    return stack[0]


def _walk(items: list[Node | Token]) -> Iterator[Node]:
    for item in items:
        if isinstance(item, Node):
            yield item
            yield from _walk(item.children)


def _child(children: list[Node | Token], name: str) -> Token | None:
    """The first token inside a direct child list called *name* (e.g. ``number``)."""
    for child in children:
        if isinstance(child, Node) and child.head == name and len(child.children) > 1:
            value = child.children[1]
            if isinstance(value, Token):
                return value
    return None


def _pin_of(node: Node) -> Pin | None:
    children = node.children
    if len(children) < 3:
        return None
    # A pin is `(pin <type> <shape> …)`; `head` is children[0], the "pin" atom, and
    # anything else that starts with "pin" is a different node (KiCad's own
    # `pin_numbers` / `pin_names` are single atoms, so they never reach here).
    etype, graphic = children[1], children[2]
    if not isinstance(etype, Token) or not isinstance(graphic, Token):
        return None
    number = _child(children, "number")
    name = _child(children, "name")
    return Pin(
        number=number.text if number else "",
        name=name.text if name else "",
        etype=etype.text,
        type_span=(etype.start, etype.end),
        name_span=(name.start, name.end) if name else None,
    )


def read_pins(text: str) -> SymbolPins:
    """Every pin in the library, in file order, with the offsets of its type atom."""
    root = _parse(text)
    name = ""
    pins: list[Pin] = []
    for node in _walk(root):
        if node.head == "symbol" and not name and len(node.children) > 1:
            first = node.children[1]
            if isinstance(first, Token):
                name = first.text
        elif node.head == "pin":
            pin = _pin_of(node)
            if pin is not None:
                pins.append(pin)
    return SymbolPins(name=name, pins=pins)


# -- writing ---------------------------------------------------------------


@dataclass(frozen=True)
class PinSpec:
    """What the datasheet says about one pin; ``None`` means "leave as published"."""

    etype: str | None = None
    name: str | None = None


@dataclass(frozen=True)
class Change:
    number: str
    old_name: str
    new_name: str
    old_type: str
    new_type: str

    @property
    def renamed(self) -> bool:
        return self.new_name != self.old_name


def _wanted_type(value: str | None, number: str) -> str | None:
    """``None``/``""`` means "leave it"; anything else must be a KiCad token.

    ``"unspecified"`` is a real answer, not a blank: it is how a vendor type the
    datasheet does not support is cleared back to undefined.
    """
    if value is None:
        return None
    token = value.strip().lower()
    if not token:
        return None
    if token not in PIN_TYPES:
        raise PinError(f'"{value}" is not a KiCad pin type for pin {number}; '
                       f"use one of: {', '.join(PIN_TYPES)}")
    return token


def _sort_key(number: str) -> tuple[int, int, str]:
    return (0, int(number), "") if number.isdigit() else (1, 0, number)


def _number_summary(numbers: Mapping[str, Pin]) -> str:
    ordered = sorted(numbers, key=_sort_key)
    if not ordered:
        return "no pins at all"
    if len(ordered) > 24:
        return f"{len(ordered)} pins ({ordered[0]}…{ordered[-1]})"
    return f"pins {', '.join(ordered)}"


def set_pins(text: str, entries: Mapping[str, PinSpec]) -> tuple[str, list[Change]]:
    """Apply *entries* to *text*; refuse the whole map if any entry cannot be used.

    All-or-nothing on purpose: a map that names a pin the symbol does not have is a
    misread datasheet (or the wrong variant), and half-applying it would hide that.
    """
    symbol = read_pins(text)
    by_number: dict[str, Pin] = {}
    for pin in symbol.pins:
        by_number.setdefault(pin.number, pin)

    unknown = sorted((number for number in entries if number not in by_number), key=_sort_key)
    if unknown:
        raise PinError(f"pin {', '.join(unknown)} is not in the symbol "
                       f"(it has {_number_summary(by_number)})")

    replacements: list[tuple[int, int, str]] = []
    changes: list[Change] = []
    for number, spec in entries.items():
        pin = by_number[number]
        new_type = _wanted_type(spec.etype, number)
        new_name = (spec.name or "").strip() or None
        type_changed = new_type is not None and new_type != pin.etype
        name_changed = new_name is not None and new_name != pin.name
        if type_changed:
            replacements.append((*pin.type_span, new_type))
        if name_changed:
            if pin.name_span is None:
                raise PinError(f"pin {number} has no name field to set")
            replacements.append((*pin.name_span, q(new_name)))
        if type_changed or name_changed:
            changes.append(Change(
                number=number,
                old_name=pin.name,
                new_name=new_name or pin.name,
                old_type=pin.etype,
                new_type=new_type or pin.etype,
            ))

    if not replacements:
        return text, []

    updated = text
    for start, end, replacement in sorted(replacements, reverse=True):
        updated = updated[:start] + replacement + updated[end:]
    try:
        check_balanced(updated, label="symbol library")
    except ValidationError as exc:  # pragma: no cover - a span bug would be the cause
        raise PinError(str(exc)) from exc
    return updated, changes


# -- the map file ----------------------------------------------------------


TEMPLATE_NOTE = (
    'Fill "type" from the datasheet pin table. "" leaves the pin as published; '
    '"unspecified" clears a type the datasheet does not state. Valid types: '
    + ", ".join(PIN_TYPES)
)


def template_for(symbol: SymbolPins) -> dict:
    """A map pre-filled with the symbol's own pins, one empty type each."""
    ordered = sorted(symbol.pins, key=lambda pin: _sort_key(pin.number))
    return {
        "_note": TEMPLATE_NOTE,
        "symbol": symbol.name,
        "pins": {pin.number: {"name": pin.name, "type": ""} for pin in ordered},
    }


def entries_from_payload(payload: object) -> dict[str, PinSpec]:
    """Accept ``{"pins": {n: {"type": …}}}`` and the terse ``{n: "type"}`` form."""
    if not isinstance(payload, dict):
        raise PinError("the pin map must be a JSON object")
    table = payload.get("pins", payload)
    if not isinstance(table, dict):
        raise PinError('the pin map\'s "pins" entry must be an object')
    entries: dict[str, PinSpec] = {}
    for key, value in table.items():
        number = str(key).strip()
        if not number or number == "symbol" or number.startswith("_"):
            continue
        if isinstance(value, str):
            entries[number] = PinSpec(etype=value)
        elif isinstance(value, Mapping):
            etype = value.get("type")
            name = value.get("name")
            entries[number] = PinSpec(
                etype=None if etype is None else str(etype),
                name=None if name is None else str(name),
            )
        else:
            raise PinError(f"pin {number}: expected a type string or an object "
                           '{"name": …, "type": …}')
    return entries
