# ruff: noqa: E501
"""The drafter looks at its own sheet before somebody else reviews it (owner's rule, 2026-12-16): ``request_review`` waits for a
whole-sheet capture taken after the last change, and in the modes that ask somebody outside it also waits until the obvious is
fixed (the title block, the size and place of every feature, a view that adds nothing)."""

import pytest
from cotaforge.contract import DrawingFinding

from cotaforge_mcp.config import Settings
from tests.conftest import Caller, DrawingFake
from tests.unit.test_drawing_finished import drawing_session
from tests.unit.test_drawing_requirements import PLATE

POCKET = DrawingFinding(
    code="feature_no_dimension",
    severity="warning",
    message="Rasgo feature:3 (pocket) sin cota: ni tamaño ni posición.",
    id="feature_no_dimension:feature:3",
    features=("feature:3",),
)
NOTHING = DrawingFinding(
    code="view_adds_nothing",
    severity="warning",
    message="La vista right solo tiene líneas ocultas que el corte A-A ya muestra.",
    id="view_adds_nothing:right",
)
STYLE = DrawingFinding(code="dimension_side", severity="info", message="x", id="dimension_side:d1", blocking=False)
ALL_ROWS_MET = {**PLATE, "surface_texture_on_sheet": 1, "quantity_on_sheet": 1, "process_on_sheet": 1}


def session(settings: Settings, mode: str, facts: dict[str, int] | None = None) -> tuple[Caller, DrawingFake]:
    fake = DrawingFake()
    fake.facts = facts or {}
    call, fake = drawing_session(settings, adapter=fake, mode=mode)
    call.looks = False
    return call, fake


@pytest.mark.parametrize("mode", ["own", "engineer", "fabricator", "engineer_or_fabricator"])
def test_request_review_is_refused_until_the_sheet_is_captured_and_accepted_after(
    settings: Settings, mode: str
) -> None:
    call, fake = session(settings, mode)
    text = call.err("drawing", action="request_review")
    assert "error: sheet_not_looked_at" in text and "request_review refused" in text
    assert "capture the whole sheet" in text and "fix what is obvious" in text and "then ask again" in text
    assert fake.annotated == [] and 'drawing(action="capture", sheet="Drawing")' in text
    call.ok("drawing", action="capture")
    assert "refused" not in call.ok("drawing", action="request_review")


def test_a_change_after_the_capture_makes_the_look_old_for_the_review_too(settings: Settings) -> None:
    call, _ = session(settings, "engineer_or_fabricator")
    call.ok("drawing", action="capture")
    call.ok("drawing", action="add", items=[{"type": "note", "text": "Sin rebabas"}])
    assert "the last capture was at edit 0 and the sheet is now at edit 1" in call.err(
        "drawing", action="request_review"
    )
    call.ok("drawing", action="capture")
    call.ok("drawing", action="request_review")


def test_a_capture_of_a_region_is_no_look_for_the_review(settings: Settings) -> None:
    call, _ = session(settings, "fabricator")
    call.ok("drawing", action="capture", region=[0, 0, 100, 100])
    assert "has not captured it" in call.err("drawing", action="request_review")


def test_an_undimensioned_feature_holds_the_request_and_names_it_and_the_fix_releases_it(settings: Settings) -> None:
    call, fake = session(settings, "engineer_or_fabricator")
    fake.findings = (POCKET, STYLE)
    call.ok("drawing", action="capture")
    text = call.err("drawing", action="request_review")
    assert "error: sheet_not_ready_for_review" in text and "the reviewer must not be the first to find it" in text
    assert "feature_no_dimension:feature:3" in text and "pocket" in text and "dimension_side" not in text
    assert fake.annotated == []
    fake.findings = (STYLE,)  # dimensioned: the finding is gone on the next review
    call.ok("drawing", action="capture")
    assert "review requested" in call.ok("drawing", action="request_review")


def test_a_view_that_adds_nothing_holds_the_request(settings: Settings) -> None:
    call, fake = session(settings, "fabricator")
    fake.findings = (NOTHING,)
    call.ok("drawing", action="capture")
    assert "view_adds_nothing:right" in call.err("drawing", action="request_review")


def test_an_empty_title_block_holds_the_request(settings: Settings) -> None:
    call, _ = session(settings, "engineer", {**ALL_ROWS_MET, "title_material": 0})
    call.ok("drawing", action="capture")
    text = call.err("drawing", action="request_review")
    assert "req.title_block" in text and "lacking the material in the title block" in text
    call2, _ = session(settings, "engineer", ALL_ROWS_MET)
    call2.ok("drawing", action="capture")
    call2.ok("drawing", action="request_review")


def test_a_process_the_sheet_does_not_say_holds_the_request_and_the_quantity_alone_does_not(settings: Settings) -> None:
    call, _ = session(settings, "fabricator", {**ALL_ROWS_MET, "process_on_sheet": 0})
    call.ok("drawing", action="capture")
    assert "lacking the process" in call.err("drawing", action="request_review")
    only_quantity, _ = session(settings, "fabricator", {**ALL_ROWS_MET, "quantity_on_sheet": 0})
    only_quantity.ok("drawing", action="capture")
    assert "refused" not in only_quantity.ok(
        "drawing", action="request_review"
    )  # the quantity is asked of the designer, it is not on sight


def test_the_own_mode_asks_nobody_so_the_obvious_does_not_hold_it(settings: Settings) -> None:
    call, fake = session(settings, "own")
    fake.findings = (POCKET,)
    call.ok("drawing", action="capture")
    assert "nobody outside is asked" in call.ok("drawing", action="request_review")


def test_an_assembly_sheet_with_no_material_is_not_held_by_the_title_block_and_a_part_sheet_still_is(settings: Settings) -> None:
    """An assembly has no material of its own (the catalog asks none of it: ``NO_PROCESS``): the material field is a part's."""
    facts = {**ALL_ROWS_MET, "title_material": 0}
    part, _ = session(settings, "engineer", facts)
    part.ok("drawing", action="capture")
    assert "lacking the material in the title block" in part.err("drawing", action="request_review")
    assembly, _ = session(settings, "engineer", {**facts, "assembly": 1, "part": 0})
    assembly.ok("drawing", action="capture")
    assert "refused" not in assembly.ok("drawing", action="request_review")
    no_scale, _ = session(settings, "engineer", {**facts, "assembly": 1, "part": 0, "title_scale": 0})
    no_scale.ok("drawing", action="capture")
    text = no_scale.err("drawing", action="request_review")  # the rest of the title block is still asked of an assembly
    assert "lacking the scale" in text and "the material in the title block" not in text


def test_a_feature_finding_does_not_hold_an_assembly_sheet(settings: Settings) -> None:
    call, fake = session(settings, "fabricator", {**ALL_ROWS_MET, "assembly": 1, "part": 0})
    fake.findings = (POCKET,)  # the rule that asks it is for part sheets (``applies.sheet_types``)
    call.ok("drawing", action="capture")
    assert "refused" not in call.ok("drawing", action="request_review")
