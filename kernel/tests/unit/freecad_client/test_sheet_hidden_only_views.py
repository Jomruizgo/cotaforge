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


POCKET_EDGES = review.FeatureInfo("feature:3", "cut", "pocket", ["face:fillet", "face:back"], ["edge:top"])
"""The pocket as the page can tell it apart: it made the edge that runs from (0, 0, 8) to (100, 0, 8)."""


def at(ctx: sc.Context, *points: tuple[float, float, float]) -> list[list[tuple[float, float]]]:
    """The page points of model points seen in the top view: each one an end of a hand dimension."""
    return [[ctx.views["top"].project(p)] for p in points]


def undimensioned(hand: dict[str, int], dims: list[dict[str, object]] | None = None) -> list[str]:
    ctx = context(OUTLINE, [], {})
    ctx.extras["hand_marks"] = hand
    ctx.extras["hand_dims"] = [{**d, "ends": at(ctx, *d["ends"])} for d in dims or []]  # type: ignore[misc,arg-type]
    return [f.code for f in review._feature_dimensions(data_of(ctx, [POCKET_EDGES]))]


OVERALL = [  # the plate's length and width by hand: its corners, none of them a point of the pocket
    {"view": "top", "type": "DistanceX", "ends": [(0.0, 60.0, 8.0), (100.0, 60.0, 8.0)]},
    {"view": "top", "type": "DistanceY", "ends": [(100.0, 60.0, 8.0), (100.0, 10.0, 8.0)]},
]
SIZE = {"view": "top", "type": "DistanceX", "ends": [(0.0, 0.0, 8.0), (100.0, 0.0, 8.0)]}
PLACE = {"view": "top", "type": "DistanceY", "ends": [(0.0, 0.0, 8.0), (0.0, 60.0, 8.0)]}  # from the pocket to the far edge


def test_a_pocket_nobody_dimensioned_is_asked_for_its_dimensions() -> None:
    assert undimensioned({}) == ["feature_no_dimension"]


def test_the_overall_dimensions_and_the_balloons_of_the_engineer_do_not_cover_a_pocket_he_left_bare() -> None:
    """The failure of the first version: any two dimensions in a view that looked at the pocket let every pocket pass."""
    assert undimensioned({"top": 5}, OVERALL) == ["feature_no_dimension"]
    assert undimensioned({"top": 9}) == ["feature_no_dimension"]  # a count of marks (balloons too) says nothing


def test_a_dimension_of_his_that_stands_on_the_pocket_is_its_size_and_one_that_starts_from_it_is_its_place() -> None:
    assert undimensioned({}, [SIZE]) == ["feature_not_located"]
    print("PLACEONLY", undimensioned({}, [PLACE]))
    assert undimensioned({}, [SIZE, PLACE]) == []
    assert undimensioned({}, [SIZE, *OVERALL]) == ["feature_not_located"]  # the overall ones add nothing


def test_a_hand_dimension_in_a_view_that_does_not_hold_the_pocket_points_does_not_cover_it() -> None:
    far = {"view": "top", "type": "DistanceX", "ends": [(0.0, 0.0, 8.0), (100.0, 0.0, 8.0)]}
    ctx = context(OUTLINE, [], {})
    ctx.extras["hand_dims"] = [{**far, "view": "front", "ends": at(ctx, *far["ends"])}]  # type: ignore[arg-type]
    assert [f.code for f in review._feature_dimensions(data_of(ctx, [POCKET_EDGES]))] == ["feature_no_dimension"]


class FacesGeometry(PlateGeometry):
    """The plate, with the outline of the pocket floor (an edge a fillet consumed is not in the part any more, its face is)."""

    def face_outline(self, face_id: str, centre: sc.Vec3, xdir: sc.Vec3, direction: sc.Vec3) -> list[list[sc.Point]]:
        if face_id != "face:back":
            raise sc.ItemError(f"{face_id} has no outline")
        return [[(-16.0, -12.0), (16.0, -12.0), (16.0, 12.0), (-16.0, 12.0)]]  # in the frame of the top view: centre at the origin


def test_a_pocket_whose_edges_a_fillet_consumed_is_found_by_the_outline_of_its_faces() -> None:
    bare = review.FeatureInfo("feature:3", "cut", "pocket", ["face:back"], ["edge:gone"])
    ctx = context(OUTLINE, [], {})
    ctx.geometry = FacesGeometry()
    corner = ctx.views["top"]
    on_pocket = {"view": "top", "type": "DistanceX", "ends": [[(corner.x - 16.0, corner.y - 12.0)], [(corner.x + 16.0, corner.y - 12.0)]]}
    on_plate = {"view": "top", "type": "DistanceX", "ends": [[(corner.x - 50.0, corner.y - 30.0)], [(corner.x + 50.0, corner.y - 30.0)]]}
    ctx.extras["hand_dims"] = [on_plate]
    assert [f.code for f in review._feature_dimensions(data_of(ctx, [bare]))] == ["feature_no_dimension"]
    ctx.extras["hand_dims"] = [on_pocket]
    assert [f.code for f in review._feature_dimensions(data_of(ctx, [bare]))] == ["feature_not_located"]  # a size, no place yet
