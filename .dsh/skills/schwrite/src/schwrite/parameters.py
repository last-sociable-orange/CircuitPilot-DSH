"""Default visibility of database parameter values on a placed symbol.

The component database carries parameter/value pairs as ``ParamNN`` / ``ValueNN``
columns.  Every pair stays on the page as a hidden property; this module decides
which ``ValueNN`` properties are shown by default:

* resistor: tolerance, except 5%;
* capacitor: voltage rating;
* inductor or ferrite bead: current rating;
* TVS diode: stand-off voltage.

Nothing else becomes visible.  The decision uses the parameter name and the
component prefix/symbol, never the component's electrical value.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .model import Part

#: A database parameter column: Param01 ... Param32.
_PARAMETER_FIELD = re.compile(r"^Param(\d+)$")

#: Parameter names used by the LCSC-backed database (English and Chinese).
_TOLERANCE = frozenset({"tolerance", "精度", "电阻精度", "阻值精度", "公差", "容差"})
_CAPACITOR_VOLTAGE = frozenset({
    "voltage rating", "voltage", "rated voltage", "voltage rated", "voltage - rated",
    "额定电压", "耐压", "耐压值", "工作电压",
})
_CURRENT_RATING = frozenset({
    "current rating", "rated current", "current rated", "current - rated",
    "额定电流", "额定电流值", "电流",
})
_STANDOFF_VOLTAGE = re.compile(r"stand[\s-]*off\s+voltage|截止电压|vrwm", re.IGNORECASE)

#: Values LCSC uses to mean "this parameter is not reported".
_EMPTY_VALUES = frozenset({"", "-", "--", "—", "–", "N/A", "n/a", "NA"})


def _normalise(name: str) -> str:
    """Lower-case a parameter name and collapse its whitespace."""
    return re.sub(r"\s+", " ", str(name).strip().lower())


def _component_kind(part: "Part") -> str:
    """Classify by reference prefix, with the symbol library as a fallback."""
    prefix = str(part.ref).strip().upper()
    prefix = "".join(ch for ch in prefix if ch.isalpha())
    symbol = str(getattr(part, "symbol_id", ""))
    if prefix in {"R", "RN", "RA", "RP"} or symbol == "Standard:R":
        return "resistor"
    if prefix in {"C", "CP", "TC"} or symbol == "Standard:C":
        return "capacitor"
    if prefix in {"L", "FB", "BEAD"} or symbol in {"Standard:L", "Standard:FB"}:
        return "inductor"
    return "other"


def _meaningful(value: str) -> bool:
    return str(value).strip() not in _EMPTY_VALUES


def _is_five_percent(value: str) -> bool:
    """True when a tolerance value is exactly 5% (``5%``, ``±5%``, ``5.0%``)."""
    text = str(value).strip().replace(" ", "").replace("±", "").replace("+/-", "")
    text = text.replace("％", "%")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)%?", text)
    return match is not None and float(match.group(1)) == 5.0


def _should_show(part: "Part", parameter: str, value: str) -> bool:
    """Whether this parameter's value is shown for this component."""
    if not _meaningful(value):
        return False
    name = _normalise(parameter)
    kind = _component_kind(part)
    if kind == "resistor" and name in _TOLERANCE:
        return not _is_five_percent(value)
    if kind == "capacitor" and name in _CAPACITOR_VOLTAGE:
        return True
    if kind == "inductor" and name in _CURRENT_RATING:
        return True
    # Only TVS/ESD protection diodes carry a stand-off voltage parameter.
    return _STANDOFF_VOLTAGE.search(name) is not None


def visible_parameter_fields(part: "Part") -> tuple[str, ...]:
    """The ``ValueNN`` property names to show, in database declaration order."""
    fields = getattr(part, "fields", None) or {}
    visible: list[str] = []
    for name, parameter in fields.items():
        match = _PARAMETER_FIELD.match(str(name))
        if match is None:
            continue
        value_name = f"Value{match.group(1)}"
        if value_name not in fields:
            continue
        if _should_show(part, str(parameter), str(fields[value_name])):
            visible.append(value_name)
    return tuple(visible)
