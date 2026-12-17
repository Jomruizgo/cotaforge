# ruff: noqa: E501
"""A view that shows only its outline and hidden lines that a section of the sheet already cuts adds nothing (``view_adds_nothing``),
and a feature the engineer dimensioned by hand on the page is not asked for a dimension again (no FreeCAD)."""

import sys
from pathlib import Path

WORKER_DIR = Path(__file__).resolve().parents[3] / "src" / "cotaforge" / "adapters" / "freecad" / "worker"
if str(WORKER_DIR) not in sys.path:
    sys.path.append(str(WORKER_DIR))

import sheet_context as sc  # noqa: E402
import sheet_model as model  # noqa: E402
import sheet_review as review  # noqa: E402
import sheet_viewchecks as viewchecks  # noqa: E402

from .test_sheet_items import PlateGeometry  # noqa: E402

BOX = (100.0, 150.0, 200.0, 170.0)
OUTLINE = [
    model.Line(100, 150, 200, 150, model.CONTOUR),
    model.Line(100, 170, 200, 170, model.CONTOUR),
    model.Line(100, 150, 100, 170, model.CONTOUR),
    model.Line(200, 150, 200, 170, model.CONTOUR),
    model.Line(100, 151, 200, 151, model.CONTOUR),  # the line of a 1 mm chamfer: still the outline
]
HIDDEN_LINES = [model.Line(120, 155, 180, 155, model.HIDDEN), model.Line(120, 165, 180, 165, model.HIDDEN)]
POCKET = review.FeatureInfo("feature:3", "cut", "pocket", ["face:fillet", "face:back"])
CUT_THROUGH = {"A-A": ((0.0, 30.0, 0.0), (0.0, 1.0, 0.0))}  # y = 30: the faces of the pocket lie at y = 0 and y = 60
CUT_BESIDE = {"A-A": ((0.0, 80.0, 0.0), (0.0, 1.0, 0.0))}


def context(
    ink: list[model.Entity], hidden: list[model.Entity], planes: dict[str, tuple[tuple[float, ...], tuple[float, ...]]]
) -> sc.Context:
    view = sc.ViewInfo("front", 150.0, 160.0, 1.0, (0, -1, 0), (1, 0, 0), (50, 30, 4), BOX)
    top = sc.ViewInfo("top", 150.0, 220.0, 1.0, (0, 0, -1), (1, 0, 0), (50, 30, 4), (100.0, 190.0, 200.0, 250.0))
    sheet = model.Sheet(420.0, 297.0)
    sheet.extend(hidden)
    ctx = sc.Context(
        sheet=sheet,
        views={"front": view, "top": top},
        holes=[],
        geometry=PlateGeometry(),
        area=(25.0, 80.0, 405.0, 282.0),
    )
    ctx.extras["view_ink"] = ink
    ctx.extras["section_planes"] = planes
    ctx.extras["main_scale"] = 1.0
    return ctx


def data_of(ctx: sc.Context, features: list[review.FeatureInfo] | None = None) -> review.ReviewInput:
    return review.ReviewInput([], {}, ctx, ctx.sheet, features or [])


def found(ctx: sc.Context, features: list[review.FeatureInfo] | None = None) -> list[review.Finding]:
    return viewchecks._hidden_only_views(data_of(ctx, features))


def test_an_outline_with_hidden_lines_next_to_a_section_that_cuts_the_pocket_adds_nothing() -> None:
    result = found(context(OUTLINE, HIDDEN_LINES, CUT_THROUGH), [POCKET])
    assert [(f.code, f.items, f.key) for f in result] == [("view_adds_nothing", ("front",), "front")]
    assert "A-A" in result[0].message and "líneas ocultas" in result[0].message


def test_a_section_that_does_not_cut_the_pocket_leaves_the_view_its_job() -> None:
    assert found(context(OUTLINE, HIDDEN_LINES, CUT_BESIDE), [POCKET]) == []


def test_a_view_with_a_visible_line_inside_is_not_hidden_lines_only() -> None:
    step = [*OUTLINE, model.Line(130, 150, 130, 170, model.CONTOUR)]  # a shoulder seen from the side
    assert found(context(step, HIDDEN_LINES, CUT_THROUGH), [POCKET]) == []


def test_a_view_without_hidden_lines_or_a_sheet_without_section_is_left_alone() -> None:
    assert found(context(OUTLINE, [], CUT_THROUGH), [POCKET]) == []
    assert found(context(OUTLINE, HIDDEN_LINES, {}), [POCKET]) == []


def test_a_part_with_nothing_to_cut_is_not_covered() -> None:
    assert found(context(OUTLINE, HIDDEN_LINES, CUT_THROUGH), []) == []


# --- a feature the engineer dimensioned by hand -------------------------------------------------------------------------------


def undimensioned(hand: dict[str, int]) -> list[str]:
    ctx = context(OUTLINE, [], {})
    ctx.extras["hand_marks"] = hand
    return [f.code for f in review._feature_dimensions(data_of(ctx, [POCKET]))]


def test_a_pocket_nobody_dimensioned_is_asked_for_its_dimensions() -> None:
    assert undimensioned({}) == ["feature_no_dimension"]


def test_two_dimensions_of_his_own_in_the_view_that_looks_at_the_pocket_cover_it() -> None:
    assert undimensioned({"top": 2}) == []  # the top view looks along the axis of the rounded corner
    assert undimensioned({"top": 1}) == ["feature_no_dimension"]  # one is a size or a place, not both
    assert undimensioned({"front": 3}) == ["feature_no_dimension"]  # in a view that does not see the pocket from above
