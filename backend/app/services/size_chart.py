import re
from typing import Literal, TypedDict

from app.utils.garment_vocabulary import ITEM_ROLE, LEG_LENGTH_TYPES
from app.utils.numbers import is_finite_number
from app.utils.piece_rules import CM_PER_INCH

_FIELDS = {
    "bust": "chest",
    "chest": "chest",
    "waist": "waist",
    "hip": "hips",
    "hips": "hips",
    "inseam": "inseam",
}
_FIELD_PATTERN = r"bust|chest|waist|hips?|inseam"
_NUMBER = r"\d+(?:\.\d+)?"
_RANGE = rf"({_NUMBER})(?:\s*[-–]\s*({_NUMBER}))?"
_UNIT = r"(?:cm|inches|inch|in|\")"
_ROW = re.compile(r"^\s*([\w][\w ./'-]{0,31})\s*:\s*(.+)$")
_VALUE = re.compile(rf"\b({_FIELD_PATTERN})\b\s*:?\s*{_RANGE}\s*({_UNIT})?", re.I)
_CELL = re.compile(rf"^\s*{_RANGE}\s*({_UNIT})?\s*$", re.I)
_UNIT_WORD = re.compile(rf"(?<!\w)({_UNIT})(?!\w)", re.I)
_MAX_NOTES = 10000  # The extension's saved note limit is in confirmation.ts.


class ChartSize(TypedDict):
    status: Literal["unknown", "missing", "known"]
    sizes: list[str]
    measurements: list[str]
    missing: list[str]
    by_measurement: dict[str, list[str]]


def _unit(text: str) -> str | None:
    found = {"cm" if match.lower() == "cm" else "in" for match in _UNIT_WORD.findall(text)}
    return next(iter(found)) if len(found) == 1 else None


def _range(lower: str, upper: str | None, unit: str | None) -> tuple[float, float] | None:
    if unit is None:
        return None
    first, last = float(lower), float(upper or lower)
    if not is_finite_number(first) or not is_finite_number(last) or first <= 0 or last < first:
        return None
    return first, last


def _columns(line: str) -> list[str]:
    if "|" in line:
        return [part.strip() for part in line.strip().strip("|").split("|")]
    if "\t" in line:
        return [part.strip() for part in line.split("\t")]
    parts = re.split(r"\s{2,}", line.strip())
    return parts if len(parts) > 1 else re.split(r"\s+", line.strip())


def _expand_flat_table(line: str) -> list[str]:
    header = re.search(rf"\bsize\s+((?:(?:{_FIELD_PATTERN})\s+)+)", line, re.I)
    if not header:
        return [line]
    fields = header.group(1).split()
    cells = line[header.end() :].split()
    width = len(fields) + 1
    if not cells or len(cells) % width:
        return [line]
    rows = [cells[index : index + width] for index in range(0, len(cells), width)]
    if any(not all(_CELL.fullmatch(cell) for cell in row[1:]) for row in rows):
        return [line]
    return [
        line[: header.start()],
        " | ".join(["Size", *fields]),
        *(" | ".join(row) for row in rows),
    ]


def chart_size(notes: str | None, item_type: str, measurements: dict | None) -> ChartSize:
    empty: ChartSize = {
        "status": "unknown",
        "sizes": [],
        "measurements": [],
        "missing": [],
        "by_measurement": {},
    }
    role = ITEM_ROLE.get(item_type)
    relevant = {
        "base_top": ("chest", "waist"),
        "mid_layer": ("chest", "waist"),
        "outer_layer": ("chest", "waist"),
        "full_body": ("chest", "waist", "hips"),
        "suit": ("chest", "waist", "hips"),
        "bottom": ("waist", "hips", *(("inseam",) if item_type in LEG_LENGTH_TYPES else ())),
    }.get(role, ())
    if not notes or len(notes) > _MAX_NOTES or not relevant:
        return empty
    if re.search(
        r"\b(?:garment|product|finished|flat)\s+(?:measurements?|sizes?|chart)\b"
        r"|\b(?:measured|laid)\s+flat\b",
        notes,
        re.I,
    ):
        return empty
    regions = {region.lower() for region in re.findall(r"\b(?:us|uk|eu)\b", notes, re.I)}
    if len(regions) > 1 or re.search(r"\b(?:us|uk|eu)\s+size\b", notes, re.I):
        return empty
    lines = [
        expanded
        for line in notes[:_MAX_NOTES].splitlines()
        for expanded in _expand_flat_table(line)
    ]
    rows: list[tuple[str, dict[str, tuple[float, float, str]]]] = []
    general_unit = None
    headers: list[tuple[str | None, str | None]] | None = None
    for line in lines:
        if re.search(r"\b(?:size chart|measurements)\b", line, re.I):
            general_unit = _unit(line)
        columns = _columns(line)
        if len(columns) > 1 and re.search(r"\bsize\b", columns[0], re.I):
            if any(re.search(r"\bsize\b", column, re.I) for column in columns[1:]):
                return empty
            headers = []
            for column in columns[1:]:
                match = re.search(rf"\b({_FIELD_PATTERN})\b", column, re.I)
                if match and _FIELDS[match.group(1).lower()] in relevant:
                    units = {
                        "cm" if unit.lower() == "cm" else "in"
                        for unit in _UNIT_WORD.findall(column)
                    }
                    if len(units) > 1:
                        return empty
                headers.append((_FIELDS[match.group(1).lower()] if match else None, _unit(column)))
            continue
        row = _ROW.fullmatch(line)
        values: dict[str, tuple[float, float, str]] = {}
        if row:
            label = row.group(1).strip()
            if re.search(r"\b(?:size|chart|fit)\b", label, re.I):
                continue
            for match in _VALUE.finditer(row.group(2)):
                field = _FIELDS[match.group(1).lower()]
                unit = _unit(match.group(4) or "") or general_unit
                bounds = _range(match.group(2), match.group(3), unit)
                if field in relevant:
                    if not bounds or not unit or field in values:
                        return empty
                    values[field] = (*bounds, unit)
            mentioned = {
                _FIELDS[match.lower()]
                for match in re.findall(rf"\b({_FIELD_PATTERN})\b", row.group(2), re.I)
            } & set(relevant)
            if mentioned != set(values):
                return empty
            if values and re.search(r"\d", _VALUE.sub("", row.group(2))):
                return empty
        elif headers and len(columns) == len(headers) + 1:
            label = columns[0]
            for column, (field, header_unit) in zip(columns[1:], headers, strict=True):
                match = _CELL.fullmatch(column)
                if field not in relevant:
                    continue
                if not match or field in values:
                    return empty
                unit = _unit(match.group(3) or "") or header_unit or general_unit
                bounds = _range(match.group(1), match.group(2), unit)
                if not bounds or not unit:
                    return empty
                values[field] = (*bounds, unit)
        else:
            continue
        if (
            values
            and label
            and len(label) <= 32
            and not re.search(r"\b(?:size|chart|fit)\b", label, re.I)
        ):
            rows.append((label, values))
    if not rows or len({label.casefold() for label, _ in rows}) != len(rows):
        return empty
    fields = tuple(field for field in relevant if field in rows[0][1])
    if not fields or any(set(values) != set(fields) for _, values in rows):
        return empty
    saved = measurements if isinstance(measurements, dict) else {}
    missing = [
        field for field in fields if not is_finite_number(saved.get(field)) or saved[field] <= 0
    ]
    if missing:
        return {**empty, "status": "missing", "missing": missing}
    choices = []
    for field in fields:
        matches = []
        for index, (_, values) in enumerate(rows):
            lower, upper, unit = values[field]
            value = round(saved[field] / CM_PER_INCH, 1) if unit == "in" else saved[field]
            if lower - 1e-9 <= value <= upper + 1e-9:
                matches.append(index)
        if not matches:
            return empty
        choices.append(set(matches))
    common = set.intersection(*choices)
    if len(common) == 1:
        selected = sorted(common)
    elif len(common) == 2:
        selected = sorted(common)
    elif not common and all(len(choice) == 1 for choice in choices):
        selected = sorted({next(iter(choice)) for choice in choices})
        selected = [selected[0], selected[-1]]
    else:
        return empty
    if len(selected) == 2 and selected[1] - selected[0] != 1:
        return empty
    return {
        "status": "known",
        "sizes": [rows[index][0] for index in selected],
        "measurements": list(fields),
        "missing": [],
        "by_measurement": {
            field: [rows[index][0] for index in sorted(matches)]
            for field, matches in zip(fields, choices, strict=True)
        },
    }
