"""The cuprum command line.

Each command attaches to the project's background KiCad server (starting one if needed), does one
thing and prints the result. Commands that change the design save it right away, so the files on
disk are always current. Schematic coordinates are in mils; the schematic grid is 50 mil.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from contextlib import contextmanager
from functools import cache
from itertools import pairwise
from pathlib import Path

from kipy.common_types import Text
from kipy.errors import ApiError
from kipy.errors import ConnectionError as KiCadConnectionError
from kipy.geometry import Vector2
from kipy.proto.common.commands import editor_commands_pb2, library_commands_pb2
from kipy.proto.common.types import (
    HorizontalAlignment,
    LibraryType,
    PageOrientation,
    PageSize,
    VerticalAlignment,
)
from kipy.proto.schematic import schematic_types_pb2 as pb
from kipy.schematic_types import (
    GlobalLabel,
    HierarchicalLabel,
    Junction,
    LocalLabel,
    NoConnectMarker,
    SchematicField,
    SchematicLine,
    SchematicSymbol,
    SchematicText,
    SchematicTextBox,
    SheetPin,
    SheetSymbol,
)
from kipy.util import unpack_any

from cuprum import cli_lib, cli_pcb, session
from cuprum.cli_common import (
    JSON_HELP,
    CliError,
    area_data,
    area_row,
    dpi,
    emit,
    mil,
    natural,
    note,
    num,
    number,
    render_directory,
    resolve_schematic,
    section_lines,
    symbol_definition_data,
    symbol_definition_lines,
    violation_data,
    violation_lines,
    xy,
)
from cuprum.export import kicad_cli, render_schematic, render_schematic_area
from cuprum.schematic import erc_severity_key, netlist, run_erc, symbol_pins, update_symbol
from cuprum.session import ProjectInGui, connect, edit_project, stop

MIL = 25_400  # nm
GRID = 50 * MIL

_ORIENTATIONS = {0: pb.SSO_0, 90: pb.SSO_90, 180: pb.SSO_180, 270: pb.SSO_270}
_DEGREES = {value: degrees for degrees, value in _ORIENTATIONS.items()}
_SPINS = {"left": pb.SLSS_LEFT, "right": pb.SLSS_RIGHT, "up": pb.SLSS_UP, "down": pb.SLSS_BOTTOM}
_SPIN_NAMES = {value: name for name, value in _SPINS.items()}
_SHAPES = {
    "input": pb.SLSH_INPUT,
    "output": pb.SLSH_OUTPUT,
    "bidi": pb.SLSH_BIDI,
    "tristate": pb.SLSH_TRISTATE,
    "passive": pb.SLSH_PASSIVE,
}
_SHAPE_NAMES = {value: name for name, value in _SHAPES.items()}
_LABEL_KINDS = {LocalLabel: "local", GlobalLabel: "global", HierarchicalLabel: "hier"}
# The name of a sheet pin reads into the sheet symbol from the edge the pin is on.
_SHEET_PIN_SPINS = {
    pb.SHS_LEFT: pb.SLSS_RIGHT,
    pb.SHS_RIGHT: pb.SLSS_LEFT,
    pb.SHS_TOP: pb.SLSS_BOTTOM,
    pb.SHS_BOTTOM: pb.SLSS_UP,
}
# How far KiCad's editor puts the name of a sheet symbol above its top edge and the file name
# below its bottom edge, for the default text size and border, in nm.
_SHEET_NAME_GAP = 711_600
_SHEET_FILE_GAP = 584_600
_PAGE_SIZES = {
    name.removeprefix("PS_").replace("ANSI_", "").replace("US_", "US"): value
    for name, value in PageSize.items()
    if name not in ("PS_UNKNOWN", "PS_USER", "PS_GERBER")
}
_PAGE_SIZE_NAMES = {value: name for name, value in _PAGE_SIZES.items()}

_XY = re.compile(r"(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)")
_ID_LENGTH = 8  # of an ID as 'show' prints it; anything shorter is not taken for one
# Option of 'set' -> the attribute of the symbol it controls, and the option value (--dnp is
# True, --no-bom is False) that switches the attribute on.
_SYMBOL_FLAGS = {
    "dnp": ("do_not_populate", True),
    "bom": ("exclude_from_bill_of_materials", False),
    "board": ("exclude_from_board", False),
    "sim": ("exclude_from_simulation", False),
    "pos": ("exclude_from_position_files", False),
}
_FLAG_NAMES = {"dnp": "dnp", "bom": "no-bom", "board": "no-board", "sim": "no-sim", "pos": "no-pos"}
_SEVERITIES = ("ignore", "warning", "error")


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    session.default_headless = {"gui": False, "headless": True}.get(args.kicad)
    # What the layer below reports while it works, such as starting the background server, is
    # printed the way the commands print their remarks.
    notes = logging.StreamHandler()
    notes.setFormatter(logging.Formatter("note: %(message)s"))
    logging.getLogger("cuprum").addHandler(notes)
    logging.getLogger("cuprum").setLevel(logging.INFO)
    try:
        args.handler(args)
    except (CliError, ApiError, KiCadConnectionError, RuntimeError, FileNotFoundError) as error:
        sys.stdout.flush()  # what a command printed before it gave up comes first
        print(f"cuprum: {error}", file=sys.stderr)
        return 1
    return 0


# ---------------------------------------------------------------------------
# Connecting and parsing


@contextmanager
def _schematic(args):
    """Yield (kicad, sheet): the connection and the schematic bound to the sheet the command
    works on, which is the root sheet unless --sheet names another."""
    path = resolve_schematic(args.file)
    if not path.exists():
        raise CliError(f"{path} does not exist; create it with 'cuprum new'")
    with connect(path) as kicad:
        schematic = kicad.get_schematic()
        sheet = _find_sheet(schematic.get_hierarchy(), getattr(args, "sheet", None))
        yield kicad, schematic.for_sheet(sheet)


def _find_sheet(hierarchy, wanted: str | None):
    if wanted is None:
        return hierarchy.root
    sheets = list(hierarchy)
    by_path = [s for s in sheets if s.path.path_human_readable.strip("/") == wanted.strip("/")]
    matches = by_path or [s for s in sheets if s.name == wanted]
    if len(matches) == 1:
        return matches[0]
    known = ", ".join(s.path.path_human_readable for s in sheets)
    problem = "matches several sheets" if matches else "is not a sheet"
    raise CliError(f"{wanted} {problem}; the sheets are {known}")


def _save(kicad) -> None:
    kicad.get_schematic().save()


@contextmanager
def _library(args):
    """For library-only commands: use the project's server if there is a project, otherwise a
    server that is not bound to any project."""
    path = resolve_schematic(args.file, required=False)
    project = path if path is not None and path.exists() else None
    with connect(project, libraries_only=True) as kicad:
        yield kicad


def _xy(token: str) -> Vector2 | None:
    match = _XY.fullmatch(token)
    if match:
        return Vector2.from_xy(round(float(match[1]) * MIL), round(float(match[2]) * MIL))
    return None


def _point_parser(sch):
    """Return a function that turns ``X,Y`` or ``REF.PIN`` into a coordinate. REF is a symbol
    reference or the name of a sheet symbol. The sheet is only read once a pin is referenced."""
    symbols = cache(sch.get_symbols)
    sheets = cache(sch.get_sheet_symbols)

    def parse(token: str) -> Vector2:
        point = _xy(token)
        if point is not None:
            return point
        reference, dot, pin = token.partition(".")
        if not (dot and pin):
            raise CliError(f"bad position {token!r}: expected X,Y in mils or REF.PIN such as R1.2")
        if not any(s.reference == reference for s in symbols()):
            for sheet in sheets():
                if sheet.name_field.text.value == reference:
                    return _find_sheet_pin(sheet, pin).position
        return _find_pin(symbols(), reference, pin).position

    return parse


def _find_pin(symbols, reference: str, pin: str):
    pins = [p for s in _instances(symbols, reference) for p in symbol_pins(s)]
    by_number = [p for p in pins if p.number == pin]
    if by_number:
        return by_number[0]
    by_name = [p for p in pins if p.name == pin]
    # Pins of one name on one point are a stack, several pads behind one pin.
    if len({(p.position.x, p.position.y) for p in by_name}) == 1:
        return by_name[0]
    if by_name:
        numbers = ", ".join(p.number for p in by_name)
        raise CliError(f"{reference} has several pins named {pin} ({numbers}); use the pin number")
    known = ", ".join(sorted((p.number for p in pins), key=natural))
    raise CliError(f"{reference} has no pin {pin}; its pins are {known}")


def _find_sheet_pin(sheet, name: str):
    for pin in sheet.pins:
        if pin.text.value == name:
            return pin
    known = ", ".join(pin.text.value for pin in sheet.pins) or "none"
    raise CliError(f"sheet {sheet.name_field.text.value} has no pin {name}; its pins are {known}")


def _find_sheet_symbol(sch, name: str):
    for sheet in sch.get_sheet_symbols():
        if sheet.name_field.text.value == name:
            return sheet
    raise CliError(f"no sheet symbol named {name} on this sheet")


def _instances(symbols, reference: str):
    """The symbols a command names: the units placed under a reference, or the one symbol with
    an ID, which tells apart symbols that share a reference by mistake."""
    instances = [s for s in symbols if s.reference == reference]
    if not instances and len(reference) >= _ID_LENGTH:
        instances = [s for s in symbols if s.id.value.startswith(reference)]
    if not instances:
        raise CliError(f"no symbol with reference {reference}")
    return instances


def _lib_id(symbol) -> str:
    return f"{symbol.definition.id.library}:{symbol.definition.id.name}"


def _in_use(sch, reference: str, symbol) -> str:
    """What to say of a reference that ``symbol``, anywhere in the design, already has."""
    here = any(s.id.value == symbol.id.value for s in sch.get_symbols())
    where = xy(_at(symbol.position)) + ("" if here else " on another sheet")
    return f"{reference} is already in use, by {_lib_id(symbol)} at {where}"


def _require_free(sch, symbols, reference: str, lib_id: str, unit: int | None) -> None:
    """Refuse a reference that the design already uses, other than for a further unit of the
    same device. KiCad itself takes any reference, and two symbols that share one cannot be
    told apart in the netlist."""
    taken = [s for s in symbols if s.reference == reference]
    if not taken:
        return
    same_device = all(_lib_id(s) == lib_id for s in taken)
    if same_device and unit is not None:
        if any(s.unit == unit for s in taken):
            raise CliError(f"unit {unit} of {reference} is already placed")
        return
    hint = ""
    if same_device and taken[0].definition.unit_count > 1:
        hint = "; to place another unit of it, name the unit with --unit"
    raise CliError(_in_use(sch, reference, taken[0]) + hint)


def _transform(symbol) -> tuple[int, str | None]:
    transform = symbol.transform
    mirror = "x" if transform.mirror_x else "y" if transform.mirror_y else None
    return _DEGREES.get(transform.orientation, 0), mirror


def _set_transform(symbol, rotation: int, mirror: str | None) -> None:
    # Rotating by 180 and mirroring equals mirroring across the other axis without rotating.
    # KiCad reads transforms back in the latter form, and it drops the mirror when it is sent
    # 180 + mirror_x directly.
    if rotation == 180 and mirror:
        rotation, mirror = 0, "y" if mirror == "x" else "x"
    symbol.transform.orientation = _ORIENTATIONS[rotation]
    symbol.transform.mirror_x = mirror == "x"
    symbol.transform.mirror_y = mirror == "y"


def _set_fields(symbol, assignments: list[str]) -> None:
    """Apply NAME=VALUE assignments to the symbol's own fields; an empty value drops the field."""
    fields = list(symbol.user_fields)
    for assignment in assignments:
        name, equals, value = assignment.partition("=")
        if not (name and equals):
            raise CliError(f"bad field {assignment!r}: expected NAME=VALUE")
        existing = next((f for f in fields if f.name == name), None)
        if not value:
            fields = [f for f in fields if f.name != name]
        elif existing is not None:
            existing.text.value = value
        else:
            field = SchematicField()
            field.name = name
            field.text.value = value
            field.text.position = symbol.position
            field.visible = False
            fields.append(field)
    symbol.user_fields = fields


def _next_reference(symbols, prefix: str) -> str:
    pattern = re.compile(re.escape(prefix) + r"(\d+)")
    used = [int(m[1]) for s in symbols if (m := pattern.fullmatch(s.reference))]
    number = max(used, default=0) + 1
    return f"{prefix}{number:02d}" if prefix.startswith("#") else f"{prefix}{number}"


# ---------------------------------------------------------------------------
# Output: what is on a sheet as data, in mils, and that data as text


def _at(position) -> dict:
    return {"x": mil(position.x), "y": mil(position.y)}


def _symbol_data(symbol, *, detail: bool = False) -> dict:
    """A placed symbol; with ``detail`` also its fields, its texts, and where its pins are and
    which side of the symbol each is on as placed, the way a wire leaves it."""
    rotation, mirror = _transform(symbol)
    data = {
        "reference": symbol.reference,
        "id": symbol.id.value,
        "lib_id": _lib_id(symbol),
        "value": symbol.value or None,
        "position": _at(symbol.position),
        "rotation": rotation,
        "mirror": mirror,
        "unit": _unit(symbol),
        "footprint": symbol.footprint_field.text.value or None,
        "dnp": symbol.attributes.do_not_populate,
        "excluded_from": [
            option
            for option, (attribute, _value) in _SYMBOL_FLAGS.items()
            if option != "dnp" and getattr(symbol.attributes, attribute)
        ],
    }
    if detail:
        data["fields"] = {field.name: field.text.value for field in symbol.user_fields}
        data["texts"] = [
            _field_data(getattr(symbol, f"{name}_field"), name) for name in ("reference", "value")
        ]
        data["pins"] = [
            {
                "number": pin.number,
                "name": pin.name if pin.name not in ("", "~") else None,
                "type": pin.electrical_type,
                "position": _at(pin.position),
                "side": pin.side,
            }
            for pin in sorted(symbol_pins(symbol), key=lambda p: natural(p.number))
        ]
    return data


def _unit(symbol) -> int | None:
    """Which unit of a multi-unit device the symbol is; None for a device of one unit."""
    return symbol.unit if symbol.definition.unit_count > 1 else None


def _symbol_lines(data: dict, *, detail: bool = False) -> list[str]:
    parts = [data["reference"], data["lib_id"]]
    if data["value"]:
        parts.append(data["value"])
    parts.append("@" + xy(data["position"]))
    if data["rotation"]:
        parts.append(f"rot{data['rotation']}")
    if data["mirror"]:
        parts.append(f"mirror-{data['mirror']}")
    if data["unit"] is not None:
        parts.append(f"unit{data['unit']}")
    if data["footprint"]:
        parts.append(f"fp={data['footprint']}")
    if data["dnp"]:
        parts.append("dnp")
    parts += [f"no-{name}" for name in data["excluded_from"]]
    lines = ["  ".join(parts)]
    if detail:
        fields = [f"{name}={value}" for name, value in data["fields"].items()]
        if fields:
            lines.append("  fields: " + "  ".join(fields))
        lines += ["  " + _field_row(text) for text in data["texts"]]
        for pin in data["pins"]:
            lines.append(
                f"  {pin['number']:<4} {pin['name'] or '~':<12} {pin['type']:<14} "
                f"@{xy(pin['position'])}  {pin['side'] or ''}".rstrip()
            )
    return lines


def _symbol_listing(*, detail: bool):
    """The text of a command that answers with symbols."""
    return lambda data: [
        line for symbol in data["symbols"] for line in _symbol_lines(symbol, detail=detail)
    ]


def _field_data(field, name: str) -> dict:
    return {"name": name, "position": _at(field.text.position), "visible": field.visible}


def _field_row(data: dict) -> str:
    hidden = "" if data["visible"] else "  hidden"
    return f"{data['name']} text  @{xy(data['position'])}{hidden}"


def _line_data(line) -> dict:
    return {"id": line.id.value, "start": _at(line.start), "end": _at(line.end)}


def _line_row(data: dict) -> str:
    return f"{data['id'][:8]}  {xy(data['start'])} -> {xy(data['end'])}"


def _label_data(label) -> dict:
    shaped = isinstance(label, (GlobalLabel, HierarchicalLabel))
    return {
        "id": label.id.value,
        "kind": _LABEL_KINDS.get(type(label), "directive"),
        "text": label.text.value,
        "position": _at(label.position),
        "spin": _SPIN_NAMES.get(label.spin_style),
        "shape": _SHAPE_NAMES.get(label.shape) if shaped else None,
    }


def _label_row(data: dict) -> str:
    position = xy(data["position"])
    return (
        f"{data['id'][:8]}  {data['kind']} {data['text']}  @{position}  {data['spin'] or ''}"
    ).rstrip()


def _marker_data(item) -> dict:
    return {"id": item.id.value, "position": _at(item.position)}


def _marker_row(data: dict) -> str:
    return f"{data['id'][:8]}  @{xy(data['position'])}"


def _sheet_data(sheet) -> dict:
    return {
        "id": sheet.id.value,
        "name": sheet.name_field.text.value,
        "file": sheet.filename_field.text.value,
        "position": _at(sheet.position),
        "width": mil(sheet.size.x),
        "height": mil(sheet.size.y),
        "pins": [
            {
                "name": pin.text.value,
                "shape": _SHAPE_NAMES.get(pin.shape),
                "position": _at(pin.position),
            }
            for pin in sheet.pins
        ],
    }


def _sheet_lines(data: dict) -> list[str]:
    size = f"{num(data['width'])}x{num(data['height'])}"
    lines = [f"{data['id'][:8]}  {data['name']}  {data['file']}  @{xy(data['position'])}  {size}"]
    for pin in data["pins"]:
        lines.append(f"  {pin['name']}  {pin['shape'] or ''}  @{xy(pin['position'])}".rstrip())
    return lines


def _new_sheet_lines(data: dict) -> list[str]:
    lines = [line for sheet in data["sheet_symbols"] for line in _sheet_lines(sheet)]
    return ["sheet " + lines[0], *lines[1:]]


def _note_data(text) -> dict:
    return {"id": text.id.value, "position": _at(text.position), "text": text.value}


def _note_row(data: dict) -> str:
    return f"{data['id'][:8]}  @{xy(data['position'])}  {data['text']!r}"


def _box_frame(box) -> tuple[int, int, int, int]:
    """Left, top, width and height of a text box, whichever way round its corners are stored."""
    (x1, y1), (x2, y2) = ((corner.x, corner.y) for corner in (box.top_left, box.bottom_right))
    return min(x1, x2), min(y1, y2), abs(x2 - x1), abs(y2 - y1)


def _text_box_data(box) -> dict:
    left, top, width, height = _box_frame(box)
    return {
        "id": box.id.value,
        "position": {"x": mil(left), "y": mil(top)},
        "width": mil(width),
        "height": mil(height),
        "text": box.value,
    }


def _text_box_row(data: dict) -> str:
    size = f"{num(data['width'])}x{num(data['height'])}"
    return f"{data['id'][:8]}  @{xy(data['position'])}  {size}  {data['text']!r}"


def _sheet_contents(data: dict) -> list[str]:
    sections = {
        "symbols": [_symbol_lines(symbol)[0] for symbol in data["symbols"]],
        "sheets": [row for sheet in data["sheet_symbols"] for row in _sheet_lines(sheet)],
        "wires": [_line_row(wire) for wire in data["wires"]],
        "buses": [_line_row(bus) for bus in data["buses"]],
        "junctions": [_marker_row(junction) for junction in data["junctions"]],
        "labels": [_label_row(label) for label in data["labels"]],
        "no-connects": [_marker_row(marker) for marker in data["no_connects"]],
        "text": [_note_row(note) for note in data["texts"]],
        "text boxes": [_text_box_row(box) for box in data["text_boxes"]],
    }
    return section_lines(sections) or ["(empty)"]


# ---------------------------------------------------------------------------
# Commands


def _cmd_new(args):
    path = Path(args.path).expanduser().resolve()
    if path.suffix != ".kicad_sch":
        raise CliError("the file name must end in .kicad_sch")
    if path.exists():
        raise CliError(f"{path} already exists")
    with connect(path) as kicad:
        _save(kicad)
    emit(args, {"created": str(path)}, lambda data: [f"created {data['created']}"])


def _cmd_show(args):
    with _schematic(args) as (_kicad, sch):
        symbols = sorted(sch.get_symbols(), key=lambda s: (natural(s.reference), s.unit))
        if args.references:
            chosen = [s for reference in args.references for s in _instances(symbols, reference)]
            data = {"symbols": [_symbol_data(symbol, detail=True) for symbol in chosen]}
            emit(args, data, _symbol_listing(detail=True))
            return

        lines, texts = sch.get_lines(), sch.get_text()

        def lines_of(kind) -> list[dict]:
            return sorted((_line_data(w) for w in lines if w.type == kind), key=_line_row)

        data = {
            "symbols": [_symbol_data(symbol) for symbol in symbols],
            "sheet_symbols": [_sheet_data(sheet) for sheet in sch.get_sheet_symbols()],
            "wires": lines_of(pb.SLT_WIRE),
            "buses": lines_of(pb.SLT_BUS),
            "junctions": [_marker_data(junction) for junction in sch.get_junctions()],
            "labels": [_label_data(label) for label in sch.get_labels()],
            "no_connects": [_marker_data(marker) for marker in sch.get_no_connects()],
            "texts": [_note_data(t) for t in texts if isinstance(t, SchematicText)],
            "text_boxes": [_text_box_data(t) for t in texts if isinstance(t, SchematicTextBox)],
        }
        emit(args, data, _sheet_contents)


def _cmd_sheets(args):
    root_file = resolve_schematic(args.file).name
    with _schematic(args) as (kicad, _sch):
        sheets = [
            {
                "path": sheet.path.path_human_readable,
                "file": sheet.filename or root_file,
                "page": sheet.page_number,
            }
            for sheet in kicad.get_schematic().get_hierarchy()
        ]
    emit(
        args,
        {"sheets": sheets},
        lambda data: [f"{s['path']:<24} {s['file']}  page {s['page']}" for s in data["sheets"]],
    )


def _cmd_sheet_add(args):
    with _schematic(args) as (kicad, sch):
        size = _xy(args.size)
        if size is None:
            raise CliError(f"bad size {args.size!r}: expected WIDTH,HEIGHT in mils")
        sheet = SheetSymbol()
        sheet.position = _point_parser(sch)(args.at)
        sheet.size = size
        sheet.name_field.text.value = args.name
        sheet.filename_field.text.value = args.file_name or f"{args.name}.kicad_sch"
        # KiCad creates the sheet symbol with both texts hidden at the page origin. Put them
        # where its editor does: the name above the top-left corner, the file name below the
        # bottom-left one. This is a second step because text attributes sent with a new item
        # replace all of KiCad's defaults, the text size among them.
        sheet = sch.create_items(sheet)[0]
        left, top = sheet.position.x, sheet.position.y
        for field, y, alignment in (
            (sheet.name_field, top - _SHEET_NAME_GAP, VerticalAlignment.VA_BOTTOM),
            (sheet.filename_field, top + sheet.size.y + _SHEET_FILE_GAP, VerticalAlignment.VA_TOP),
        ):
            field.visible = True
            field.text.position = Vector2.from_xy(left, y)
            field.text.attributes.horizontal_alignment = HorizontalAlignment.HA_LEFT
            field.text.attributes.vertical_alignment = alignment
        created = sch.update_items(sheet)
        _save(kicad)
        emit(args, {"sheet_symbols": [_sheet_data(created[0])]}, _new_sheet_lines)


def _cmd_sheet_pin(args):
    with _schematic(args) as (kicad, sch):
        sheet = _find_sheet_symbol(sch, args.sheet_name)
        wanted = _point_parser(sch)(args.at)
        left, top = sheet.position.x, sheet.position.y
        right, bottom = left + sheet.size.x, top + sheet.size.y
        # A sheet pin sits on the border: move the point onto the nearest edge.
        x, y = min(max(wanted.x, left), right), min(max(wanted.y, top), bottom)
        side, x, y = min(
            (
                (abs(x - left), pb.SHS_LEFT, left, y),
                (abs(x - right), pb.SHS_RIGHT, right, y),
                (abs(y - top), pb.SHS_TOP, x, top),
                (abs(y - bottom), pb.SHS_BOTTOM, x, bottom),
            )
        )[1:]
        pin = SheetPin()
        pin.text.value = args.name
        pin.position = Vector2.from_xy(x, y)
        pin.side = side
        pin.shape = _SHAPES[args.shape]
        sheet.pins.append(pin)
        # KiCad does not derive the direction of the name from the side when the pin comes
        # through the API: left alone, every name reads leftwards, out of a left edge.
        for placed in sheet.pins:
            placed.spin_style = _SHEET_PIN_SPINS.get(placed.side, placed.spin_style)
        updated = sch.update_items(sheet)
        _save(kicad)
        emit(args, {"sheet_symbols": [_sheet_data(updated[0])]}, _new_sheet_lines)


def _cmd_add(args):
    with _schematic(args) as (kicad, sch):
        definition = kicad.get_library_symbol(args.lib_id)
        if args.unit is not None and args.ref is None:
            raise CliError("--unit needs --ref to say which device the unit belongs to")
        # References have to be unique across every sheet, not just this one.
        placed = kicad.get_schematic().get_symbols()
        if args.ref is not None:
            _require_free(sch, placed, args.ref, args.lib_id, args.unit)
        reference = args.ref or _next_reference(placed, definition.reference_field.text.value)
        symbol = sch.place_symbol_from_library(
            args.lib_id,
            _point_parser(sch)(args.at),
            orientation=_ORIENTATIONS[args.rot],
            unit=args.unit,
            reference=reference,
        )
        if args.mirror or args.value is not None or args.footprint is not None or args.field:
            if args.mirror:
                _set_transform(symbol, args.rot, args.mirror)
            if args.value is not None:
                symbol.value = args.value
            if args.footprint is not None:
                symbol.footprint_field.text.value = args.footprint
            _set_fields(symbol, args.field)
            symbol = update_symbol(sch, symbol)
        _save(kicad)
        emit(args, {"symbols": [_symbol_data(symbol, detail=True)]}, _symbol_listing(detail=True))


def _cmd_set(args):
    with _schematic(args) as (kicad, sch):
        instances = _instances(sch.get_symbols(), args.reference)
        if args.unit is not None:
            instances = [s for s in instances if s.unit == args.unit]
            if not instances:
                raise CliError(f"unit {args.unit} of {args.reference} is not placed")
        moving = args.at is not None or args.rot is not None or args.mirror is not None
        if moving and len(instances) > 1:
            raise CliError(f"{args.reference} has several units placed; pick one with --unit")
        if args.ref is not None:
            renamed = {s.id.value for s in instances}
            for other in kicad.get_schematic().get_symbols():
                if other.reference == args.ref and other.id.value not in renamed:
                    raise CliError(_in_use(sch, args.ref, other))

        updated = []
        for symbol in instances:
            if args.value is not None:
                symbol.value = args.value
            if args.footprint is not None:
                symbol.footprint_field.text.value = args.footprint
            if args.ref is not None:
                symbol.reference = args.ref
            if args.at is not None:
                symbol.position = _point_parser(sch)(args.at)
            if args.rot is not None or args.mirror is not None:
                rotation, mirror = _transform(symbol)
                if args.rot is not None:
                    rotation = args.rot
                if args.mirror is not None:
                    mirror = None if args.mirror == "none" else args.mirror
                _set_transform(symbol, rotation, mirror)
            _set_fields(symbol, args.field)
            for option, (attribute, value) in _SYMBOL_FLAGS.items():
                if getattr(args, option) is not None:
                    setattr(symbol.attributes, attribute, getattr(args, option) == value)
            updated.append(update_symbol(sch, symbol))
        _save(kicad)
        # The text only spells a symbol out when its pins moved or its fields changed.
        data = {"symbols": [_symbol_data(symbol, detail=True) for symbol in updated]}
        emit(args, data, _symbol_listing(detail=moving or bool(args.field)))


def _cmd_field(args):
    if args.at is None and args.visible is None:
        raise CliError("nothing to do: give a position, --hide or --show")
    with _schematic(args) as (kicad, sch):
        instances = _instances(sch.get_symbols(), args.reference)
        if args.unit is not None:
            instances = [s for s in instances if s.unit == args.unit]
            if not instances:
                raise CliError(f"unit {args.unit} of {args.reference} is not placed")
        if args.at is not None and len(instances) > 1:
            raise CliError(f"{args.reference} has several units placed; pick one with --unit")
        rows = []
        for symbol in instances:
            fields = {
                "reference": symbol.reference_field,
                "value": symbol.value_field,
                "footprint": symbol.footprint_field,
                **{field.name: field for field in symbol.user_fields},
            }
            field = fields.get(args.name)
            if field is None:
                raise CliError(
                    f"{args.reference} has no field {args.name}; it has {', '.join(fields)}"
                )
            if args.at is not None:
                field.text.position = _point_parser(sch)(args.at)
            if args.visible is not None:
                field.visible = args.visible
            update_symbol(sch, symbol)
            rows.append(
                {
                    "reference": args.reference,
                    "unit": _unit(symbol),
                    **_field_data(field, args.name),
                }
            )
        _save(kicad)
        emit(
            args,
            {"fields": rows},
            lambda data: [f"{row['reference']} {_field_row(row)}" for row in data["fields"]],
        )


def _cmd_wire(args):
    with _schematic(args) as (kicad, sch):
        parse = _point_parser(sch)
        points = [parse(token) for token in args.points]
        segments = []
        for start, end in pairwise(points):
            if (start.x, start.y) == (end.x, end.y):
                continue
            segment = SchematicLine()
            segment.start, segment.end, segment.type = start, end, pb.SLT_WIRE
            segments.append(segment)
        if not segments:
            raise CliError("need at least two distinct points")
        created = sch.create_items(segments)
        _save(kicad)
        emit(
            args,
            {"wires": [_line_data(line) for line in _settled_wires(sch, created)]},
            lambda data: [f"wire {_line_row(wire)}" for wire in data["wires"]],
        )


def _settled_wires(sch, created) -> list:
    """The wires that the new segments are part of once KiCad has tidied up. It joins a wire
    with the ones it continues, and the joined wire has another ID than the segment that was
    created and reaches further."""
    wires = [line for line in sch.get_lines() if line.type == pb.SLT_WIRE]
    settled = {}
    for segment in created:
        ends = (segment.start, segment.end)
        wire = next((w for w in wires if all(_on_line(w, end) for end in ends)), segment)
        settled[wire.id.value] = wire
    return list(settled.values())


def _on_line(line, point) -> bool:
    (ax, ay), (bx, by) = (line.start.x, line.start.y), (line.end.x, line.end.y)
    return (
        (bx - ax) * (point.y - ay) == (by - ay) * (point.x - ax)
        and min(ax, bx) <= point.x <= max(ax, bx)
        and min(ay, by) <= point.y <= max(ay, by)
    )


def _cmd_label(args):
    with _schematic(args) as (kicad, sch):
        label = (
            GlobalLabel() if args.is_global else HierarchicalLabel() if args.hier else LocalLabel()
        )
        label.position = _point_parser(sch)(args.at)
        label.text.value = args.text
        label.spin_style = _SPINS[args.spin]
        if args.shape is not None:
            if isinstance(label, LocalLabel):
                raise CliError("--shape only applies to global and hierarchical labels")
            label.shape = _SHAPES[args.shape]
        created = sch.create_items(label)
        _save(kicad)
        emit(args, {"labels": [_label_data(created[0])]}, _label_and_note_lines)


def _label_and_note_lines(data: dict) -> list[str]:
    labels = [f"label {_label_row(label)}" for label in data.get("labels", [])]
    notes = [f"text {_note_row(note)}" for note in data.get("texts", [])]
    return labels + notes + [f"text box {_text_box_row(box)}" for box in data.get("text_boxes", [])]


def _marker_command(factory, name, key, getter, what, why=""):
    def command(args):
        with _schematic(args) as (kicad, sch):
            parse = _point_parser(sch)
            items = []
            for token in args.points:
                item = factory()
                item.position = parse(token)
                items.append(item)
            sch.create_items(items)
            _save(kicad)
            # What KiCad answers the request with is not always what the sheet ends up with: it
            # tidies up afterwards, and that can drop a marker or give it another ID.
            current = {(m.position.x, m.position.y): m for m in getattr(sch, getter)()}
            places = dict.fromkeys((item.position.x, item.position.y) for item in items)
            emit(
                args,
                {key: [_marker_data(current[place]) for place in places if place in current]},
                lambda data: [f"{name} {_marker_row(marker)}" for marker in data[key]],
            )
            for x, y in places:
                if (x, y) not in current:
                    note(f"KiCad kept no {what} at {num(mil(x))},{num(mil(y))}{why}")

    return command


def _box_size(size: str) -> tuple[int, int] | None:
    """The ``WIDTH,HEIGHT`` of --box; None for the option without a size, which asks for a box
    as large as its text needs."""
    if not size:
        return None
    wanted = _xy(size)
    if wanted is None or wanted.x <= 0 or wanted.y <= 0:
        raise CliError(f"bad size {size!r} for --box: expected WIDTH,HEIGHT in mils")
    return wanted.x, wanted.y


def _resize_box(kicad, box, size: tuple[int, int] | None) -> None:
    """Give a text box this size or, without one, the size its text needs: the lines as they
    are written plus the margins, rounded up to the grid."""
    left, top, _width, _height = _box_frame(box)
    if size is None:
        text = Text()
        text.value = box.value
        text.attributes = box.textbox.attributes
        extents = kicad.get_text_extents(text).size
        size = (
            -(-(extents.x + box.margin_left + box.margin_right) // GRID) * GRID,
            -(-(extents.y + box.margin_top + box.margin_bottom) // GRID) * GRID,
        )
    box.top_left = Vector2.from_xy(left, top)
    box.bottom_right = Vector2.from_xy(left + size[0], top + size[1])


def _cmd_text(args):
    size = None if args.box is None else _box_size(args.box)
    with _schematic(args) as (kicad, sch):
        if args.box is not None:
            box = SchematicTextBox()
            box.top_left = _point_parser(sch)(args.at)
            box.bottom_right = box.top_left
            box.value = args.text
            _resize_box(kicad, box, size or (GRID, GRID))
            box = sch.create_items(box)[0]
            if size is None:
                # Only now does the box have KiCad's default text size and margins, which the
                # size that fits the text depends on.
                _resize_box(kicad, box, None)
                box = sch.update_items(box)[0]
            _save(kicad)
            emit(args, {"text_boxes": [_text_box_data(box)]}, _label_and_note_lines)
            return
        text = SchematicText()
        text.position = _point_parser(sch)(args.at)
        text.value = args.text
        # Let KiCad fill in its default size and style first: attributes sent with a new text
        # replace all of them, and an unset size makes the text vanish. Then anchor the text at
        # its bottom-left corner, the way a note typed in the editor is.
        text = sch.create_items(text)[0]
        text.text.attributes.horizontal_alignment = HorizontalAlignment.HA_LEFT
        text.text.attributes.vertical_alignment = VerticalAlignment.VA_BOTTOM
        created = sch.update_items(text)
        _save(kicad)
        emit(args, {"texts": [_note_data(created[0])]}, _label_and_note_lines)


def _cmd_edit(args):
    if args.at is None and args.text is None and args.spin is None and args.box is None:
        raise CliError("nothing to do: give --at, --text, --spin or --box")
    size = None if args.box is None else _box_size(args.box)
    with _schematic(args) as (kicad, sch):
        labels, texts = sch.get_labels(), sch.get_text()
        matches = [item for item in [*labels, *texts] if item.id.value.startswith(args.target)]
        if len(matches) != 1:
            problem = "matches several objects" if matches else "is not the ID of a label or text"
            raise CliError(f"{args.target} {problem}")
        item = matches[0]
        is_label = any(item is label for label in labels)
        is_box = isinstance(item, SchematicTextBox)
        if args.box is not None and not is_box:
            raise CliError("--box only applies to text boxes")
        if args.at is not None:
            at = _point_parser(sch)(args.at)
            if is_box:
                _left, _top, width, height = _box_frame(item)
                item.top_left = at
                item.bottom_right = Vector2.from_xy(at.x + width, at.y + height)
            else:
                item.position = at
        if args.text is not None:
            if is_label:
                item.text.value = args.text
            else:
                item.value = args.text
        if args.spin is not None:
            if not is_label:
                raise CliError("--spin only applies to labels")
            item.spin_style = _SPINS[args.spin]
        if args.box is not None:
            _resize_box(kicad, item, size)
        updated = sch.update_items(item)[0]
        _save(kicad)
        data = {
            "labels": [_label_data(updated)] if is_label else [],
            "texts": [] if is_label or is_box else [_note_data(updated)],
            "text_boxes": [_text_box_data(updated)] if is_box else [],
        }
        emit(args, data, _label_and_note_lines)


def _cmd_rm(args):
    with _schematic(args) as (kicad, sch):
        symbols = sch.get_symbols()

        @cache
        def others():
            lines = [("wire" if w.type == pb.SLT_WIRE else "line", w) for w in sch.get_lines()]
            return (
                lines
                + [("label", item) for item in sch.get_labels()]
                + [("junction", item) for item in sch.get_junctions()]
                + [("nc", item) for item in sch.get_no_connects()]
                + [("sheet", item) for item in sch.get_sheet_symbols()]
                + [
                    ("text box" if isinstance(item, SchematicTextBox) else "text", item)
                    for item in sch.get_text()
                ]
            )

        doomed = []
        # A shell variable that holds several targets can arrive as one argument.
        for target in (target for argument in args.targets for target in argument.split()):
            matches = [("symbol", s) for s in symbols if s.reference == target]
            if not matches:
                if len(target) >= _ID_LENGTH:
                    matches = [
                        (kind, item)
                        for kind, item in [*(("symbol", s) for s in symbols), *others()]
                        if item.id.value.startswith(target)
                    ]
                if len(matches) != 1:
                    problem = (
                        "matches several objects" if matches else "is neither a reference nor an ID"
                    )
                    raise CliError(
                        f"{target} {problem}; nothing was removed. KiCad joins wires that meet "
                        "end to end, which gives them new IDs; 'cuprum show' lists the current ones"
                    )
            doomed += matches
        sch.remove_items([item for _kind, item in doomed])
        _save(kicad)
        emit(
            args, {"removed": [_removed_data(kind, item) for kind, item in doomed]}, _removed_lines
        )


def _removed_data(kind: str, item) -> dict:
    """A removed object. A wire or line comes with its ends: KiCad joins wires that continue
    each other, so the one behind an ID can be longer than the one that was drawn."""
    is_line = kind in ("wire", "line")
    return {
        "kind": kind,
        "reference": item.reference if kind == "symbol" else None,
        "id": item.id.value,
        "start": _at(item.start) if is_line else None,
        "end": _at(item.end) if is_line else None,
    }


def _removed_lines(data: dict) -> list[str]:
    lines = []
    symbols = [row["reference"] for row in data["removed"] if row["kind"] == "symbol"]
    for row in data["removed"]:
        if row["kind"] == "symbol":
            count = symbols.count(row["reference"])
            line = f"removed {row['reference']}" + (f" ({count} symbols)" if count > 1 else "")
            if line not in lines:
                lines.append(line)
        elif row["start"] is not None:
            ends = f"{xy(row['start'])} -> {xy(row['end'])}"
            lines.append(f"removed {row['kind']} {row['id'][:8]}  {ends}")
        else:
            lines.append(f"removed {row['kind']} {row['id'][:8]}")
    return lines


def _cmd_page(args):
    with _schematic(args) as (kicad, sch):
        page = sch.get_page_settings()
        title_block = sch.get_title_block()
        if args.size is not None:
            page.page_size = _PAGE_SIZES[args.size]
        if args.portrait is not None:
            page.orientation = (
                PageOrientation.PO_PORTRAIT if args.portrait else PageOrientation.PO_LANDSCAPE
            )
        if args.size is not None or args.portrait is not None:
            page = sch.set_page_settings(page)
        titles = {
            "title": args.title,
            "revision": args.rev,
            "date": args.date,
            "company": args.company,
        }
        retitled = any(value is not None for value in titles.values())
        if retitled:
            for name, value in titles.items():
                if value is not None:
                    setattr(title_block, name, value)
            sch.set_title_block(title_block)
            title_block = sch.get_title_block()
        if args.size is not None or args.portrait is not None or retitled:
            _save(kicad)

        portrait = page.orientation == PageOrientation.PO_PORTRAIT
        data = {
            "size": _PAGE_SIZE_NAMES.get(page.page_size, "custom"),
            "orientation": "portrait" if portrait else "landscape",
            **{name: getattr(title_block, name) or None for name in titles},
        }
        emit(
            args,
            data,
            lambda data: [
                f"page: {data['size']} {data['orientation']}",
                *(f"{name}: {data[name]}" for name in titles if data[name]),
            ],
        )


def _cmd_netlist(args):
    with _schematic(args) as (kicad, _sch):
        nets = netlist(kicad.get_schematic())
    data = {"nets": [{"name": name, "pins": nets[name]} for name in sorted(nets, key=natural)]}
    emit(
        args,
        data,
        lambda data: (
            [f"{net['name']}: {' '.join(net['pins'])}" for net in data["nets"]] or ["(no nets)"]
        ),
    )


def _set_erc_severities(args) -> None:
    """Store the severities given with --severity in the project file."""
    wanted = []
    for assignment in args.severity:
        check, _equals, severity = assignment.partition("=")
        if severity not in _SEVERITIES:
            choices = ", ".join(f"CHECK={severity}" for severity in _SEVERITIES)
            raise CliError(f"bad severity {assignment!r}: expected {choices}")
        wanted.append((check, severity))
    path = resolve_schematic(args.file)
    stored = []

    def change(settings: dict) -> None:
        severities = settings.get("erc", {}).get("rule_severities", {})
        for check, severity in wanted:
            key = erc_severity_key(severities, check)
            if key is None:
                raise CliError(
                    f"{check} is not a check with a severity: name it as 'cuprum erc' prints "
                    f"it, or as {path.with_suffix('.kicad_pro').name} does under "
                    "erc.rule_severities"
                )
            stored.append((key, severities[key], severity))
            severities[key] = severity

    try:
        edit_project(path, change)
    except ProjectInGui as error:
        raise CliError(
            f"{error}: set the severity there, in Schematic Setup > Electrical Rules > "
            "Violation Severity"
        ) from None
    for key, before, severity in stored:
        note(f"{key} is {severity} already" if before == severity else f"{key} is now {severity}")


def _cmd_erc(args):
    if args.severity:
        _set_erc_severities(args)
    with _schematic(args) as (kicad, _sch):
        violations = run_erc(kicad.get_schematic())
    data = {"violations": [violation_data(violation, _at) for violation in violations]}
    emit(args, data, lambda data: violation_lines(data) or ["ERC reported no violations"])


def _cmd_render(args):
    schematic = resolve_schematic(args.file)
    if not schematic.exists():
        raise CliError(f"{schematic} does not exist; create it with 'cuprum new'")
    directory = render_directory(schematic, args.out)
    if args.area is None:
        files = render_schematic(schematic, directory, dpi=args.dpi, crop=not args.full_page)
        data = {"files": [str(path) for path in files], "area": None, "pixels_per_mil": None}
        emit(args, data, _render_lines)
        return
    corners = [_xy(token) for token in args.area]
    if None in corners:
        raise CliError("--area takes two corners as X,Y in mils")
    xs, ys = sorted(c.x / MIL for c in corners), sorted(c.y / MIL for c in corners)
    if xs[0] == xs[1] or ys[0] == ys[1]:
        raise CliError("--area takes two opposite corners of a rectangle")
    with connect(schematic) as kicad:
        sheet = _find_sheet(kicad.get_schematic().get_hierarchy(), args.sheet)
    area = area_data(xs, ys)
    name = schematic.stem if args.sheet is None else f"{schematic.stem}-{sheet.name}"
    output = directory / f"{name}-{area_row(area).replace(' -> ', '-')}.png"
    scale = render_schematic_area(
        schematic,
        output,
        (xs[0], ys[0], xs[1], ys[1]),
        page=sheet.page_number,
        page_file=schematic.parent / sheet.filename if sheet.filename else schematic,
        dpi=args.dpi,
    )
    data = {"files": [str(output)], "area": area, "pixels_per_mil": number(scale, 6)}
    emit(args, data, _render_lines)


def _render_lines(data: dict) -> list[str]:
    lines = list(data["files"])
    if data["area"] is not None:
        scale = data["pixels_per_mil"] * 100
        lines.append(f"shows {area_row(data['area'])} at {scale:g} pixels per 100 mil")
    return lines


def _cmd_find(args):
    with _library(args) as kicad:
        if args.footprint:
            identifiers = kicad.get_library_footprints()
        else:
            identifiers = kicad.get_library_symbols()
        words = [word.lower() for argument in args.query for word in argument.split()]
        hits = []
        for identifier in identifiers:
            full_name = f"{identifier.library}:{identifier.name}"
            if all(word in full_name.lower() for word in words):
                exact = identifier.name.lower() in words
                hits.append((not exact, len(identifier.name), full_name, identifier))
        hits.sort(key=lambda hit: hit[:3])
        shown = hits[: args.limit]

        descriptions = {}
        if shown and not args.footprint:
            command = library_commands_pb2.GetItemsFromLibrary()
            command.type = LibraryType.LT_SYMBOL
            for *_rank, identifier in shown:
                command.item_ids.add().CopyFrom(identifier.proto)
            # The KiCad object has no public way to send a raw command, hence its private client.
            response = kicad._client.send(command, editor_commands_pb2.GetItemsResponse)
            for item in response.items:
                symbol = SchematicSymbol(proto=unpack_any(item))
                key = f"{symbol.id.library}:{symbol.id.name}"
                descriptions[key] = symbol.description_field.text.value

    matches = [
        {"lib_id": full_name, "description": descriptions.get(full_name) or None}
        for _exact, _length, full_name, _identifier in shown
    ]
    emit(args, {"matches": matches, "total": len(hits)}, _find_lines)


def _find_lines(data: dict) -> list[str]:
    lines = [f"{m['lib_id']}  {m['description'] or ''}".rstrip() for m in data["matches"]]
    if data["total"] > len(data["matches"]):
        more = data["total"] - len(data["matches"])
        lines.append(f"... {more} more; add a keyword or raise --limit")
    if not data["total"]:
        lines.append("nothing found")
    return lines


def _cmd_sym(args):
    with _library(args) as kicad:
        symbol = kicad.get_library_symbol(args.lib_id)
    emit(args, symbol_definition_data(args.lib_id, symbol), symbol_definition_lines)


def _cmd_kicad_cli(args):
    sys.stdout.flush()
    os.execv(kicad_cli(), ["kicad-cli", *args.arguments])


def _cmd_stop(args):
    path = resolve_schematic(args.file, required=False)
    emit(
        args,
        {"stopped": stop(path)},
        lambda data: [
            "stopped the background KiCad server"
            if data["stopped"]
            else "no background KiCad server running"
        ],
    )


# ---------------------------------------------------------------------------
# Arguments


def _add_kicad_choice(parser, default) -> None:
    """The options that say which KiCad a command works in."""
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument(
        "--gui",
        dest="kicad",
        action="store_const",
        const="gui",
        default=default,
        help="work in a running KiCad that has the design open, and fail when none has instead "
        "of starting a background server",
    )
    choice.add_argument(
        "--headless",
        dest="kicad",
        action="store_const",
        const="headless",
        default=default,
        help="work in the project's background server, also beside a running KiCad that has "
        "the project open, though not on a document that this KiCad has open itself",
    )


def _build_parser() -> argparse.ArgumentParser:
    file_help = "schematic file; defaults to the only KiCad project in the current directory"
    common = argparse.ArgumentParser(add_help=False)
    # SUPPRESS keeps a subcommand that was not given -f from overwriting a -f placed before it.
    common.add_argument("-f", "--file", default=argparse.SUPPRESS, help=file_help)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=JSON_HELP)
    _add_kicad_choice(common, argparse.SUPPRESS)
    on_sheet = argparse.ArgumentParser(add_help=False, parents=[common])
    on_sheet.add_argument(
        "--sheet", metavar="NAME", help="work on this sub-sheet (name or path) instead of the root"
    )

    parser = argparse.ArgumentParser(
        prog="cuprum",
        description="Edit a KiCad schematic through the IPC API. Coordinates are in mils on a "
        "50 mil grid. A position is either X,Y or REF.PIN (R1.2, U3.VDD). Changes are saved "
        "immediately. The board commands live under 'cuprum pcb'.",
    )
    parser.add_argument("-f", "--file", help=file_help)
    parser.add_argument("--json", action="store_true", help=JSON_HELP)
    _add_kicad_choice(parser, None)
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, handler, help_text, *, parent=on_sheet, into=sub):
        subparser = into.add_parser(name, parents=[parent], help=help_text, description=help_text)
        subparser.set_defaults(handler=handler)
        return subparser

    p = command("new", _cmd_new, "create an empty schematic project", parent=common)
    p.add_argument("path", help="the .kicad_sch file to create")

    p = command(
        "show",
        _cmd_show,
        "list what is on the sheet; with references, show those symbols' pins and fields",
    )
    p.add_argument("references", nargs="*", metavar="REF")

    p = command("add", _cmd_add, "place a symbol from a library and print its pin positions")
    p.add_argument("lib_id", metavar="LIB:SYMBOL", help="e.g. Device:R or power:GND")
    p.add_argument(
        "at",
        metavar="POSITION",
        help="symbol origin; for a power symbol, the pin to attach to (C1.2)",
    )
    p.add_argument("--ref", help="reference; defaults to the next free one for the symbol's prefix")
    p.add_argument("--rot", type=int, choices=sorted(_ORIENTATIONS), default=0)
    p.add_argument("--mirror", choices=["x", "y"], help="x flips top-bottom, y flips left-right")
    p.add_argument("--unit", type=int, help="unit of a multi-unit device; requires --ref")
    p.add_argument("--value")
    p.add_argument("--footprint", help="e.g. Resistor_SMD:R_0603_1608Metric")
    p.add_argument(
        "--field", action="append", default=[], metavar="NAME=VALUE", help="e.g. MPN=RC0603"
    )

    p = command("set", _cmd_set, "change a placed symbol; moving it does not drag attached wires")
    p.add_argument("reference", metavar="REF")
    p.add_argument("--value")
    p.add_argument("--footprint")
    p.add_argument("--ref", help="new reference")
    p.add_argument("--at", metavar="X,Y", help="new symbol origin")
    p.add_argument("--rot", type=int, choices=sorted(_ORIENTATIONS))
    p.add_argument("--mirror", choices=["x", "y", "none"])
    p.add_argument("--unit", type=int, help="for a multi-unit device, change only this unit")
    p.add_argument(
        "--field",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="set a field such as MPN; an empty value removes it",
    )
    for option, text in (
        ("dnp", "do not populate the part"),
        ("bom", "list the part in the bill of materials"),
        ("board", "give the part a footprint on the board"),
        ("sim", "include the part in simulation"),
        ("pos", "list the part in position files"),
    ):
        p.add_argument(f"--{option}", action=argparse.BooleanOptionalAction, help=text)

    p = command(
        "field",
        _cmd_field,
        "move, hide or show a text of a placed symbol: its reference, its value or another field",
    )
    p.add_argument("reference", metavar="REF")
    p.add_argument("at", nargs="?", metavar="X,Y", help="where the text goes")
    p.add_argument(
        "--name", default="reference", help="reference (default), value, footprint or a field name"
    )
    p.add_argument("--unit", type=int, help="for a multi-unit device, this unit's text")
    visibility = p.add_mutually_exclusive_group()
    visibility.add_argument("--hide", dest="visible", action="store_false", default=None)
    visibility.add_argument("--show", dest="visible", action="store_true")

    p = command("wire", _cmd_wire, "draw wire segments through the given positions")
    p.add_argument("points", nargs="+", metavar="POSITION")

    p = command("label", _cmd_label, "place a net label (local unless --global or --hier)")
    p.add_argument("text", metavar="NET")
    p.add_argument("at", metavar="POSITION", help="on a wire or on a pin")
    kind = p.add_mutually_exclusive_group()
    kind.add_argument("--global", dest="is_global", action="store_true")
    kind.add_argument(
        "--hier", action="store_true", help="pairs with a pin of this sheet's sheet symbol"
    )
    p.add_argument(
        "--spin", choices=sorted(_SPINS), default="right", help="direction the text extends in"
    )
    p.add_argument(
        "--shape", choices=sorted(_SHAPES), help="outline of a global or hierarchical label"
    )

    p = command(
        "junction",
        _marker_command(
            Junction,
            "junction",
            "junctions",
            "get_junctions",
            "junction",
            ": it removes one that it does not need, as on a pin that sits on the middle of a "
            "wire, which is connected without it",
        ),
        "place junction dots",
    )
    p.add_argument("points", nargs="+", metavar="POSITION")

    p = command(
        "nc",
        _marker_command(
            NoConnectMarker, "nc", "no_connects", "get_no_connects", "no-connect marker"
        ),
        "place no-connect markers on pins",
    )
    p.add_argument("points", nargs="+", metavar="POSITION")

    p = command("text", _cmd_text, "place a text note, as plain text or in a text box")
    p.add_argument("text", metavar="TEXT")
    p.add_argument(
        "at",
        metavar="POSITION",
        help="where the text starts: its bottom-left corner or, of a text box, the top-left one",
    )
    box_help = "of this size or, without one, as large as the text needs"
    p.add_argument(
        "--box",
        nargs="?",
        const="",
        metavar="WIDTH,HEIGHT",
        help=f"put the text in a box with a border, {box_help}",
    )

    p = command("edit", _cmd_edit, "move or reword a label, a text note or a text box")
    p.add_argument("target", metavar="ID")
    p.add_argument("--at", metavar="POSITION")
    p.add_argument("--text", help="new net name or new text")
    p.add_argument("--spin", choices=sorted(_SPINS), help="for a label, the way the text extends")
    p.add_argument(
        "--box",
        nargs="?",
        const="",
        metavar="WIDTH,HEIGHT",
        help=f"for a text box, resize it: {box_help}",
    )

    p = command(
        "rm",
        _cmd_rm,
        "delete symbols by reference; wires, labels, junctions, markers, sheets, text and text "
        "boxes by the ID from 'show'",
    )
    p.add_argument("targets", nargs="+", metavar="REF_OR_ID")

    command("sheets", _cmd_sheets, "list the sheets of the design", parent=common)

    sheet = sub.add_parser(
        "sheet", help="add a sub-sheet or a pin on one", description="hierarchical sheets"
    )
    sheet_sub = sheet.add_subparsers(dest="sheet_command", required=True, metavar="COMMAND")

    p = command(
        "add",
        _cmd_sheet_add,
        "draw a sheet symbol for a new sub-sheet; work inside it with --sheet NAME",
        into=sheet_sub,
    )
    p.add_argument("name", metavar="NAME")
    p.add_argument("at", metavar="POSITION", help="top-left corner of the sheet symbol")
    p.add_argument("--size", default="1500,1000", metavar="WIDTH,HEIGHT")
    p.add_argument(
        "--file-name", help="schematic file of the sub-sheet; defaults to NAME.kicad_sch"
    )

    p = command(
        "pin",
        _cmd_sheet_pin,
        "add a pin to a sheet symbol; it connects to the hierarchical label of the same name "
        "inside the sub-sheet",
        into=sheet_sub,
    )
    p.add_argument("sheet_name", metavar="SHEET", help="name of the sheet symbol")
    p.add_argument("name", metavar="PIN")
    p.add_argument("at", metavar="POSITION", help="moved onto the nearest edge of the sheet symbol")
    p.add_argument("--shape", choices=sorted(_SHAPES), default="input")

    p = command("page", _cmd_page, "show or set the page size and the title block")
    p.add_argument("--size", choices=sorted(_PAGE_SIZES, key=natural))
    orientation = p.add_mutually_exclusive_group()
    orientation.add_argument("--portrait", dest="portrait", action="store_true", default=None)
    orientation.add_argument("--landscape", dest="portrait", action="store_false")
    p.add_argument("--title")
    p.add_argument("--rev")
    p.add_argument("--date")
    p.add_argument("--company")

    command("netlist", _cmd_netlist, "export the pin-level connectivity of the whole design")
    p = command("erc", _cmd_erc, "run ERC on the whole design")
    p.add_argument(
        "--severity",
        action="append",
        default=[],
        metavar="CHECK=SEVERITY",
        help="first set how serious a check is, in the project: ignore, warning or error. "
        "CHECK is the type its violations are printed with, e.g. POWERPIN_NOT_DRIVEN=ignore",
    )

    p = command(
        "render",
        _cmd_render,
        "export every sheet as a PNG cropped to its contents and print the file paths",
    )
    p.add_argument(
        "--area",
        nargs=2,
        metavar="X,Y",
        help="plot only the rectangle between these two corners of one sheet (the root, or "
        "the one named with --sheet), enlarged: its longer side comes out up to 8 inches long "
        "at the given dpi",
    )
    p.add_argument("--dpi", type=dpi, default=300)
    p.add_argument(
        "--out", help="output directory; defaults to a directory under the system temp dir"
    )
    p.add_argument(
        "--full-page", action="store_true", help="keep the whole page instead of cropping"
    )

    p = command(
        "find",
        _cmd_find,
        "search the libraries for symbols (or footprints) by name",
        parent=common,
    )
    p.add_argument(
        "query", nargs="+", metavar="KEYWORD", help="all must occur in LIB:NAME, case-insensitively"
    )
    p.add_argument("--footprint", action="store_true", help="search footprints instead of symbols")
    p.add_argument("--limit", type=int, default=20)

    p = command(
        "sym",
        _cmd_sym,
        "show a library symbol's description, default footprint and pins: number, name, type, "
        "connection point relative to the symbol origin (unrotated), and side of the body",
        parent=common,
    )
    p.add_argument("lib_id", metavar="LIB:SYMBOL")

    command("stop", _cmd_stop, "shut down this project's background KiCad server", parent=common)

    p = sub.add_parser(
        "kicad-cli",
        help="run KiCad's own kicad-cli, e.g. to export fabrication files",
        description="Run kicad-cli with the given arguments, wherever KiCad installed it.",
    )
    p.add_argument("arguments", nargs=argparse.REMAINDER)
    p.set_defaults(handler=_cmd_kicad_cli)
    cli_lib.register(sub, common)
    cli_pcb.register(sub, common)
    return parser


if __name__ == "__main__":
    sys.exit(main())
