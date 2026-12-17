# ruff: noqa: E501
"""The sheet context: what this drawing is of, joined in one place from what the harness already measures and reads.

``build`` takes the facts the CAD counted on the part and the sheet (the worker's ``sheet_reqfacts``) and the sections
of the design's intent file, and says which catalog sheet type, processes and features this drawing has, plus the
material and the quantity. What neither the model nor the intent file decides is an open question, never a guess.
The plan (``plan.py``) crosses this context with the rule catalog. Nothing is stored: it is built from the page and the
intent file every time.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass

PROCESS_WORDS: dict[str, str] = {
    "turning": r"tornea|\bturn(?:ed|ing)?\b|\blathe\b|\btorno\b",
    "milling": r"fresa|\bmill(?:ed|ing)?\b",
    "grinding": r"rectific|\bgrind|\bground\b",
    "laser_plasma_water": r"laser|plasma|chorro de agua|water\s?jet|oxicorte",
    "wire_edm": r"(?:cort\w*|erosion\w*|\bedm)\s+(?:por|con|de|a)\s+hilo\b|wire[\s-]*(?:cut|edm)|\bwedm\b",
    "sinker_edm": r"penetracion|sinker|die[\s-]*sink",
    "casting": r"\bfundi|\bcast(?:ing)?\b",
    "hand_tools": r"\bmanual|\ba mano\b|\blima(?:do)?\b|by hand|hand tools?",
    "sheet_metal_bending": r"\bdobl(?:ad(?:o|a|or|ora)s?|ar|ando|ez|eces)\b|\bdobla\b|\bdoblo\b|plega|\bbend|\bbent\b|\bfold",
    "welding": r"solda|\bweld",
    "injection_moulding": r"inyec|injection|mo(?:u)?ld(?:ed|ing)",
    "machining": r"mecaniza|machin|taladr|\bdrill|escaria|\bream|rosca|\btap(?:ped|ping)?\b",
}
"""The words of the process section that name each catalog process (matched on unaccented lower case, blanks collapsed)."""
_FILLER = r"(?:\s+(?!(?:y|e|o|u|and|or|luego|then)\b)[\w-]+)"
_MANUAL_WELD = re.compile(
    rf"(?:solda\w*|\bweld\w*){_FILLER}{{0,3}}?\s+(?:manual\w*|a mano|by hand)\b|\bmanual\s+(?:welding|weld|soldadura)\b"
)
"""A hand weld ("soldadura a mano", "soldadura MIG manual", "manual welding"): welding the shop does with a torch is not hand
work, so these phrases are taken out before the words of ``hand_tools`` are looked for (up to three words may stand between
the weld and "manual"; a conjunction ends the phrase: "soldadura y limado a mano" still names the hand filing)."""
TYPE_WORDS: dict[str, str] = {
    "exploded": r"explosion|explod|despiece",
    "nesting": r"distribucion de (?:corte|las piezas|piezas)|cutting layout|cut layout|nesting (?:layout|drawing|sheet|plan)"
    r"|(?:plano|hoja|dibujo|layout) de (?:nesting|anidado)|^(?:nesting|anidado)$",
    "welded": r"soldad[oa]s?\b|\bweldment|\bwelded\b|\bwelding (?:drawing|sheet)|plano de soldadura",
}
"""The words of the intent file (its type section; the sheet section too for the exploded view) that ask for a SPECIAL sheet
type, on unaccented lower case. Part and assembly have none: they are what the CAD measured, whatever the file says ("pieza
del conjunto 12" is a part), and a part that is cut by nesting ("pieza para nesting") is not a nesting sheet."""
SPECIAL = ("welded", "exploded", "nesting")
NO_PROCESS = ("assembly", "exploded")
"""The sheets of how parts are joined or shown: no process or material of their own to ask for (a nesting layout has both)."""
NO_DIMENSIONS = ("exploded", "nesting")
"""The sheets that dimension no part (an exploded view none at all, a nesting layout only its stock): no datums, relations or fits to ask."""
QUESTION_PREFIX = "plan."
"""The id of an open question of the context starts with it (``plan.process``): the sheet keeps its answer."""
QUESTION_KEYS = ("type", "process", "material", "quantity", "datums", "relations", "fits")
DESIGN_KEYS = ("type", "process", "relations", "fits")
"""The questions whose answer is a design fact (which type of sheet it is, the route the part takes, what the function depends
on, what seats on what): the intent file states them, or the engineer orders them (``by``). The drafter's own word closes none of them."""
MACHINING = frozenset({"turning", "milling", "grinding"})

_FIT_CLASS = re.compile(r"(?<![A-Za-z0-9])(?:[A-HJ-LNP-Z]{1,2}|[a-hj-np-z]{1,2})\d{1,2}(?![A-Za-z0-9])")
_THREAD = re.compile(r"(?<![A-Za-z0-9])M\d{1,3}(?:\s?[x×]\s?\d+(?:[.,]\d+)?)?\b|\brosca\b|\bthread", re.I)
_BEARING = re.compile(r"rodamiento|cojinete|\bbearing", re.I)
_EDGE_FORM = re.compile(r"garganta|salida de rosca|ranura de salida|undercut|relief groove|din\s?509|din\s?76", re.I)
_GEOMETRIC = re.compile(
    r"coaxial|concentr|perpendicular|paralel|parallel|planitud|flatness|circularidad|roundness|cilindricidad|"
    r"cylindricity|salto|runout|run-out|posicion de|true position",
    re.I,
)
_NOTHING = re.compile(r"^\W*(?:no aplica|n/?a|ningun[oa]?|none|not applicable)\b", re.I)


def _plain(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)).lower()


@dataclass(frozen=True)
class Question:
    """Something the sheet depends on that nobody declared: ``step`` is where the work stops for it. ``key`` is the
    section of the intent file that would say it; the answer to the question is recorded under ``id``."""

    step: str
    about: str
    text: str
    key: str = ""

    @property
    def id(self) -> str:
        return f"{QUESTION_PREFIX}{self.key}"


@dataclass(frozen=True)
class SheetContext:
    sheet_type: str
    processes: tuple[str, ...]
    features: tuple[str, ...]
    material: str
    quantity: str
    questions: tuple[Question, ...]

    def open_at(self, step: str) -> tuple[Question, ...]:
        return tuple(q for q in self.questions if q.step == step)


def processes_in(text: str) -> tuple[str, ...]:
    """The catalog processes a process section names, in catalog order; a specific machining process implies machining."""
    plain = " ".join(_plain(text).split())  # one blank between words, however it was typed
    by_hand = _MANUAL_WELD.sub(" ", plain)
    found = {name for name, words in PROCESS_WORDS.items() if re.search(words, by_hand if name == "hand_tools" else plain)}
    if found & MACHINING:
        found.add("machining")
    return tuple(name for name in PROCESS_WORDS if name in found)


_NEGATION = re.compile(
    r"\b(?:sin|no|not|without|ni|nunca|never|ningun[oa]?|innecesari[oa]s?|unnecessary|excluid[oa]s?|excluded?|omit\w*)\b"
    r"|out of scope|fuera de (?:alcance|ambito)|\bn/?a\b"
)
_HEDGE = re.compile(
    r"\b(?:quiza\w*|tal vez|posible\w*|maybe|perhaps|possibl\w*|if needed|si hace falta|si es necesario|si se necesita|"
    r"opcional|optional|a veces|depende|sometimes)\b|\?"
)


def _mention(text: str, words: str) -> str:
    """How ``text`` speaks of the thing ``words`` match: ``yes`` (it asks for it), ``no`` (a denial anywhere in the clause:
    "sin vista explosionada", "no hace falta vista explosionada", "exploded view out of scope"), ``unsure`` (a hedge: "quizá
    una vista explosionada") or ``""`` (not mentioned). A clause is what stands between two stops, commas included."""
    found = ""
    for clause in re.split(r"[.;,\n]", _plain(text)):
        clause = " ".join(clause.split())
        if not re.search(words, clause):
            continue
        if _HEDGE.search(clause):
            state = "unsure"
        elif _NEGATION.search(clause):
            state = "no"
        else:
            return "yes"
        found = "unsure" if "unsure" in (found, state) else state
    return found


def _sheet_type(has: Callable[[str], bool], sections: Mapping[str, str]) -> tuple[str, str]:
    """The type of the sheet and, when it cannot be decided, why (else ``""``). Part against assembly is what the CAD
    measured: the words of the intent file never decide it. Only a special type (welded, exploded, nesting) comes from
    words, and only from words that clearly ask for it (a denial asks for nothing); one from the model counts too (a
    weldment, an exploded view on the sheet, a nesting assembly on a stock format). The type the intent file or the
    engineer's answer names settles what the model shows. Two special types, or a hedge ("maybe an exploded view"), is a
    question, never a guess."""
    said, asked = _said(sections, "type"), _said(sections, "sheet")
    in_type = {name: _mention(said, TYPE_WORDS[name]) for name in SPECIAL}
    if list(in_type.values()).count("yes") == 1:
        return next(name for name in SPECIAL if in_type[name] == "yes"), ""

    def verdict(name: str, model: bool) -> str:
        found = [in_type[name], _mention(asked, TYPE_WORDS[name]) if name == "exploded" else ""]
        return "yes" if model or "yes" in found else "unsure" if "unsure" in found else ""

    state = {
        "welded": verdict("welded", has("weldment")),
        "exploded": verdict("exploded", has("exploded_views")),
        "nesting": verdict("nesting", has("assembly") and has("stock_format")),
    }
    unsure = [name for name in SPECIAL if state[name] == "unsure"]
    special = [name for name in SPECIAL if state[name] == "yes"]
    if unsure:
        return "", f"the intent file leaves open whether this is a {' or '.join(unsure)} sheet: which is it?"
    if len(special) > 1:
        return "", f"the sheet shows more than one special type ({', '.join(special)}): which one is it?"
    if special:
        return special[0], ""
    measured = "assembly" if has("assembly") else "part" if has("part") else ""
    if measured:
        return measured, ""
    return "", "the CAD does not say whether this is a part, a welded part, an assembly, an exploded view or a nesting layout"


def _said(sections: Mapping[str, str], key: str) -> str:
    text = " ".join((sections.get(key) or "").split()).lstrip("-*• ").strip()
    return "" if _NOTHING.match(_plain(text)) else text


def build(facts: Mapping[str, int], sections: Mapping[str, str], title_material: str = "") -> SheetContext:
    """The context of one sheet. ``facts``: the counts of the CAD's review (empty: this CAD reports none); ``sections``:
    the intent file by section key (function, mating, fits, datums, process, material, relations, quantity...);
    ``title_material``: the material the title block already prints.

    The type of sheet: part or assembly is what the CAD measured (``part``, ``assembly``), never the words of the intent file;
    a special type comes from the model (``weldment``: the model, never the symbols drawn on the sheet, which change as the
    drafter works; and, when a CAD reports them, ``exploded_views`` and ``stock_format``: the assembly's outline is a stock
    format) or from words that clearly ask for it in the ``type`` section (an exploded view also in the ``sheet`` section).
    Two special types at once, a hedge, or none to go on, is the question ``plan.type``, never a guess."""

    def has(name: str) -> bool:
        return facts.get(name, 0) > 0

    everything = "\n".join(sections.values())
    questions: list[Question] = []

    sheet_type, undecided = _sheet_type(has, sections)
    process_text = _said(sections, "process")
    found = set(processes_in(process_text))
    if undecided:
        questions.append(Question("purpose", "sheet type", undecided, "type"))
    elif sheet_type == "assembly" and "welding" in found and not any(
        _mention(_said(sections, "type"), words) for words in TYPE_WORDS.values()
    ):
        questions.append(
            Question(
                "purpose",
                "sheet type",
                "the CAD says assembly, but the process section names welding: is this an assembly sheet or a welded one?",
                "type",
            )
        )
    if has("sheet_metal"):
        found.add("sheet_metal_bending")
    if has("weldment") or sheet_type == "welded":
        found.add("welding")
    if has("mould_items"):
        found.add("injection_moulding")
    if not process_text and sheet_type not in NO_PROCESS:
        questions.append(
            Question(
                "purpose",
                "process",
                "the intent file declares no process or route: it sets who reads the sheet, what is delivered and "
                "which rules apply",
                "process",
            )
        )
    elif process_text and not found:
        questions.append(
            Question("purpose", "process", f"the process given names none the harness knows: {process_text!r}", "process")
        )

    material = _said(sections, "material") or title_material.strip()
    if not material and sheet_type not in NO_PROCESS:
        questions.append(Question("purpose", "material", "neither the intent file nor the title block gives the material", "material"))
    quantity = _said(sections, "quantity")
    if not quantity and not has("quantity_on_sheet"):
        questions.append(Question("purpose", "quantity", "neither the intent file nor the sheet gives the quantity", "quantity"))

    turned = has("turned")
    holes = has("holes")
    fits_text = _said(sections, "fits")
    relations = _said(sections, "relations")
    datums = _said(sections, "datums")
    features = {
        "hole": holes,
        "hole_group": has("hole_groups"),
        "circular_pattern": has("circular_patterns"),
        "thread": has("threaded_holes") or has("thread_features") or bool(_THREAD.search(fits_text)),
        "fit": has("fit_holes") or bool(_FIT_CLASS.search(fits_text)),
        "revolution_body": turned,
        "flat_beside_axis": has("flats"),
        "keyway": has("keyways"),
        "chamfer": has("chamfers"),
        "round": has("rounds"),
        "edge_form": bool(_EDGE_FORM.search(_plain(everything))),
        "bearing_seat": bool(_BEARING.search(everything)) and (turned or holes),
        "datum": has("datum_items") or bool(datums),
        "geometric_tolerance": has("gdt_items") or bool(_GEOMETRIC.search(_plain(relations))),
        "functional_relation": bool(relations),
        "weld_joint": has("weldment") or has("weld_items") or sheet_type == "welded",
        "solid_part_in_section": sheet_type in ("assembly", "welded") and has("sections"),
        "parting_line": has("mould_items"),
        "bend": has("sheet_metal"),
        "section": has("sections"),
        "part_in_assembly": sheet_type == "assembly",
    }
    if not datums and (holes or turned or sheet_type != "part") and sheet_type not in NO_DIMENSIONS:
        questions.append(
            Question("references", "datums", "the intent file declares no datums: where the positions are counted from", "datums")
        )
    if not relations and sheet_type not in NO_DIMENSIONS:
        questions.append(
            Question(
                "dimensions",
                "functional relations",
                "the intent file declares no functional relation: which measures the function depends on, and from what",
                "relations",
            )
        )
    if not fits_text and (turned or has("fit_holes")) and sheet_type not in NO_DIMENSIONS:
        questions.append(
            Question("tolerances", "fits", "the intent file declares no fits: which diameters seat or locate another part", "fits")
        )
    return SheetContext(
        sheet_type=sheet_type,
        processes=tuple(name for name in PROCESS_WORDS if name in found),
        features=tuple(name for name, present in features.items() if present),
        material=material,
        quantity=quantity,
        questions=tuple(questions),
    )
