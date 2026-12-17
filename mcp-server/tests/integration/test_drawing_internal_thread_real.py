# ruff: noqa: E501
"""The thread of a tapped hole in a section is TechDraw's own cosmetic edges, on the REAL FreeCAD (Windows, VISIBLE).

ISO 6410, internal thread cut lengthwise: the bore wall is the minor diameter (the cut itself, thick), the major diameter is a thin
line the thread's length, and a thread that stops short of the bottom of its bore is ended by a thick line from the wall to the
major diameter, hatching up to the wall. Every line of it is a cosmetic edge of the section view. A line the engineer deletes stays
deleted.

A 19 mm plate of AISI 1045 with a chamfered perimeter and its process declared: two blind M8 tapped holes (thread 12 mm of 16 mm drilled)
and one M10 through, all on one line, and a section through them.

Set ``COTAFORGE_TEST_SHOTS`` to a folder to keep the images of the sheets.
"""

import base64
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.integration.conftest import Cad, finish_drawing, running_server
from tests.integration.test_drawing_threads_real import (
    CONTINUOUS,
    THICK_MM,
    THIN_MM,
    TOLERANCE_MM,
    length,
    lines,
    snapshot,
)

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the visible FreeCAD window is exercised on Windows")

XY = {"kind": "plane", "name": "XY"}
THICKNESS_MM = 19.0  # 3/4"
M8_THREAD_MM = 12.0
M8_DRILL_MM = 16.0
WALL_TO_MAJOR_MM = (8.0 - 6.8) / 2


async def tapped_plate(cad: Cad) -> None:
    await cad.ok("doc", action="new", name="placa_roscada")
    await cad.ok("doc", action="set_material", material="AISI 1045")
    await cad.ok("doc", action="set_route", route=["fresado", "taladrado", "roscado"])
    outline = [{"kind": "rect", "name": "plate", "center": [0, 0], "width": 120, "height": 60, "chamfer_mm": 1}]
    await cad.ok("op", name="sketch", id="outline", params={"on": XY, "entities": outline})
    await cad.ok("op", name="extrude", id="base", params={"sketch": "outline", "depth_mm": THICKNESS_MM})
    face = {"kind": "face", "from_op": "base", "select": {"normal": [0, 0, 1]}}
    for i, x in enumerate((-40, 0), start=1):
        m8 = {"standard": "iso_tapped", "size": "M8", "diameter_mm": 6.8, "end_condition": "blind", "depth_mm": M8_DRILL_MM, "thread_depth_mm": M8_THREAD_MM}
        await cad.ok("op", name="hole", id=f"m8_{i}", params={"face": face, "at": [x, 0, THICKNESS_MM], **m8})
    m10 = {"standard": "iso_tapped", "size": "M10", "diameter_mm": 8.5, "end_condition": "through_all"}
    await cad.ok("op", name="hole", id="m10", params={"face": face, "at": [40, 0, THICKNESS_MM], **m10})
    await cad.ok("doc", action="save", path="placa_roscada.FCStd")
    await cad.ok("drawing", action="create", template="A3", angle="first", title="Placa roscada", views=["top", "front"])
    await cad.ok("drawing", action="add", items=[{"type": "hole_dim", "all": True}, {"type": "view_lines"}, {"type": "overall"}])
    await cad.ok("drawing", action="add", items=[{"type": "section", "id": "secT", "holes": "all", "view": "top"}])


def section_edges(snap: dict[str, Any]) -> list[dict[str, Any]]:
    standard = ("View_top", "View_front", "View_right", "View_iso")
    return [e for v in snap["views"].values() if v["label"] not in standard for e in v["edges"]]


def kinds(edges: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(thin lines along a bore, thick end lines across a wall) of the section."""
    ls = lines(edges)
    thin = [e for e in ls if abs(e["weight"] - THIN_MM) <= TOLERANCE_MM and e["style"] == 1 and abs(e["geo"][1] - e["geo"][3]) <= TOLERANCE_MM]
    ends = [e for e in ls if abs(e["weight"] - THICK_MM) <= TOLERANCE_MM and e["style"] == 1 and abs(e["geo"][2] - e["geo"][4]) <= TOLERANCE_MM and length(e) < 3.0]
    return thin, ends


@pytest.mark.expected_findings("dimension_gap", "view_adds_nothing", "native_unread", "hole_not_located", "sheet_underused", "line_deleted_by_hand")
async def test_a_tapped_hole_in_a_section_has_its_major_lines_and_its_thread_end_as_native_edges(workspace: Path, tmp_path: Path) -> None:
    out = Path(os.environ.get("COTAFORGE_TEST_SHOTS") or tmp_path / "shots")
    out.mkdir(parents=True, exist_ok=True)
    async with running_server(workspace, visible=True) as (cad, _):
        await tapped_plate(cad)
        snap = await snapshot(cad, workspace)
        section = section_edges(snap)
        print("SECTION", json.dumps([(e["geo"], e["weight"], e["style"], e["number"]) for e in section]))
        thin, ends = kinds(section)
        m8 = [e for e in thin if abs(length(e) - M8_THREAD_MM) <= TOLERANCE_MM]
        assert len(m8) == 4, thin  # two blind holes: a thin line at the major diameter on each side of each axis, as long as the thread
        m10 = [e for e in thin if abs(length(e) - THICKNESS_MM) <= TOLERANCE_MM]
        assert len(m10) == 2, thin  # the through hole: the whole plate thickness, nothing to end it
        assert len(ends) == 4, ends  # one thick end line on each side of each blind hole; none on the through hole
        assert all(abs(length(e) - WALL_TO_MAJOR_MM) <= TOLERANCE_MM for e in ends), ends  # wall (minor) to major diameter, not across the bore
        assert all(e["number"] == CONTINUOUS for e in (*m8, *m10, *ends))
        # each end line stands on the end of the thin lines of its hole
        thin_ends = {round(y, 2) for e in m8 for y in (e["geo"][2], e["geo"][4])}
        assert {round(e["geo"][2], 2) for e in ends} <= thin_ends
        shot = await cad("drawing", action="capture")
        assert shot.images, shot.text
        (out / "th2_section_0.png").write_bytes(base64.b64decode(shot.images[0].data))

        # the engineer deletes one end line; the sheet does not draw it again
        code = """
import FreeCAD as App
doc = App.ActiveDocument
done = False
for v in doc.Objects:
    if done or not hasattr(v, "CosmeticEdges") or v.Label in ("View_top", "View_front", "View_right", "View_iso"):
        continue
    for e in list(v.CosmeticEdges):
        if done:
            continue
        try:
            wide_end = dict(e.Format).get("weight") == 0.35 and abs(e.Start.y - e.End.y) < 1e-6 and abs(e.Start.x - e.End.x) < 3
        except Exception:
            continue
        if wide_end:
            v.removeCosmeticEdge(str(e.Tag))
            done = True
doc.recompute()
print("DELETED" if done else "NOTHING")
"""
        reply = await cad("run_native", code=code, intent="the engineer deletes one thread end line of the section")
        assert not reply.is_error and "DELETED" in reply.text, reply.text
        by_hand = kinds(section_edges(await snapshot(cad, workspace)))
        assert len(by_hand[1]) == 3 and len(by_hand[0]) == len(thin), by_hand
        await cad.ok("drawing", action="add", items=[{"type": "note", "id": "th2_note", "text": "Sin rebabas"}])
        assert kinds(section_edges(await snapshot(cad, workspace))) == by_hand  # an item added later makes nothing of the sheet again
        review = await cad.ok("drawing", action="review")
        print("REVIEW", review)
        assert "thread_no_representation" not in review, review
        assert kinds(section_edges(await snapshot(cad, workspace))) == by_hand  # nor does the review
        shot = await cad("drawing", action="capture")
        (out / "th2_section_1_deleted_by_hand.png").write_bytes(base64.b64decode(shot.images[0].data))
        await finish_drawing(cad)
        pdf = workspace / "tapped_plate.pdf"
        await cad.ok("export", action="pdf", path=str(pdf))
        (out / "th2_tapped_plate.pdf").write_bytes(pdf.read_bytes())
        assert kinds(section_edges(await snapshot(cad, workspace))) == by_hand  # nor does the export
