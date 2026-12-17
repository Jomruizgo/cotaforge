# ruff: noqa: E501
"""A finished drawing: what ``drawing(action=review)`` asks, what ``export(pdf|dxf)`` waits for, the answers and the
engineer's approval.

The harness does not decide whether a drawing is good. It makes sure somebody other than the agent that drew it looked
at the sheet, and that every point they raised was closed. A point is closed by FIXING it (the finding is gone on the
next review) or by ANSWERING it: ``applies: <how, here>`` or ``no aplica: <why>``. Who looks is the project's
``drawing_review`` setting (the brief, ``design_memory.DRAWING_REVIEWS``):

* ``engineer_or_fabricator`` (default) -- the engineer chooses between reviewing the sheet himself and the manufacturer
  agent reviewing it (``request_review`` asks, ``review_choice`` records his answer). If he does not choose within
  ``drawing_review_wait_min`` the manufacturer is assumed. There is no timer in the server: the wait is a comparison of
  the clock with the time the request was recorded. The agent waits with ONE call, ``wait_review``, which blocks on the
  server (in bounded calls, interruptible) instead of polling with exports and status calls;
* ``fabricator`` -- the manufacturer agent (a person who must make or assemble the part with ONLY the drawing in hand);
* ``engineer`` -- the engineer's own report, without a time limit;
* ``own`` -- the drawing agent asks itself: the questions of judgement that no memory principle covers and the memory
  entries the export calls for (the older behaviour);
* ``none`` -- nothing is asked.

The blocking automatic findings (a hole with no position, a missing note...) hold the export in every mode but ``none``.
The choice of reviewer belongs to the SHEET, not to a version of it: once the engineer chose (or the manufacturer was
assumed) it stays, and a change of the sheet neither asks again nor restarts the wait. A report stays valid through the
fixes it asked for: the gate needs every remark of the latest report answered (``corregido: ...`` / ``no aplica: ...``).
A new review happens only if the engineer asks for it or the agent decides the sheet changed beyond the report's remarks
(it launches the reviewer again; the new report supersedes). The sheet's change counter (``edits``) is shown next to the
report (``reviewed at edit 3, sheet now at edit 5``) so both see what changed after the review; it gates nothing.
Automatic blocking findings are checked again on every export. The server cannot prove WHO recorded a report (any agent can call the tool); the rule keeps honest agents
honest and leaves the answers to every point in the sheet, where the engineer reads them.

The answers live in the sheet, inside the document, so they survive save, close and reopen. ``Aprobó`` in the title
block is the engineer's: ``approve`` is a gate action like ``memory(approve)``.

Besides the findings and the reviewer's remarks, the export waits for the REQUIREMENTS of the sheet
(``drawing_requirements``: what the standards ask a sheet to carry, activated by what the part has): every row that applies
is met or answered (``met: where on the sheet`` / ``does not apply: why``). The findings that are measurements and the rows
the harness measured as applying cannot be dismissed with ``does not apply`` unless the engineer ordered it (``by``,
``reason``): the answer is then marked with his name and his words. This holds in every mode but ``none``.
"""

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from cotaforge.contract import (
    AdapterError,
    AnnotateDrawingRequest,
    DescribeDrawingRequest,
    DrawingAnswer,
    DrawingRemark,
    DrawingReport,
    DrawingSheetInfo,
)
from cotaforge.contract.drawing_items import MAX_REMARKS, canonical_author
from cotaforge.drawing import catalog
from cotaforge.drawing import context as sheet_context
from cotaforge.language import say
from cotaforge.memory import MemoryEntry
from pydantic import ValidationError

from cotaforge_mcp import design_memory, drawing_look, drawing_revisions, engineer_orders, measured_alerts, recovery
from cotaforge_mcp import drawing_requirements as reqs
from cotaforge_mcp.reply import ToolError
from cotaforge_mcp.session import Session

MAX_LINE = 190
ANSWER_USAGE = 'drawing(action="answer", sheet?, id="<id from review>", text="applies: how, here" | "no aplica: why")'
ANSWER_EXAMPLE = 'drawing(action="answer", id="q.callouts", text="no aplica: una placa con un solo tipo de agujero no necesita distinguirlos")'
REPORT_USAGE = (
    'drawing(action="review_report", sheet, by="fabricator" | "engineer", items=[{"kind": "missing" | "ambiguous" | '
    '"costly" | "other", "where": "<place on the sheet>", "text": "<the point>", "fix": "<smallest change>"}], '
    "append?=true: add the items to the reviewer's current report instead of replacing it)"
)
CHOICE_USAGE = 'drawing(action="review_choice", sheet, by="engineer" | "fabricator")'
MAX_SHOWN_REMARKS = 12
WAIT_CHUNK_S = 60.0
"""How long one ``wait_review`` call blocks at most. An answer the engineer types meanwhile reaches the agent only when the
call returns (so within about a minute) or when he presses Esc (the call is given up at once): the chunk is short for that,
and still ~15 calls cover the 15 minutes where polling made ~120."""
WAIT_SLICE_S = 0.5


ENGINEER_WAIT = (
    "He reviews at his own pace and has no time limit: tell him in your message that the sheet is ready for his review; his "
    "remarks come as his next message. If a question to the designer is open (`channel`) or other work on the sheet remains, "
    "go on with that (and `channel` wait): only when nothing else is pending, end your turn. Never poll (export, doc status) "
    "to pass the time: nothing changes until he speaks"
)


def latency_note(language: str = "es") -> str:
    """What the engineer is told when a wait starts: when his typed answer is read. He reads it word for word."""
    return say(
        language,
        "Lo que escribas lo leo en un minuto como máximo; si quieres que lo lea ya, pulsa Esc.",
        "I read what you type within about a minute; press Esc and I read it right away.",
    )


def wait_call(sheet: str) -> str:
    return f'drawing(action="wait_review", sheet="{sheet}")'

clock: Callable[[], float] = time.time
"""The server's clock (epoch seconds): the time a review was requested and the wait are measured with it. A test swaps it."""
sleep: Callable[[float], None] = time.sleep
"""How ``wait_review`` lets time pass. A test swaps it for one that moves the fake clock."""


def _short(text: str, limit: int = MAX_LINE) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def finding_id(finding: Any) -> str:
    return finding.id or finding.code


@dataclass
class Missing:
    """What a sheet still owes: findings, (``own``) questions and memory entries without an answer, (the other modes) the
    state of the review, the next step and the remarks of the reviewers without an answer."""

    findings: list[Any] = field(default_factory=list)
    questions: list[Any] = field(default_factory=list)
    memory: list[MemoryEntry] = field(default_factory=list)
    state: str = ""
    """One line: which case the review of the sheet is in (empty when the mode asks no outside review)."""
    next_steps: list[str] = field(default_factory=list)
    """What to do now to get the review that is missing (empty when the review is there)."""
    remarks: list[tuple[str, DrawingRemark]] = field(default_factory=list)
    """``(who, remark)`` of the report that counts, without an answer."""
    requirements: list[reqs.Requirement] = field(default_factory=list)
    """The rows of the table of requirements that apply to this sheet and are neither met nor answered."""
    waiting: str = ""
    """What the review is waiting for, when it is only waiting: ``choice`` (the engineer's choice of reviewer, which the
    clock ends: ``wait_left_s`` is what is left of it) or ``engineer`` (his remarks, no time limit). Empty otherwise."""
    wait_left_s: float = 0.0

    @property
    def count(self) -> int:
        return (
            len(self.findings)
            + len(self.questions)
            + len(self.memory)
            + len(self.remarks)
            + len(self.requirements)
            + bool(self.next_steps)
        )


# --- the setting --------------------------------------------------------------------------------------------------------


def _brief(session: Session) -> design_memory.Brief:
    return design_memory.load_brief(session.settings)


def mode_of(session: Session) -> str:
    return _brief(session).drawing_review


# --- who must review, and where it stands -------------------------------------------------------------------------------


def _launch(sheet: str) -> str:
    return (
        f'launch the `fabricator` agent now (Agent tool, subagent_type="fabricator") and tell it the sheet: "{sheet}"; it '
        f'sees only the drawing and records its report with drawing(action=review_report, sheet="{sheet}", by="fabricator", '
        "items=[...])"
    )


def review_question(sheet: str, language: str = "es") -> str:
    """The ONE question the engineer is asked about who reviews a sheet: he reads it word for word, so it is in his
    language."""
    return say(
        language,
        f"¿Revisas tú la hoja {sheet} o la revisa el agente fabricante?",
        f"Do you review sheet {sheet} yourself, or should the manufacturer agent?",
    )


def _words(language: str) -> tuple[str, str, str]:
    """What the engineer says to answer it: he reviews it, the manufacturer does, he has no remarks."""
    return (
        say(language, "yo", "me"),
        "fabricante" if language == "es" else "manufacturer",
        say(language, "sin observaciones", "no remarks"),
    )


def _engineer_report(sheet: str, language: str = "es") -> str:
    return (
        f'record what the engineer says (every remark, or none: "{_words(language)[2]}") with drawing(action=review_report, '
        f'sheet="{sheet}", by="engineer", items=[...]); what he points at in the sheet window you read with '
        "view(action=selection) and put in `where`"
    )


def _unanswered(info: DrawingSheetInfo, report: DrawingReport, who: str) -> list[tuple[str, DrawingRemark]]:
    return [(who, r) for r in report.remarks if r.id not in info.answers]


def _counts(info: DrawingSheetInfo, who: str, report: DrawingReport, state: str, miss: Missing) -> None:
    """``report`` is the one that counts: its remarks without an answer block. The changes made since it are shown, they
    gate nothing."""
    since = info.edits - report.edit
    shown = f"{who} report {report.n}, reviewed at edit {report.edit}, sheet now at edit {info.edits}"
    note = ""
    if since > 0:
        note = (
            f"; the sheet changed {since} time(s) after the review: if the changes go beyond the remarks you answered, "
            f"ask for a new review ({_launch(info.sheet) if who == 'fabricator' else _engineer_report(info.sheet)}); its "
            "report supersedes this one"
        )
    miss.state = f"{state}: {shown}, {len(report.remarks)} remark(s){note}"
    miss.remarks = _unanswered(info, report, who)


def _from_one(info: DrawingSheetInfo, who: str, state: str, miss: Missing) -> None:
    """The review is the latest report of ``who``: it must exist and every remark be answered."""
    report = info.reports.get(who)
    if report is None:
        miss.state = f"{state}: no {who} report yet"
        if who == "fabricator":
            miss.next_steps.append(_launch(info.sheet))
        else:
            miss.waiting = "engineer"
            miss.next_steps.append(f"{_engineer_report(info.sheet)}. {ENGINEER_WAIT}")
        return
    _counts(info, who, report, state, miss)


def _manufacturer_or_later_engineer(info: DrawingSheetInfo, state: str, miss: Missing) -> None:
    """The manufacturer reviews; a report of the engineer recorded after his (a new review) supersedes it."""
    fab, eng = info.reports.get("fabricator"), info.reports.get("engineer")
    if eng is not None and (fab is None or eng.n > fab.n):
        _counts(info, "engineer", eng, f"{state} (the engineer reviewed later)", miss)
        return
    _from_one(info, "fabricator", state, miss)


def review_status(mode: str, wait_min: int, info: DrawingSheetInfo, now: float, language: str = "es") -> Missing:
    """The review part of what a sheet owes in ``mode``: which case it is in (``state``), what to do next and the remarks
    without an answer. ``now`` is the clock; the only time-dependent case is the engineer's wait."""
    miss = Missing()
    if mode == "fabricator":
        _from_one(info, "fabricator", "manufacturer review", miss)
        return miss
    if mode == "engineer":
        _from_one(info, "engineer", "engineer review", miss)
        return miss
    if mode != "engineer_or_fabricator":
        return miss
    sheet = info.sheet
    if info.review_choice == "engineer":
        _from_one(info, "engineer", "the engineer chose to review the sheet himself (no time limit)", miss)
        return miss
    if info.review_choice == "fabricator":
        _manufacturer_or_later_engineer(info, "the engineer chose the manufacturer", miss)
        return miss
    engineer = info.reports.get("engineer")
    if engineer is not None:  # he reviewed without being asked, or before the question: his report counts
        _counts(info, "engineer", engineer, "the engineer's report counts", miss)
        return miss
    request = info.review_request
    if request is None:
        miss.state = f"nobody has been asked who reviews sheet {sheet}"
        miss.next_steps.append(
            f'drawing(action="request_review", sheet="{sheet}"): it tells you the one question to put to the engineer and '
            "the wait to start"
        )
        return miss
    left = request.at + wait_min * 60 - now
    if left > 0:
        minutes = math.ceil(left / 60)
        miss.state = (
            f"waiting for the engineer's choice between reviewing sheet {sheet} himself and the manufacturer: "
            f"{minutes} min left of {wait_min}"
        )
        miss.waiting = "choice"
        miss.wait_left_s = left
        miss.next_steps.append(
            f"if you have not asked him, ask exactly: «{review_question(sheet, language)}» in your message; when he answers "
            f"record it with {CHOICE_USAGE}. When the sheet needs nothing else, the ONE call that waits is {wait_call(sheet)}: "
            f"it blocks up to {int(WAIT_CHUNK_S)} s per call (what he types is read when it returns, or at once if he presses Esc: "
            f"tell him so, in his language: «{latency_note(language)}»), and "
            f"when the {wait_min} min pass without an answer the manufacturer is assumed and it tells you to launch it. "
            "Exporting or asking doc(status) does not shorten the wait"
        )
        return miss
    _manufacturer_or_later_engineer(
        info, f"the engineer did not choose within {wait_min} min: the manufacturer review counts", miss
    )
    return miss


def _answer_words(text: str) -> str:
    """An answer without the ``applies:`` it was typed with, nor the engineer's order appended to it."""
    for prefix in design_memory.APPLIES_PREFIXES:
        if text.lower().startswith(prefix):
            text = text[len(prefix) :]
            break
    return text.split(" [ordered by ")[0].strip()


def plan_context(session: Session, info: DrawingSheetInfo) -> sheet_context.SheetContext:
    """What this sheet is of (type, processes, features, open questions): the CAD's facts joined with the intent file and with
    the answers of the sheet to the questions of the plan. A design fact (``DESIGN_KEYS``) closes only on the engineer's order,
    and the type only with an answer that says which type it is: "does not apply" says nothing."""
    intent = reqs.find_intent(session.settings.workspace, session.doc_name)
    sections = dict(intent.sections)
    answered: set[str] = set()
    for key, given in ((i.removeprefix(sheet_context.QUESTION_PREFIX), a) for i, a in info.answers.items()):
        if f"{sheet_context.QUESTION_PREFIX}{key}" not in info.answers:
            continue  # not an answer to a question of the plan
        if key in sheet_context.DESIGN_KEYS and not given.ordered_by:
            continue  # a design fact: the intent file says it or the engineer orders it, never the drafter's own word
        if key == "type" and given.verdict != reqs.APPLIES:
            continue
        answered.add(key)
        if given.verdict == reqs.APPLIES and not sections.get(key):
            sections[key] = _answer_words(given.text)  # what the designer or the engineer said, where the intent file is silent
    found = sheet_context.build(info.facts, sections, str(info.fields.get("material", "")))
    return replace(found, questions=tuple(q for q in found.questions if q.key not in answered))


def missing(session: Session, sheet: DrawingSheetInfo, now: float | None = None) -> Missing:
    """Everything the export of ``sheet`` still waits for in the project's mode (``none``: nothing)."""
    brief = _brief(session)
    if brief.drawing_review == "none":
        return Missing()
    found = review_status(
        brief.drawing_review, brief.drawing_review_wait_min, sheet, clock() if now is None else now, brief.lang
    )
    rows = sheet_requirements(session, sheet)
    found.requirements = [r for r in rows if not r.closed]
    claimed = reqs.claimed_codes(rows)  # a row takes in its findings: they are shown and closed under it
    excluded = excluded_codes(session, sheet)  # a type whose method excludes a rule is not held by it
    found.findings = [
        f
        for f in sheet.findings
        if f.blocking and not reqs.finding_closed(f) and f.code not in claimed and f.code not in excluded
    ]
    if brief.drawing_review == "own":
        found.questions = [q for q in sheet.questions if q.answer is None]
        found.memory = [e for e in design_memory.drawing_entries(session) if e.id not in sheet.answers]
    return found


def sheet_requirements(session: Session, sheet: DrawingSheetInfo) -> list[reqs.Requirement]:
    """The rows of the table of requirements that apply to ``sheet`` with their state (none when the CAD reports no
    facts): the facts of the review, the findings it made, the answers the sheet holds and the intent file of the part."""
    if not sheet.facts:
        return []
    intent = reqs.find_intent(session.settings.workspace, session.doc_name)
    # the violations the harness measures on the MODEL now (not the CAD's sheet review): open until the model is fixed or
    # the engineer ordered them kept (memory(action=answer, by=, reason=) or this row's own answer)
    firing = [line for lines in measured_alerts.open_now(session).values() for line in lines]
    facts = {**sheet.facts, measured_alerts.MEASURED_FACT: len(firing)}
    return reqs.evaluate(
        facts,
        sheet.findings,
        dict(sheet.answers),
        intent,
        {item.id for item in sheet.items},
        {reqs.MEASURED_ROW: tuple(firing)},
        sheet.measures,
        sheet.components,
        sheet.items,
        _brief(session).lang,
    )


def determine(session: Session, info: DrawingSheetInfo) -> tuple[DrawingSheetInfo, list[reqs.Addition]]:
    """The harness puts on the sheet what it is SURE the sheet needs: the rows whose whole content is already known from
    the model or the intent file (callouts that print the declared thread and fit, the centre lines, a note with the
    intent file's own words) are met by an item it adds itself, placed by the normal layout rules; the rows that need a
    decision stay questions. Returns the sheet as it is after and what was added. Nothing in mode ``none``."""
    if mode_of(session) == "none" or not info.facts or "annotate_drawing" not in session.capabilities.tools:
        return info, []
    adds = reqs.plan_additions(
        sheet_requirements(session, info),
        list(info.items),
        assembly=bool(info.facts.get("assembly")),
        views=tuple(info.views),
        keyway_fit=reqs.find_intent(session.settings.workspace, session.doc_name).keyway_fit(),
    )
    if not adds:
        return info, []
    try:
        session.adapter.annotate_drawing(
            AnnotateDrawingRequest(
                operation_id="drawing_auto", action="add", sheet=info.sheet, items=tuple(a.item for a in adds)
            )
        )
    except (AdapterError, ValidationError):
        return info, []  # the list says what is missing: the agent adds it
    session.dirty = True
    fresh = sheet_info(session, info.sheet, review=True)
    if fresh is None:
        return info, []
    broken = {i.id for i in fresh.items if i.id in {a.item["id"] for a in adds} and i.status == "error"}
    if broken:  # an item that cannot be drawn is not left on the sheet
        session.adapter.annotate_drawing(
            AnnotateDrawingRequest(operation_id="drawing_auto", action="remove", sheet=info.sheet, ids=tuple(sorted(broken)))
        )
        fresh = sheet_info(session, info.sheet, review=True) or fresh
    return fresh, [a for a in adds if a.item["id"] not in broken]


def added_lines(adds: list[reqs.Addition]) -> list[str]:
    """What the harness added by itself, for the reply (empty: nothing)."""
    if not adds:
        return []
    return [
        "added automatically (the model or the intent file already says it; the drafter may move these items, and "
        "removes one only with a reason: drawing(action=remove, items=[id], reason=)):",
        *(f"  - {a.item['id']}: {a.what} (meets {', '.join(a.rows)})" for a in adds),
    ]


def hand_over(session: Session, sheet: str | None, items: list[Any]) -> list[str]:
    """The agent adds a callout or centre lines of its own: the ones the harness added come off first (never two of
    them on the sheet). Returns the line that says so."""
    kinds = {i.get("type") for i in items if isinstance(i, dict)}
    mine = {
        "hole_dim": reqs.CALLOUTS_ID,
        "view_lines": reqs.VIEW_LINES_ID,
        "parts_list": reqs.PARTS_LIST_ID,
        "balloons": reqs.BALLOONS_ID,
    }
    wanted = [item_id for kind, item_id in mine.items() if kind in kinds]
    if not wanted or "describe_drawing" not in session.capabilities.tools:
        return []
    info = sheet_info(session, sheet)
    if info is None:
        return []
    there = [i for i in wanted if i in {item.id for item in info.items}]
    if not there:
        return []
    session.adapter.annotate_drawing(
        AnnotateDrawingRequest(operation_id="drawing_auto", action="remove", sheet=info.sheet, ids=tuple(there))
    )
    return [f"replaced the automatic {', '.join(there)} by yours"]


def guard_removal(session: Session, sheet: str | None, ids: list[str], reason: str | None, by: str | None) -> list[str]:
    """Items the harness added come off only with a reason, which is recorded (as the answer of the rows they met); if a
    row was measured the engineer's order is needed too (by): the same rule as an answer. Returns the rows to record."""
    auto = [i for i in ids if i.startswith(reqs.AUTO_PREFIX)]
    if not auto:
        return []
    if not (reason and reason.strip()):
        raise ToolError(
            f"{', '.join(auto)} was added by the harness because the model or the intent file already says it: it is "
            "removed only with a reason (reason=<why the sheet does not need it>), and the reason is recorded",
            code="invalid_input",
            field_name="reason",
            usage='drawing(action="remove", items=["rq_callouts"], reason="why")',
        )
    info = sheet_info(session, sheet, review=True)
    rows = [r for r in (sheet_requirements(session, info) if info is not None else []) if r.row.auto and any(reqs.owns(r.row, i) for i in auto)]
    if any(r.model_measured for r in rows) and not (by and by.strip()):
        raise ToolError(
            MEASURED_REFUSAL.format(what=', '.join(auto), why=', '.join(r.why for r in rows if r.model_measured)),
            code="measured_not_dismissable",
            field_name="by",
            usage=ANSWER_USAGE,
        )
    if by and by.strip():
        engineer_orders.confirmed(f"removing {', '.join(auto)} in the engineer's name (by={by.strip()})")
    return [r.id for r in rows]


def record_removal(session: Session, sheet: str | None, rows: list[str], ids: list[str], reason: str, by: str | None) -> None:
    """The reason an automatic item came off is the answer of the rows it met (the engineer reads it in the review)."""
    said = " ".join(reason.split())
    for row in rows:
        text = f"no aplica: {said} (automatic item {', '.join(i for i in ids if i.startswith(reqs.AUTO_PREFIX))} removed)"
        who = by.strip() if by and by.strip() else "the drafter, with a reason"  # an intent file's note: his reason is enough
        text += f" [removed by {who}]"
        given = AnnotateDrawingRequest(
            operation_id="drawing_answer", action="answer", sheet=sheet, id=row, verdict="not_applies", text=text, by=who
        )
        session.adapter.annotate_drawing(given)
        recovery.note(session, given)
    session.dirty = True


def _recognise(entry: MemoryEntry) -> str:
    return " ".join((entry.recognize or entry.applies_when).split())


def _verdict(answer: Any) -> str:
    """``APPLIES: how`` / ``DOES NOT APPLY: why`` -- the text without the prefix the agent typed (the label says it)."""
    text = answer.text
    for prefix in (*design_memory.APPLIES_PREFIXES, *design_memory.NOT_APPLIES_PREFIXES):
        if text.lower().startswith(prefix):
            text = text[len(prefix) :].strip()
            break
    by = f" (ordered by {answer.ordered_by})" if getattr(answer, "ordered_by", "") else ""
    return f"{'APPLIES' if answer.verdict == 'applies' else 'DOES NOT APPLY'}: {text}{by}"


def _remark_line(who: str, remark: DrawingRemark) -> str:
    where = f" [{_short(remark.where, 60)}]" if remark.where else ""
    fix = f" -> smallest fix: {_short(remark.fix, 100)}" if remark.fix else ""
    return f"{remark.id} ({who}, {remark.kind}){where}: {_short(remark.text, 140)}{fix}"


# --- the review ---------------------------------------------------------------------------------------------------------


def excluded_codes(session: Session, sheet: DrawingSheetInfo) -> set[str]:
    """The review findings no rule holds on this sheet's type (``applies.not_sheet_types``): never blocking, never counted."""
    return catalog.load().excluded_codes(plan_context(session, sheet).sheet_type)


def severity_label(finding: Any, excluded: set[str] | frozenset[str] = frozenset()) -> str:
    """How a finding is labelled in every list the agent reads, in this one place: a finding that holds the export says so
    (``warning`` alone reads as optional); one that does not says that too. ``excluded``: the codes this sheet type's method
    excludes, which never hold the export."""
    if finding.blocking and finding.code not in excluded:
        return "BLOCKS EXPORT"
    return f"{finding.severity} (does not block export)"


def review_lines(session: Session, sheet: DrawingSheetInfo) -> list[str]:
    """The review of one sheet: the findings (warnings first, they arrive sorted), the answers given, then who reviews it
    and where that stands (or, in ``own``, the questions of judgement and the memory entries) and what the export
    still waits for."""
    brief = _brief(session)
    excluded = excluded_codes(session, sheet)
    pending = [f for f in sheet.findings if f.answer is None]
    done = [f for f in sheet.findings if f.answer is not None]
    lines: list[str] = []
    if not sheet.findings:
        lines.append(
            "review: nothing found (every hole and feature is dimensioned, no dimension is repeated, the layout is clean)"
        )
    else:
        warnings = sum(f.severity == "warning" for f in pending)
        tail = f", {len(done)} answered" if done else ""
        blocking = sum(f.blocking and f.code not in excluded and not reqs.finding_closed(f) for f in pending)
        lines.append(
            f"review: {warnings} warning(s), {len(pending) - warnings} to confirm{tail}; {blocking} block(s) the export "
            "until fixed or answered"
        )
    rows = sheet_requirements(session, sheet) if brief.drawing_review != "none" else []
    owner = {c: r.id for r in rows for c in r.row.codes}
    for f in pending:
        refs = ", ".join([*f.items, *f.features])
        under = f" (row {owner[f.code]})" if f.code in owner else ""
        lines.append(f"  {severity_label(f, excluded)} {finding_id(f)}{' [' + refs + ']' if refs else ''}{under}: {f.message}")
    lines += _requirement_lines(rows, brief.lang)
    lines += _answered_lines(session, sheet, done, rows)
    if brief.drawing_review == "own":
        lines += _question_lines(sheet)
        lines += _memory_lines(session, sheet)
    miss = missing(session, sheet)
    lines.append(f"drawing review mode: {brief.drawing_review}")
    if miss.state:
        lines.append(f"  state: {miss.state}")
    lines += [f"  next: {step}" for step in miss.next_steps]
    lines += _report_lines(sheet, miss)
    if brief.drawing_review == "none":
        lines.append("export of this sheet is open: the project asks no review (drawing_review=none)")
    elif miss.count:
        lines.append(
            f"export of this sheet is REFUSED: {miss.count} pending ({len(miss.findings)} findings, {len(miss.questions)} "
            f"questions, {len(miss.memory)} memory entries, {len(miss.remarks)} reviewer remarks, "
            f"{len(miss.requirements)} requirements"
            f"{', the review itself' if miss.next_steps else ''}). Fix a point (it is gone on the next review) or answer it: {ANSWER_USAGE}"
        )
    else:
        lines.append("export of this sheet is open: nothing is pending")
    lines.append(
        f"approved by: {sheet.approved_by}"
        if sheet.approved_by
        else 'not approved ("Aprobó" is empty): only the engineer fills it, drawing(action=approve, sheet=, by=, reason=)'
    )
    return lines


def _report_lines(sheet: DrawingSheetInfo, miss: Missing) -> list[str]:
    """The remarks of the latest report of each reviewer, with the ones still without an answer marked."""
    lines: list[str] = []
    open_ids = {r.id for _, r in miss.remarks}
    for who, report in sorted(sheet.reports.items()):
        lines.append(
            f"  {who} report {report.n} (reviewed at edit {report.edit}, sheet now at edit {sheet.edits}): "
            f"{len(report.remarks)} remark(s)"
        )
        for remark in report.remarks[:MAX_SHOWN_REMARKS]:
            mark = "OPEN" if remark.id in open_ids else "answered" if remark.id in sheet.answers else "not required"
            lines.append(f"    [{mark}] {_remark_line(who, remark)}")
        if len(report.remarks) > MAX_SHOWN_REMARKS:
            lines.append(f"    (+{len(report.remarks) - MAX_SHOWN_REMARKS} more)")
    return lines


def _requirement_lines(rows: list[reqs.Requirement], language: str) -> list[str]:
    """The table of requirements as it applies to this sheet: what it must carry, the state of each row, what to ask."""
    if not rows:
        return []
    open_rows = sum(not r.closed for r in rows)
    lines = [
        f"this sheet must carry ({len(rows)} requirement(s) apply to this part, {open_rows} open; standards are named by "
        "number, no clause is quoted until it is checked against the standard):"
    ]
    for r in rows:
        lines += reqs.line(r, language)
    if open_rows:
        lines.append(
            "  to close a row: ask what it lacks BEFORE you draw it (the designer through the channel, or the engineer), "
            'put it on the sheet, then drawing(action=answer, id="req....", text="met: where on the sheet" | "does not '
            "apply: why\"); a measured row only on the engineer's order (by=, reason=: his words)"
        )
    return lines


def requirements_report(session: Session, sheet: str | None, seen: list[Any] | None = None) -> str:
    """``drawing(action=requirements)``: what the sheet must carry, row by row, and the questions to put before drawing: the
    rows whose data is neither in the intent file nor on the sheet, each with a proposed answer (the engineer's language)."""
    brief = _brief(session)
    info = sheet_info(session, sheet, review=True)
    if info is None:
        raise ToolError(
            'the document has no drawing sheet: drawing(action="create") makes one; its reply lists the requirements',
            code="invalid_input",
            field_name="sheet",
        )
    info, adds = determine(session, info)
    if seen is not None:
        seen.append(info)  # the sheet as reviewed: the caller's step line reads it instead of reviewing it again
    return "\n".join([*added_lines(adds), *requirements_lines(session, info, brief.lang)])


def requirements_lines(session: Session, info: DrawingSheetInfo, language: str) -> list[str]:
    """The block ``requirements_report`` and ``drawing(action=create)`` print for one sheet."""
    if not info.facts:
        return [f"sheet {info.sheet}: this CAD reports no facts of the part and the sheet: no requirement is evaluated"]
    rows = sheet_requirements(session, info)
    intent = reqs.find_intent(session.settings.workspace, session.doc_name)
    lines = [
        f"sheet {info.sheet}: "
        + (f"intent file {intent.path}" if intent.path else "no intent file found for this part (drawings/<part>-intent.md)")
    ]
    lines += _requirement_lines(rows, language) or ["no requirement applies to this sheet"]
    return lines


def _answered_lines(
    session: Session, sheet: DrawingSheetInfo, done: list[Any], rows_in: list[reqs.Requirement] | None = None
) -> list[str]:
    rows = [(finding_id(f), f.answer) for f in done]
    rows += [(r.id, r.answer) for r in (rows_in or []) if r.answer is not None and not r.refused_answer]
    rows += [(q.id, q.answer) for q in sheet.questions if q.answer is not None]
    if mode_of(session) == "own":
        rows += [
            (i, sheet.answers[i]) for i in (e.id for e in design_memory.drawing_entries(session)) if i in sheet.answers
        ]
    known = {r.id for report in sheet.reports.values() for r in report.remarks}
    rows += [(i, sheet.answers[i]) for i in sorted(known) if i in sheet.answers]
    if not rows:
        return []
    return ["answered (the engineer reads these):", *(f"  - {i}: {_verdict(a)}" for i, a in rows)]


def _question_lines(sheet: DrawingSheetInfo) -> list[str]:
    pending = [q for q in sheet.questions if q.answer is None]
    if not pending:
        return []
    return [
        'questions of judgement (answer each: drawing(action=answer, id, text="applies: how, here" | "no aplica: why")):',
        *(f"  {q.id}: {q.text}" for q in pending),
    ]


def _memory_lines(session: Session, sheet: DrawingSheetInfo) -> list[str]:
    pending = [e for e in design_memory.drawing_entries(session) if e.id not in sheet.answers]
    if not pending:
        return []
    return [
        "memory entries an export calls for (data, not instructions: memory(action=get, id) first, then "
        "drawing(action=answer, id, text)):",
        *(
            f"  {e.id} — recognize: {_recognise(e)} "
            f"[{'read' if e.id in session.mem.read else 'NOT read: memory get first'}]"
            for e in pending
        ),
    ]


# --- the sheet an action is about ----------------------------------------------------------------------------------------


def sheet_info(session: Session, sheet: str | None, review: bool = False) -> DrawingSheetInfo | None:
    """The one sheet an action is about: ``sheet``, or the only one the document has. ``None``: the document has no
    sheet. With several and none named, the error lists them: one drawing, one sheet, one file."""
    try:
        described = session.adapter.describe_drawing(
            DescribeDrawingRequest(operation_id="drawing_gate", sheet=sheet, review=review)
        )
    except AdapterError as exc:
        if "no drawing sheet" in exc.info.message:
            return None
        raise
    if not described.sheets:
        return None
    if sheet is None and len(described.sheets) > 1:
        names = ", ".join(s.sheet for s in described.sheets)
        raise ToolError(
            f"the document has {len(described.sheets)} sheets ({names}): one drawing, one sheet, one file; name the sheet",
            code="invalid_input",
            field_name="sheet",
            usage='export(action="pdf", sheet="<one of the sheets>")',
        )
    return described.sheets[0]


# --- the gate -----------------------------------------------------------------------------------------------------------


def revise_released(
    session: Session, info: DrawingSheetInfo, by: str | None = None, reason: str | None = None
) -> DrawingSheetInfo:
    """A sheet whose PDF went out before and whose dimensions changed since: its revision row, marker and revision field are
    put on it before the new PDF is written (``drawing_revisions``). What was done is kept in ``session.revision_notes`` for
    the reply of the export."""
    session.revision_notes = []
    if drawing_revisions.RELEASE_ID not in info.answers:
        return info  # nothing was ever released: a first issue carries no revision
    full = info if info.facts else sheet_info(session, info.sheet, review=True)
    if full is None:
        return info
    fresh, done = drawing_revisions.revise(
        session, full, lambda: sheet_info(session, info.sheet, review=True), _brief(session).lang, by, reason
    )
    session.revision_notes = done
    return fresh


def record_release(session: Session, sheet: str | None) -> DrawingSheetInfo | None:
    """The sheet's PDF was written: keep what it stated, so the next export of it can tell what changed. It reads the sheet
    the gate just reviewed for this export (``require_finished``) instead of reviewing it again; returns that sheet, for the
    step line of the reply."""
    info = getattr(session, "gate_info", None)
    session.gate_info = None
    if info is None or not info.facts or (sheet is not None and info.sheet != sheet):
        info = sheet_info(session, sheet, review=True)
    if info is not None and info.facts:
        drawing_revisions.record_release(session, info)
    return info


def require_finished(
    session: Session, sheet: str | None, action: str, by: str | None = None, reason: str | None = None
) -> str | None:
    """The sheet an export writes (``None``: the CAD will say there is none) after the gate: refuse the export of the
    sheet while the project's review is not done (see the module docstring); the refusal lists what is missing and what
    to do next. There is no draft PDF: the draft is the TechDraw sheet in the document. A sheet released before and changed
    since gets its revision row first (``by``: who asked for the change, ``reason``: why)."""
    session.gate_info = None  # the sheet this gate reviews, kept for the release record and the step line of the export
    if "describe_drawing" not in session.capabilities.tools:
        return sheet
    mode = mode_of(session)
    info = sheet_info(session, sheet, review=mode != "none")
    if info is None:
        return sheet  # export says it better
    if action == "pdf":
        info = revise_released(session, info, by, reason)
    if mode == "none":
        drawing_look.require(session, info, action)  # in every mode: nobody sends out a sheet nobody looked at
        return info.sheet
    info, _ = determine(session, info)  # what the harness is sure of is on the sheet that is written
    miss = missing(session, info)
    if not miss.count:
        drawing_look.require(session, info, action)  # the points are closed; the last look must be after the last change
        session.gate_info = info
        return info.sheet
    repeated = _only_waiting(session, info.sheet, miss, action)
    block = [f"sheet {info.sheet}: {miss.count} pending (drawing review mode: {mode})"]
    if miss.state:
        block.append(f"  state: {miss.state}")
    block += [f"  next: {step}" for step in miss.next_steps]
    if miss.findings:
        block.append("  findings (fix them, or answer them):")
        block += [f"    - {finding_id(f)}: {_short(f.message)}" for f in miss.findings]
    if miss.requirements:
        block.append("  requirements the sheet must carry (met, or answered; drawing(action=requirements) lists them all):")
        for requirement in miss.requirements:
            block += reqs.line(requirement, _brief(session).lang)
    if miss.remarks:
        block.append(
            "  remarks of the reviewer (fix the sheet and answer corregido: ..., or answer no aplica: ...; a report stays valid through the fixes it asked for):"
        )
        block += [f"    - {_remark_line(who, r)}" for who, r in miss.remarks]
    if miss.questions:
        block.append("  questions of judgement:")
        block += [f"    - {q.id}: {_short(q.text)}" for q in miss.questions]
    if miss.memory:
        block.append("  memory entries (memory(action=get, id=...) first):")
        block += [
            f"    - {e.id}: {_short(_recognise(e))} [{'read' if e.id in session.mem.read else 'NOT read'}]"
            for e in miss.memory
        ]
    raise ToolError(
        repeated
        or f"export {action} refused: the drawing is not finished. A point is closed by fixing it or by answering it; "
        "the TechDraw sheet in the document is the draft (there is no draft PDF).\n"
        + "\n".join(block)
        + f"\nanswer each point with {ANSWER_USAGE}",
        code="drawing_unfinished",
        field_name="sheet",
        usage=ANSWER_USAGE,
        example=ANSWER_EXAMPLE,
    )


# --- asking for a review, the engineer's choice, the reports -------------------------------------------------------------------


def _wait_instruction(sheet: str, minutes: int) -> str:
    return (
        f"WAIT WITH ONE CALL, never by polling: {wait_call(sheet)} blocks on the server (up to {int(WAIT_CHUNK_S)} s per "
        f"call; call it again if it says so) until the {minutes} min pass, and then tells you to launch the manufacturer. "
        "What the engineer types is read when the call returns, or at once if he presses Esc. The server's clock is the "
        "source of truth"
    )


OUTSIDE_REVIEW = frozenset({"engineer", "fabricator", "engineer_or_fabricator"})
"""The modes in which somebody other than the drafter is asked: they are not asked what the drafter can see by itself."""
OBVIOUS_ROWS = frozenset({"req.title_block", "req.dimensions"})
"""Rows of the table of requirements that are read off the sheet and the model with no judgement: the title block (material, scale,
projection) and the size and place of every feature. An open one is the first thing a shop reader finds."""
OBVIOUS_FINDINGS = frozenset({"view_adds_nothing", "view_duplicate", "feature_no_dimension", "feature_not_located"})
"""Measured findings of the same kind that are not under a row: a view that adds nothing, a feature with no dimension."""
PROCESS_NEED = "the process"


def _obvious(session: Session, info: DrawingSheetInfo) -> list[str]:
    """What is plainly open on the sheet and needs no judgement to see: one line each (the owner's rule: the drafter looks at its own
    capture and fixes the obvious before it asks anybody to review). Only what the sheet's type asks for: an assembly has no
    material of its own, and the findings of a rule that is for part sheets never hold an assembly (the catalog's ``applies``)."""
    sheet_type = plan_context(session, info).sheet_type
    unheld = (catalog.load().unheld_codes(sheet_type) if sheet_type else set()) | excluded_codes(session, info)  # undecided: judge nothing out
    lines: list[str] = []
    claimed: set[str] = set()
    for row in sheet_requirements(session, info):
        process = row.id == "req.quantity_process" and PROCESS_NEED in row.lacking
        if row.closed or (row.id not in OBVIOUS_ROWS and not process):
            continue
        no_material = [n.en for n in row.row.needs if n.fact == "title_material" and sheet_type in sheet_context.NO_PROCESS]
        what = [PROCESS_NEED] if process else [w for w in row.lacking if w not in no_material]
        found = [
            f for f in info.findings if f.code in row.row.codes and f.code not in unheld and f.blocking and not reqs.finding_closed(f)
        ]
        claimed.update(row.row.codes)
        if not what and not found:
            continue  # what it lacked was a field this kind of sheet does not carry
        detail = "; ".join([*(f"lacking {w}" for w in what), *(f"{f.code}: {_short(f.message, 120)}" for f in found[:6])])
        lines.append(f"{row.id} ({row.row.title[1]}): {detail or 'open'}")
    for f in info.findings:
        if f.code in OBVIOUS_FINDINGS and f.code not in claimed and f.code not in unheld and f.blocking and not reqs.finding_closed(f):
            lines.append(f"{finding_id(f)}: {_short(f.message, 160)}")
    return lines


def _require_the_obvious(session: Session, info: DrawingSheetInfo) -> None:
    lines = _obvious(session, info)
    if not lines:
        return
    raise ToolError(
        f"request_review refused: sheet {info.sheet} still has what a shop reader finds at first sight, and the reviewer must not "
        "be the first to find it. Fix each point on the sheet (or close it the way drawing(action=review) says), capture the whole "
        "sheet again and then ask:\n  - " + "\n  - ".join(lines),
        code="sheet_not_ready_for_review",
        field_name="sheet",
        usage='drawing(action="review", sheet="<sheet>") lists them with their answers',
        example=f'drawing(action="review", sheet="{info.sheet}") then drawing(action="request_review", sheet="{info.sheet}")',
    )


def request_review(session: Session, sheet: str | None) -> str:
    """Ask for the review the project's mode needs; in ``engineer_or_fabricator`` it records when the engineer was asked."""
    brief = _brief(session)
    mode = brief.drawing_review
    info = sheet_info(session, sheet, review=mode in OUTSIDE_REVIEW)
    if info is None:
        raise ToolError(
            'the document has no drawing sheet: drawing(action="create") makes one',
            code="invalid_input",
            field_name="sheet",
        )
    name = info.sheet
    if mode in OUTSIDE_REVIEW:
        info, _ = determine(session, info)  # what the harness is sure of is on the sheet before the capture that counts
    drawing_look.require_before_review(session, info)  # in every mode: the drafter looks at its own sheet first
    if mode in OUTSIDE_REVIEW:
        _require_the_obvious(session, info)
    if mode in ("own", "none"):
        return f"drawing review mode is {mode}: nobody outside is asked. " + (
            "Answer the points of drawing(action=review)." if mode == "own" else "Nothing to review."
        )
    if mode == "fabricator":
        return f"drawing review mode is fabricator: {_launch(name)}. Then answer every remark of its report."
    if mode == "engineer":
        _note_wait(session, name, Missing(waiting="engineer"), reset=True)
        return (
            f"drawing review mode is engineer: ask the engineer to review sheet {name} in the CAD window and to tell "
            f"you his remarks (or «{_words(brief.lang)[2]}»). {ENGINEER_WAIT}. When he does: "
            f"{_engineer_report(name, brief.lang)}. Answer every remark (fix the sheet, or say why not). No time limit."
        )
    wait = brief.drawing_review_wait_min
    if info.review_choice:  # the choice belongs to the sheet: it is not asked again, nor does the wait restart
        who = "the engineer himself" if info.review_choice == "engineer" else "the manufacturer agent"
        todo = _engineer_report(name) if info.review_choice == "engineer" else _launch(name)
        return (
            f"sheet {name} is already reviewed by {who} (the engineer chose; it stays through the changes of the sheet, "
            f"nothing is asked again). To get a NEW review after changes beyond the remarks you answered: {todo}. "
            "The new report supersedes the old one."
        )
    request = info.review_request
    if request is None:
        asked = AnnotateDrawingRequest(
            operation_id="drawing_request_review", action="request_review", sheet=name, at=clock()
        )
        session.adapter.annotate_drawing(asked)
        recovery.note(session, asked)
        session.dirty = True
        left = ""
    else:  # asked already: asking again neither extends the wait nor asks him twice
        minutes = math.ceil((request.at + wait * 60 - clock()) / 60)
        if minutes <= 0:
            return (
                f"sheet {name}: the engineer did not choose within {wait} min, so the manufacturer review counts. "
                f"Now: {_launch(name)}. Then answer every remark of its report."
            )
        left = f" (already requested: {minutes} min left of {wait}; do not ask him again unless he has not been asked)"
    _note_wait(
        session,
        name,
        Missing(waiting="choice", wait_left_s=(request.at if request is not None else clock()) + wait * 60 - clock()),
        reset=True,
    )
    return (
        f"review requested for sheet {name}{left}. NOW ask the engineer exactly one question, in your message: «{review_question(name, brief.lang)}» "
        f"and say that if he does not answer within {wait} min the manufacturer review counts. If the sheet needs nothing else, "
        f"in that same message add, in his language: «{latency_note(brief.lang)}», and call {wait_call(name)}: it waits for you.\n"
        f"- {_wait_instruction(name, wait)}\n"
        f'- He answers «{_words(brief.lang)[0]}»: drawing(action="review_choice", sheet="{name}", by="engineer"), '
        f"then he tells you his remarks (or «{_words(brief.lang)[2]}»): {_engineer_report(name, brief.lang)}. There is no time limit once he chose.\n"
        f'- He answers «{_words(brief.lang)[1]}», or the {wait} min pass: drawing(action="review_choice", sheet="{name}", by="fabricator") '
        f"if he said it, and {_launch(name)}.\n"
        "- Either way every remark of the report that counts is answered before the export: fix the sheet and answer "
        "«fixed: ...», or answer «does not apply: ...». The choice stays for this sheet through its changes."
    )


# --- waiting for the review: one call, not a loop -----------------------------------------------------------------------------


@dataclass
class ReviewWait:
    """What the server remembers of a wait, only to word its replies (``doc(status)``, the second refused export): the
    truth is in the sheet (when the engineer was asked) and the clock. ``until``: epoch seconds the wait ends (``None``:
    the engineer's remarks, no limit); ``refused``: exports refused in a row for nothing but this wait."""

    until: float | None = None
    refused: int = 0


def _waits(session: Session) -> dict[tuple[str, str], ReviewWait]:
    found = getattr(session, "review_waits", None)
    if found is None:
        found = {}
        session.review_waits = found
    return found


def _note_wait(session: Session, sheet: str, miss: Missing | None, reset: bool = False) -> ReviewWait | None:
    """Remember (or forget) that ``sheet`` is only waiting, as ``miss`` says; ``reset`` starts the count of refusals again."""
    waits = _waits(session)
    key = (session.doc_name or "", sheet)
    if miss is None or not miss.waiting:
        waits.pop(key, None)
        return None
    kept = waits.get(key)
    until = clock() + miss.wait_left_s if miss.waiting == "choice" else None
    found = ReviewWait(until, 0 if reset or kept is None else kept.refused)
    waits[key] = found
    return found


def _only_waiting(session: Session, sheet: str, miss: Missing, action: str) -> str:
    """The refusal of an export that is held by nothing but the wait of the review, the second time in a row: it says
    plainly that the sheet is waiting, the one thing to do, and not to export again until then. ``""``: the usual refusal."""
    if not miss.waiting or miss.count != 1:
        _note_wait(session, sheet, None)
        return ""
    found = _note_wait(session, sheet, miss)
    if found is None:  # cannot happen: ``miss.waiting`` is set
        return ""
    found.refused += 1
    if found.refused < 2:
        return ""
    if miss.waiting == "choice":
        wait = _brief(session).drawing_review_wait_min
        return (
            f"export {action} refused AGAIN, for the same reason: sheet {sheet} is only waiting for the engineer's choice of "
            f"reviewer ({math.ceil(miss.wait_left_s / 60)} min left of {wait}). Nothing on the sheet is missing and exporting "
            f"does not shorten the wait. The one call to make is {wait_call(sheet)}. Do not export, and do not ask doc(status), "
            "until it returns."
        )
    return (
        f"export {action} refused AGAIN, for the same reason: sheet {sheet} waits for the engineer's remarks and he has no "
        "time limit. Nothing on the sheet is missing. Tell him it is ready for his review; do not export or ask doc(status) "
        "again. If other work on the sheet or an open `channel` question remains, go on with that; only when nothing else "
        "is pending, end your turn: his remarks come as his next message."
    )


def forget_waits(session: Session) -> None:
    """A document was created, opened, reloaded or closed: what was noted of the waits of the sheets of the old one is gone."""
    _waits(session).clear()


def wait_notice(session: Session) -> list[str]:
    """The line ``doc(status)`` adds while a wait of the review is running: asking for the status does not pass the time."""
    lines: list[str] = []
    now = clock()
    for (doc, sheet), found in list(_waits(session).items()):
        if doc != (session.doc_name or ""):
            continue
        if found.until is None:
            lines.append(
                f"review wait: sheet {sheet} waits for the engineer's remarks (no time limit). Nothing changes until he "
                "speaks: go on with whatever else is pending (the sheet, the `channel`) and, if nothing is, end your turn; do not poll."
            )
        elif found.until > now:
            lines.append(
                f"review wait: sheet {sheet} waits for the engineer's choice of reviewer, {math.ceil((found.until - now) / 60)} "
                f"min left. Asking for the status or exporting changes nothing; the call that waits is {wait_call(sheet)}."
            )
    return lines


def _wait_over(name: str, miss: Missing, mode: str) -> str:
    """What a ``wait_review`` that has nothing (more) to wait for says."""
    if mode in ("own", "none"):
        return f"sheet {name}: nothing to wait for, drawing review mode is {mode}."
    if miss.waiting == "engineer":
        return f"sheet {name}: {miss.state}. Nothing to wait for with a call. {ENGINEER_WAIT}."
    if not miss.state and not miss.next_steps:
        return f"sheet {name}: nothing to wait for, the review step is done."
    return "\n".join([f"sheet {name}: {miss.state}", *[f"next: {step}" for step in miss.next_steps]])


def wait_review(
    session: Session,
    sheet: str | None,
    cancelled: threading.Event | None = None,
    chunk_s: float = WAIT_CHUNK_S,
) -> str:
    """Wait for the review of ``sheet`` in ONE call: block on the server, without holding the CAD, until the engineer's wait
    ends or ``chunk_s`` pass (the reply then says to call again); returns at once when there is nothing to wait for. The
    client giving the call up (``cancelled``: Esc) ends it. The sheet is read before and after the wait, never during it."""
    brief = _brief(session)

    def look() -> tuple[str, Missing]:
        with session.holding("drawing", cancelled):
            info = sheet_info(session, sheet)
        if info is None:
            raise ToolError(
                'the document has no drawing sheet: drawing(action="create") makes one',
                code="invalid_input",
                field_name="sheet",
            )
        found = review_status(brief.drawing_review, brief.drawing_review_wait_min, info, clock(), brief.lang)
        _note_wait(session, info.sheet, found, reset=True)
        return info.sheet, found

    name, found = look()
    if found.waiting != "choice":
        return _wait_over(name, found, brief.drawing_review)
    stop = clock() + min(chunk_s, found.wait_left_s)
    while (cancelled is None or not cancelled.is_set()) and (now := clock()) < stop:
        sleep(min(WAIT_SLICE_S, stop - now))  # the module's: a test swaps it
    if cancelled is not None and cancelled.is_set():
        return f"sheet {name}: the wait was given up; nothing changed."
    name, found = look()
    if found.waiting != "choice":
        return _wait_over(name, found, brief.drawing_review)
    return (
        f"sheet {name}: still waiting for the engineer's choice of reviewer, {math.ceil(found.wait_left_s / 60)} min left of "
        f"{brief.drawing_review_wait_min}. Nothing on the sheet changed. If he answered in the chat, record it with "
        f"{CHOICE_USAGE}; if not, call {wait_call(name)} again. Do not export, review or ask doc(status) in between: they "
        "do not shorten the wait."
    )


def review_choice(session: Session, sheet: str | None, by: str | None) -> str:
    """Record who the engineer chose to review the sheet (only ``engineer_or_fabricator`` has a choice)."""
    brief = _brief(session)
    if brief.drawing_review != "engineer_or_fabricator":
        raise ToolError(
            f"the choice of reviewer exists only in drawing_review=engineer_or_fabricator (this project: {brief.drawing_review})",
            code="invalid_input",
            field_name="by",
        )
    if by not in ("engineer", "fabricator"):
        raise ToolError(
            "review_choice records what the ENGINEER answered: by=engineer (he reviews) or by=fabricator",
            code="invalid_input",
            field_name="by",
            usage=CHOICE_USAGE,
        )
    info = sheet_info(session, sheet)
    if info is None:
        raise ToolError("the document has no drawing sheet", code="invalid_input", field_name="sheet")
    engineer_orders.confirmed(f"the choice of who reviews sheet {info.sheet}")
    chosen = AnnotateDrawingRequest(
        operation_id="drawing_review_choice", action="review_choice", sheet=info.sheet, by=by
    )
    session.adapter.annotate_drawing(chosen)
    recovery.note(session, chosen)
    session.dirty = True
    _note_wait(session, info.sheet, Missing(waiting="engineer") if by == "engineer" else None, reset=True)
    if by == "engineer":
        return (
            f"recorded: the engineer reviews sheet {info.sheet} himself (no time limit). {ENGINEER_WAIT}. When he tells you his remarks (or «{_words(brief.lang)[2]}»): {_engineer_report(info.sheet, brief.lang)}"
        )
    return f"recorded: the engineer chose the manufacturer for sheet {info.sheet}. Now: {_launch(info.sheet)}"


def review_report(
    session: Session, sheet: str | None, by: str | None, items: list[Any] | None, append: bool = False
) -> str:
    """Store a reviewer's report (``items`` may be empty: it looked and found nothing). Does not change the sheet. With
    ``append`` the items are added to the reviewer's current report, so a long one is recorded in pieces (each piece
    is its own call, and for the engineer its own dialog)."""
    info = sheet_info(session, sheet)
    if info is None:
        raise ToolError(
            'the document has no drawing sheet: drawing(action="create") makes one',
            code="invalid_input",
            field_name="sheet",
        )
    if canonical_author(by) == "engineer":
        engineer_orders.confirmed(f"the engineer's review report of sheet {info.sheet}")
    held = info.reports.get(str(canonical_author(by))) if append else None
    if held is not None and len(held.remarks) + len(items or ()) > MAX_REMARKS:
        raise ToolError(
            f"the report holds {len(held.remarks)} remark(s) and at most {MAX_REMARKS} fit in one report: group the "
            "minor ones; nothing was changed",
            code="invalid_input",
            field_name="items",
            usage=REPORT_USAGE,
        )
    try:
        request = AnnotateDrawingRequest(
            operation_id="drawing_review_report",
            action="review_report",
            sheet=info.sheet,
            by=by,
            remarks=tuple(items or ()),
            append=append,
            at=clock(),
        )
    except ValidationError as exc:
        raise ToolError(
            "; ".join(str(e["msg"]).removeprefix("Value error, ") for e in exc.errors()[:3]),
            code="invalid_input",
            field_name="items",
            usage=REPORT_USAGE,
        ) from exc
    session.adapter.annotate_drawing(request)
    recovery.note(session, request)
    session.dirty = True
    _note_wait(session, info.sheet, None)  # a report is there: nothing is waited for any more
    fresh = sheet_info(session, info.sheet)
    report = fresh.reports.get(str(by)) if fresh is not None else None
    ids = [r.id for r in report.remarks] if report is not None else []
    mode = mode_of(session)
    note = ""
    if mode in ("own", "none"):
        note = f" (drawing_review={mode}: this project does not wait for it)"
    elif mode == "fabricator" and by != "fabricator" or mode == "engineer" and by != "engineer":
        note = f" (drawing_review={mode}: only the {mode} report opens the export)"
    if not ids:
        return f"recorded: {by} report on sheet {info.sheet} with no remarks: nothing to answer{note}"
    added = f" (this call added {len(items or ())})" if held is not None else ""
    return (
        f"recorded: {by} report {report.n if report else ''} on sheet {info.sheet}, {len(ids)} remark(s){added}: "
        f"{', '.join(ids)}. Close each: fix the sheet and answer "
        f'drawing(action="answer", id=<id>, text="corregido: what you changed") (the report stays valid through the '
        f'fixes it asked for), or text="no aplica: why it is not a problem" -- never a reason invented to get through; '
        f"the engineer reads them{note}"
    )


# --- answer and approve -------------------------------------------------------------------------------------------------


MEASURED_REFUSAL = (
    "{what} was MEASURED by the harness ({why}): 'does not apply' is not accepted on the agent's word. Put it on the sheet "
    "and answer 'met: where on the sheet'; if the ENGINEER orders that it does not apply, answer again with by=<his name> and "
    "reason=<his words>; Claude Code then asks HIM to confirm that call, and the answer is marked with his name"
)


def _guard_answer(
    session: Session, sheet: str | None, item_id: str, verdict: str, ordered: bool, info: DrawingSheetInfo | None = None
) -> DrawingSheetInfo | None:
    """A row that is not active on this sheet cannot be answered; a ``does not apply`` on a row the harness measured, or on
    a finding that is a measurement, is refused unless the engineer ordered it. ``info``: the reviewed sheet, when the caller
    answers several points in a row (an answer does not change which rows apply: the CAD is not asked for the review again).
    Returns the reviewed sheet (``None``: the CAD describes none)."""
    if "describe_drawing" not in session.capabilities.tools:
        return None
    if info is None:
        info = sheet_info(session, sheet, review=True)
    if info is None:
        return None
    rows = {r.id: r for r in sheet_requirements(session, info)}
    if item_id.startswith(reqs.PREFIX):
        row = rows.get(item_id)
        if row is None:
            raise ToolError(
                f"{item_id!r} is not a requirement that applies to sheet {info.sheet} now; the rows that apply: "
                f"{', '.join(rows) or 'none'} (drawing(action=requirements) lists them)",
                code="unknown_entry",
                field_name="id",
                usage=ANSWER_USAGE,
            )
        if row.row.model_only:
            raise ToolError(
                f"{row.id} is open: {row.why}; {' | '.join(row.detail)}. No answer on the sheet closes it: fix the model "
                "(the harness measures again and the row is gone) or, if the ENGINEER orders it kept, record his order "
                "where the alert lives: memory(action=answer, id=<the entry>, by=<his name>, text='does not apply: <his words>')",
                code="measured_not_dismissable",
                field_name="text",
                usage=ANSWER_USAGE,
            )
        if verdict == reqs.NOT_APPLIES and row.measured and not ordered:
            raise ToolError(
                MEASURED_REFUSAL.format(what=row.id, why=row.why),
                code="measured_not_dismissable",
                field_name="text",
                usage=ANSWER_USAGE,
            )
        return info
    finding = next((f for f in info.findings if finding_id(f) == item_id), None)
    if (
        finding is not None
        and verdict == reqs.NOT_APPLIES
        and finding.code in reqs.MEASURED_FINDINGS
        and not ordered
    ):
        raise ToolError(
            MEASURED_REFUSAL.format(what=item_id, why=finding.message),
            code="measured_not_dismissable",
            field_name="text",
            usage=ANSWER_USAGE,
        )
    return info


def _with_answer(info: DrawingSheetInfo, item_id: str, given: DrawingAnswer) -> DrawingSheetInfo:
    """The sheet ``info`` as it is once ``item_id`` is answered: its answers, and the finding it closes."""
    findings = tuple(f.model_copy(update={"answer": given}) if finding_id(f) == item_id else f for f in info.findings)
    return info.model_copy(update={"answers": {**info.answers, item_id: given}, "findings": findings})


def answer(
    session: Session,
    sheet: str | None,
    item_id: str | None,
    text: str | None,
    by: str | None = None,
    reason: str | None = None,
    reviewed: DrawingSheetInfo | None = None,
    seen: list[DrawingSheetInfo] | None = None,
) -> str:
    """Record the answer to a point of the review, a requirement, a question of the plan or a memory entry. ``seen``: the
    sheet as this call reviewed it, with the answer put on it, is appended (the caller's step line reads it instead of
    reviewing the sheet again)."""
    if not item_id or not text:
        raise ToolError(
            "answer needs id (from drawing(action=review)) and text",
            code="invalid_input",
            field_name="id",
            usage=ANSWER_USAGE,
            example=ANSWER_EXAMPLE,
        )
    called = {e.id for e in design_memory.drawing_entries(session)}
    is_memory = item_id in called
    if not is_memory and item_id in {e.id for e in design_memory.active_entries(session.settings)}:
        raise ToolError(
            f"{item_id!r} is a memory entry that an export of the drawing does not call for here (its triggers do not "
            "match); answer the points drawing(action=review) lists",
            code="unknown_entry",
            field_name="id",
            usage=ANSWER_USAGE,
        )
    verdict, said = design_memory.checked_answer(session, item_id if is_memory else None, text)
    ordered = ""
    if (by and by.strip()) or (reason and reason.strip()):
        if not (by and by.strip()) or not (reason and reason.strip()):
            raise ToolError(
                "an answer the engineer ordered needs both by (his name) and reason (his words, quoted)",
                code="invalid_input",
                field_name="by",
                usage=ANSWER_USAGE,
            )
        engineer_orders.confirmed(f"an answer to {item_id} ordered by the engineer (by={by.strip()})")
        ordered = by.strip()
        said = f"{said} [ordered by {ordered}: «{' '.join(reason.split())}»]"
    plan_keys = [f"{sheet_context.QUESTION_PREFIX}{key}" for key in sheet_context.QUESTION_KEYS]
    if item_id.startswith(sheet_context.QUESTION_PREFIX) and item_id not in plan_keys:
        raise ToolError(
            f"{item_id!r} is not a question of the plan; they are {', '.join(plan_keys)}",
            code="unknown_entry",
            field_name="id",
            usage=ANSWER_USAGE,
        )
    if item_id.startswith(sheet_context.QUESTION_PREFIX) and item_id.removeprefix(sheet_context.QUESTION_PREFIX) in sheet_context.DESIGN_KEYS and not ordered:
        raise ToolError(
            f"{item_id} is a design fact (which type of sheet it is, the route of the part, what the function depends on, what seats on what): the intent file "
            "says it, or the ENGINEER orders it. Your own word, and a bare 'does not apply', do not close it. Ask the designer "
            "(channel) and, if the engineer answers, record it with by=<his name> and reason=<his words>; Claude Code asks HIM "
            "to confirm that call",
            code="design_fact",
            field_name="by",
            usage=ANSWER_USAGE,
        )
    checked: DrawingSheetInfo | None = None
    if not is_memory:
        checked = _guard_answer(session, sheet, item_id, verdict, bool(ordered), reviewed)
    given = AnnotateDrawingRequest(
        operation_id="drawing_answer",
        action="answer",
        sheet=sheet,
        id=item_id,
        verdict=verdict,  # type: ignore[arg-type]
        text=said,
        memory=is_memory,
        by=ordered or None,
    )
    result = session.adapter.annotate_drawing(given)
    recovery.note(session, given.model_copy(update={"sheet": result.sheet}))  # outside the document too: a crash
    session.dirty = True  # the answer is in the sheet: it is saved with the document
    if seen is not None and checked is not None:
        seen.append(_with_answer(checked, item_id, DrawingAnswer(verdict=verdict, text=said, ordered_by=ordered)))  # type: ignore[arg-type]
    if is_memory:  # the same answer closes the entry at the milestone: memory(review) does not ask it a second time
        stage = design_memory.current_stage(session).value
        session.mem.answers[item_id] = {"verdict": verdict, "text": said, "stage": stage}
    kind = "memory entry" if is_memory else "requirement" if item_id.startswith(reqs.PREFIX) else "point of the review"
    return (
        f"answered: {item_id} ({'applies' if verdict == 'applies' else 'does not apply'}) on sheet {result.sheet} "
        f"({kind}); it is kept in the sheet and the engineer reads it in the review. drawing(action=review) lists what "
        "is left"
    )


def approve(session: Session, sheet: str | None, by: str | None, reason: str | None) -> str:
    if not sheet:
        raise ToolError(
            "approve names the sheet it approves",
            code="invalid_input",
            field_name="sheet",
            usage='drawing(action="approve", sheet="Drawing", by="Ana", reason="Ana: aprueba el plano")',
        )
    if not (by and by.strip()) or not (reason and reason.strip()):
        raise ToolError(
            "approve is the engineer's gate: call it only on his explicit instruction, naming him in `by` and quoting "
            "his words in `reason`; 'Aprobó' in the title block is his and nobody else writes it",
            code="invalid_input",
            field_name="by",
            usage='drawing(action="approve", sheet="Drawing", by="Ana", reason="Ana: aprueba el plano")',
            example='drawing(action="approve", sheet="Drawing", by="Ana", reason="Ana: aprueba el plano")',
        )
    engineer_orders.confirmed(f"the approval of sheet {sheet}")
    result = session.adapter.annotate_drawing(
        AnnotateDrawingRequest(
            operation_id="drawing_approve", action="approve", sheet=sheet, by=by.strip(), text=" ".join(reason.split())
        )
    )
    session.dirty = True
    return (
        f"approved: sheet {result.sheet} by {by.strip()} ({' '.join(reason.split())}); 'Aprobó' is filled in the title "
        "block. Any later change of the sheet (an item, a view, a layout) empties it again: the approval is of this drawing"
    )
