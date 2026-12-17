# ruff: noqa: E501
"""The drafter looks at its own capture before the review is asked (owner's rule, 2026-12-16), on the REAL FreeCAD.

The part is a plate that meets the 3D quality bar: declared material (a plate of 3/4 in, which is sold as 19 mm), a declared
process, a chamfer on the perimeter and a milled pocket with rounded corners. The trigger was a sheet with an undimensioned pocket,
an empty material field in the title block and two views of hidden lines only that a section already showed: ``request_review`` is
refused until the whole sheet was captured after its last change and, while somebody else would review it, until those are fixed.

Set ``COTAFORGE_TEST_SHOTS`` to a folder to keep the captures (PNG) and the transcript.
"""

import base64
import os
import sys
from pathlib import Path

import pytest

from tests.integration.bench_parts import DESIGN_ANSWERS, XY, design_review
from tests.integration.conftest import Cad, running_server

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the visible FreeCAD window is exercised on Windows")

DESIGN_ANSWERS["pocket_plate"] = {
    "design-precision-the-assembly-guarantees": "applies: the plate is made whole by milling; nothing is joined or bent afterwards.",
    "drawing-thread-designation": "does not apply: the plate has no threaded hole.",
}
SECTION = {"type": "section", "id": "secA", "at": [0, 0, 10], "normal": [0, 1, 0], "view": "top", "letter": "A"}
NOTES = [
    {"type": "note", "text": "Proceso: fresado CNC. Cantidad: 1 pieza."},
    {"type": "note", "text": "Radios interiores del bolsillo R4."},
]
POCKET_DIMS = [
    {
        "type": "dim",
        "id": "pk_w",
        "kind": "distance",
        "from": {"at": [-20, 0, 15]},
        "to": {"at": [20, 0, 15]},
        "along": "x",
        "view": "top",
    },
    {
        "type": "dim",
        "id": "pk_h",
        "kind": "distance",
        "from": {"at": [0, -12, 15]},
        "to": {"at": [0, 12, 15]},
        "along": "y",
        "view": "top",
    },
    {
        "type": "dim",
        "id": "pk_x",
        "kind": "distance",
        "from": {"at": [-50, 0, 10]},
        "to": {"at": [-20, 0, 15]},
        "along": "x",
        "view": "top",
    },
    {
        "type": "dim",
        "id": "pk_y",
        "kind": "distance",
        "from": {"at": [0, -30, 10]},
        "to": {"at": [0, -12, 15]},
        "along": "y",
        "view": "top",
    },
]
SECTION_DIMS = [
    {
        "type": "dim",
        "id": "depth",
        "kind": "distance",
        "from": {"at": [0, 0, 11]},
        "to": {"at": [30, 0, 19]},
        "along": "z",
        "view": "A-A",
    },
]
THICKNESS_DIMS = [  # the thickness is in the end views too: they carry a dimension, so only their hidden lines are the question
    {
        "type": "dim",
        "id": "th_front",
        "kind": "distance",
        "from": {"at": [45, 0, 0]},
        "to": {"at": [45, 0, 19]},
        "along": "z",
        "view": "front",
    },
    {
        "type": "dim",
        "id": "th_right",
        "kind": "distance",
        "from": {"at": [0, 25, 0]},
        "to": {"at": [0, 25, 19]},
        "along": "z",
        "view": "right",
    },
]


async def build_plate(cad: Cad, material: str | None = "Acero AISI 1045, placa de 3/4 in (19 mm)") -> None:
    """100 x 60 x 19 plate: 1 mm chamfer on the perimeter, a 40 x 24 pocket 8 mm deep with corners of radius 4, milled."""
    await cad.ok("memory", action="brief", sector="precision-machining")
    await cad.ok("doc", action="new", name="pocket_plate")
    if material:
        await cad.ok("doc", action="set_material", material=material)
    await cad.ok("doc", action="set_route", route=["fresado"])
    rect = [{"kind": "rect", "name": "plate", "center": [0, 0], "width": 100, "height": 60}]
    await cad.ok("op", name="sketch", id="outline", params={"on": XY, "entities": rect})
    await cad.ok("op", name="extrude", id="plate", params={"sketch": "outline", "depth_mm": 19})
    edges = {"kind": "edges", "from_op": "plate", "where": {"convex": True}}
    await cad.ok("op", name="chamfer", id="edge_break", params={"edges": [edges], "distance1_mm": 1})
    top = {"kind": "face", "from_op": "edge_break", "select": {"normal": [0, 0, 1]}}
    pocket = [{"kind": "rect", "name": "pk", "center": [0, 0], "width": 40, "height": 24}]
    await cad.ok("op", name="sketch", id="pocket_sk", params={"on": top, "entities": pocket})
    await cad.ok("op", name="cut", id="pocket", params={"sketch": "pocket_sk", "depth_mm": 8})
    corners = {"kind": "edges", "from_op": "pocket", "where": {"parallel_to": "z", "convex": False}}
    await cad.ok("op", name="fillet", id="pocket_r", params={"edges": [corners], "radius_mm": 4})
    await design_review(cad, "pocket_plate")


async def shot(cad: Cad, folder: Path, name: str) -> None:
    reply = await cad("drawing", action="capture")
    assert not reply.is_error, reply.text
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(base64.b64decode(reply.images[0].data))


def folder_of(tmp_path: Path) -> Path:
    return Path(os.environ.get("COTAFORGE_TEST_SHOTS") or tmp_path / "shots")


async def test_request_review_waits_for_the_capture_and_for_the_pocket_to_be_dimensioned(
    workspace: Path, tmp_path: Path
) -> None:
    out = folder_of(tmp_path)
    async with running_server(workspace, visible=True) as (cad, _):
        await build_plate(cad)
        await cad.ok(
            "drawing",
            action="create",
            title="Placa con bolsillo",
            template="A3",
            language="es",
            views=["top", "front", "iso"],
            scale="1:1",
        )
        await cad.ok("drawing", action="add", items=NOTES)
        cad.looks = False  # this test is about the look itself
        before = await cad.err("drawing", action="request_review")
        assert "sheet_not_looked_at" in before and "this session has not captured it" in before
        await cad.ok("drawing", action="capture")
        undimensioned = await cad.err("drawing", action="request_review")
        print("UNDIMENSIONED", undimensioned)
        assert (
            "sheet_not_ready_for_review" in undimensioned
            and "pocket" in undimensioned
            and "feature_no_dimension" in undimensioned
        )
        review = await cad.ok("drawing", action="review")
        assert "BLOCKS EXPORT feature_no_dimension" in review and "(pocket)" in review
        await shot(cad, out, "pocket_undimensioned.png")

        await cad.ok("drawing", action="add", items=POCKET_DIMS)
        stale = await cad.err("drawing", action="request_review")  # the sheet changed after the capture
        assert "sheet_not_looked_at" in stale and "the last capture was at edit" in stale
        await shot(cad, out, "pocket_dimensioned.png")
        accepted = await cad.ok("drawing", action="request_review")
        print("ACCEPTED", accepted)
        assert "review requested" in accepted
        cad.built = False  # a partial sheet: the notes of the finished drawing are not this test's business


async def test_an_empty_material_field_holds_the_request(workspace: Path, tmp_path: Path) -> None:
    async with running_server(workspace, visible=True) as (cad, _):
        await build_plate(cad, material=None)
        await cad.ok(
            "drawing",
            action="create",
            title="Placa sin material",
            template="A3",
            language="es",
            views=["top", "front", "iso"],
            scale="1:1",
        )
        await cad.ok("drawing", action="add", items=[*NOTES, *POCKET_DIMS])
        cad.looks = False
        await cad.ok("drawing", action="capture")
        refused = await cad.err("drawing", action="request_review")
        print("NO MATERIAL", refused)
        assert (
            "sheet_not_ready_for_review" in refused
            and "req.title_block" in refused
            and "material in the title block" in refused
        )
        await cad.ok("doc", action="set_material", material="Acero AISI 1045, placa de 3/4 in (19 mm)")
        await cad.ok("drawing", action="capture")
        again = await cad.ok("drawing", action="request_review")
        assert "review requested" in again
        cad.built = False


async def test_views_of_hidden_lines_that_a_section_shows_are_blocked_until_dropped(
    workspace: Path, tmp_path: Path
) -> None:
    out = folder_of(tmp_path)
    async with running_server(workspace, visible=True) as (cad, _):
        await build_plate(cad)
        await cad.ok(
            "drawing",
            action="create",
            title="Placa con corte",
            template="A3",
            language="es",
            views=["top", "front", "right", "iso"],
            scale="1:1",
        )
        added = await cad.ok(
            "drawing",
            action="add",
            items=[
                *NOTES,
                *POCKET_DIMS,
                SECTION,
                *SECTION_DIMS,
                *THICKNESS_DIMS,
                {"type": "view_lines", "id": "vl", "hidden": True},
            ],
        )
        assert "refused" not in added, added
        cad.looks = False
        await cad.ok("drawing", action="capture")
        await shot(cad, out, "hidden_only_views.png")
        review = await cad.ok("drawing", action="review")
        print("HIDDEN ONLY", review)
        assert "BLOCKS EXPORT view_adds_nothing:front" in review and "BLOCKS EXPORT view_adds_nothing:right" in review
        refused = await cad.err("drawing", action="request_review")
        assert "view_adds_nothing:front" in refused and "view_adds_nothing:right" in refused
        await cad.ok("drawing", action="remove", items=["th_front", "th_right"])  # their dimensions go to the section
        await cad.ok("drawing", action="remove_view", views=["right"])
        await cad.ok("drawing", action="remove_view", views=["front"])
        after = await cad.ok("drawing", action="review")
        assert "view_adds_nothing" not in after
        await cad.ok("drawing", action="capture")
        assert "review requested" in await cad.ok("drawing", action="request_review")
        cad.built = False


# the engineer at the sheet, with TechDraw's own dimension object: a distance between two vertices of the top view, picked by where
# they are in the view (the plate is 100 x 60 with a 1 mm chamfer on the perimeter; the pocket is 40 x 24 with corners of radius 4)
HAND_DIMENSION = """
import FreeCAD as App, TechDraw, json
doc = App.ActiveDocument
view = next(v for v in doc.Objects if v.TypeId == "TechDraw::DrawProjGroupItem" and v.Type == "Top")
found = []
index = 0
while index < 400:
    try:
        v = view.getVertexByIndex(index)
    except Exception:
        break
    found.append((index, float(v.X), float(v.Y)))
    index += 1
def near(x, y):
    return min(found, key=lambda f: (f[1] - x) ** 2 + (f[2] - y) ** 2)
def dimension(kind, a, b):
    d = doc.addObject("TechDraw::DrawViewDimension", "HandDim")
    d.Type = kind
    d.MeasureType = "Projected"
    d.References2D = [(view, "Vertex%d" % near(*a)[0]), (view, "Vertex%d" % near(*b)[0])]
    next(o for o in doc.Objects if o.TypeId == "TechDraw::DrawPage").addView(d)
    doc.recompute()
    return d.Name
made = []
for spec in __SPECS__:
    made.append(dimension(spec[0], spec[1], spec[2]))
print("HAND " + json.dumps({"made": made, "vertices": len(found)}))
"""
OVERALL_HAND = [["DistanceX", [-50, 30], [50, 30]], ["DistanceY", [50, -30], [50, 30]]]
POCKET_HAND = [  # its size (two corners of its floor) and its place (a corner of the plate to a corner of the pocket), in both directions
    ["DistanceX", [-16, -12], [16, -12]],
    ["DistanceY", [-16, -12], [-16, 12]],
    ["DistanceX", [-50, -30], [-16, -12]],
    ["DistanceY", [-50, -30], [-16, -12]],
]


async def hand(cad: Cad, specs: list[list[object]]) -> None:
    reply = await cad("run_native", code=HAND_DIMENSION.replace("__SPECS__", repr(specs)), intent="dimension the sheet by hand")
    assert not reply.is_error and "HAND " in reply.text, reply.text


async def test_overall_dimensions_by_hand_do_not_cover_a_bare_pocket_and_one_on_the_pocket_does(
    workspace: Path, tmp_path: Path
) -> None:
    async with running_server(workspace, visible=True) as (cad, _):
        await build_plate(cad)
        await cad.ok(
            "drawing",
            action="create",
            title="Placa con cotas a mano",
            template="A3",
            language="es",
            views=["top", "front", "iso"],
            scale="1:1",
        )
        await cad.ok("drawing", action="add", items=NOTES)
        cad.looks = False
        await hand(cad, OVERALL_HAND)  # the plate's length and width, by hand: not one point of the pocket
        await cad.ok("drawing", action="capture")
        bare = await cad.err("drawing", action="request_review")
        print("OVERALL BY HAND", bare)
        assert "feature_no_dimension" in bare and "pocket" in bare
        await hand(cad, POCKET_HAND)  # the pocket's width and the distance between two of its edges, by hand
        await cad.ok("drawing", action="capture")
        review = await cad.ok("drawing", action="review")
        print("POCKET BY HAND", review)
        assert "BLOCKS EXPORT feature_no_dimension" not in review and "BLOCKS EXPORT feature_not_located" not in review
        assert "review requested" in await cad.ok("drawing", action="request_review")
        cad.built = False
