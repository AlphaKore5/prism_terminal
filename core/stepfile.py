"""
Prism — /step: measure a 3D CAD model the way /gerber measures a PCB job
─────────────────────────────────────────────────────────────────────────
A customer sends a .STEP file of the product — a sheet-metal enclosure, a
plastic part — and the fab's estimator opens it in CAD and reads the
numbers off by hand: overall size, each part's size, wall thickness, every
hole. This module does that reading offline, on this machine, with the
same rules as the Gerber add-on:

  · No AI ever sees the STEP file. The customer's design is their product;
    only the measured numbers leave this module.
  · Everything shown is measured from the real geometry (OpenCascade, via
    the cadquery package) — never guessed, never generated.
  · Two decimal places everywhere a figure is shown or written.

What comes out, per part and for the assembly:

  · the formed (as-modelled) size L x W x H — NOTE: for bent sheet metal
    this is the finished part, not the unfolded flat sheet; the report
    says so, because a fab drawing often quotes the flat size;
  · a wall/sheet thickness ESTIMATE (2V/A — exact for a plain sheet, a
    little under for a part full of holes; the report calls it an
    estimate);
  · every hole, grouped by diameter with a count of distinct positions
    (a slot's two rounded ends count as two positions);
  · volume, surface area, and weight at common material densities —
    CRC steel for metal moulding, ABS/PP/PC/Nylon for plastic.

Deliverables written beside the terminal output, every one of them named
after the customer's own file — for Assem1.STEP:

  · Assem1 - dimensions.xlsx           — one row per part in the drawing's
                                         own style ("101.00 x 93.00 x 71.00
                                         mm — 1 nos") plus a hole table,
                                         readable by the estimator's Excel;
  · Assem1 - drawing sheet.png         — everything: every part's flat
                                         pattern (or formed 3-view) and
                                         isometric, one page, drawn
                                         straight to PNG (Pillow — no
                                         browser, no intermediate HTML or
                                         SVG file);
  · Assem1 - <part> - flat pattern.png — one per part that has a flat
                                         pattern, that part alone, full
                                         page, no isometric column — the
                                         image a person actually cuts from.

The name is the whole point of the prefix: an estimator keeps ten jobs'
sheets in one folder, and "dimensions.xlsx" ten times over is ten files
nobody can tell apart. See names() and output_dir() — where the files go
is the caller's choice (the GUI asks the person), the default is a folder
per model under ~/Desktop/Prism Step.
"""
from __future__ import annotations

from . import skills as _SK

import csv
import datetime as _dt
import math as _math
import os
import re
import sys
from dataclasses import dataclass, field
from urllib.parse import quote as _quote

try:
    import cadquery as _cq
    import numpy as _np
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepTools import BRepTools, BRepTools_WireExplorer
    from OCP.BRep import BRep_Tool
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPCAFControl import STEPCAFControl_Reader
    from OCP.TCollection import (TCollection_AsciiString,
                                 TCollection_ExtendedString)
    from OCP.TDataStd import TDataStd_Name
    from OCP.TDF import TDF_Label, TDF_LabelSequence
    from OCP.TDocStd import TDocStd_Document
    from OCP.TopoDS import TopoDS
    from OCP.XCAFDoc import XCAFDoc_DocumentTool
    HAVE_CAD = True
except Exception:                                   # pragma: no cover
    HAVE_CAD = False

try:
    import openpyxl
    HAVE_XLSX = True
except Exception:                                   # pragma: no cover
    HAVE_XLSX = False

try:
    from PIL import Image as _PILImage, ImageDraw as _PILImageDraw
    from PIL import ImageFont as _PILImageFont
    HAVE_PIL = True
except Exception:                                   # pragma: no cover
    HAVE_PIL = False


class StepError(Exception):
    """A sentence for the user, not a stack trace."""


MODES = ("metal", "plastic")

# g/cm3. The estimator multiplies volume by one of these anyway; doing it
# here saves the calculator without pretending to know the exact alloy.
_DENSITY = {
    "metal": [("CRC steel", 7.85), ("aluminium", 2.70), ("SS 304", 8.00)],
    "plastic": [("ABS", 1.04), ("PP", 0.91), ("PC", 1.20), ("Nylon 6", 1.14)],
}

# The materials a person can pick for the weight (Settings > Measuring
# options), g/cm3. _DENSITY above stays the short "what it would weigh in
# the usual ones" list a sheet shows when nobody picked; a pick replaces it
# with that one material, named, everywhere a weight or material is printed.
MATERIALS = {
    "metal": [("CRC steel", 7.85), ("HR steel", 7.85), ("GI sheet", 7.85),
              ("SS 304", 8.00), ("SS 316", 8.00), ("aluminium", 2.70),
              ("copper", 8.96), ("brass", 8.50)],
    "plastic": [("ABS", 1.04), ("PP", 0.91), ("PC", 1.20), ("Nylon 6", 1.14)],
}


def material_for(mode: str, material: str = "", density: float = 0.0) -> dict | None:
    """The one material a person chose, or None for "not chosen".

    A typed density wins (0.5-25 g/cm3, anything else is a typo and is
    ignored); a named material from MATERIALS brings its own density; an
    unknown name with no density is not a choice."""
    try:
        d = float(density or 0)
    except (TypeError, ValueError):
        d = 0.0
    name = (material or "").strip()
    if 0.5 <= d <= 25:
        return {"name": name or "custom", "density_g_cm3": round(d, 3)}
    for n, dens in MATERIALS.get(mode, []):
        if n.lower() == name.lower():
            return {"name": n, "density_g_cm3": dens}
    return None


# The bend-allowance K-factor: how far into the sheet's thickness the
# neutral (unstretched) bend line sits, as a fraction of thickness from the
# inside face. 0.33-0.44 covers most sheet steel/aluminium at ordinary
# bend radii; 0.4133 is the IPC/general-purpose middle of that band, used
# only when the customer's own shop has not said otherwise -- every drawing
# states which one was used, so a default is never mistaken for a
# confirmed shop value.
_DEFAULT_K_FACTOR = 0.4133

_EXTS = (".step", ".stp")

# Where a model's files go when nobody has said otherwise. The GUI asks the
# person and passes their answer as `root` to output_dir(); the terminal
# reads cfg["step_out_dir"] and falls back to this.
# expanduser("~") then join, not expanduser("~/Desktop"): the latter keeps the
# forward slash on Windows (C:\\Users\\x/Desktop), which is a different string
# from the normalised path output_dir() hands back — the one red test on the
# Windows CI lane for the STEP round.
DEFAULT_OUT_ROOT = os.path.join(os.path.expanduser("~"), "Desktop", "Prism Step")


def available() -> tuple[bool, str]:
    if not HAVE_CAD:
        return False, ("The STEP add-on needs the cadquery package "
                       "(pip install cadquery).")
    return True, ""


# ── where the files go, and what they are called ────────────────────────────

def stem_of(path_or_name: str) -> str:
    """The customer's own file name without its extension, made safe to use
    as part of a file name: 'Assem1.STEP' -> 'Assem1', '~/x/housing v2.stp'
    -> 'housing v2'. Case and spaces are kept — this is the name the person
    knows the job by, and 'assem1' is not what they called it."""
    base = os.path.splitext(os.path.basename(path_or_name or ""))[0]
    illegal = '<>:"/\\|?*'          # reserved on Windows; harmless elsewhere
    clean = "".join(c for c in base.strip() if c not in illegal and c.isprintable())
    clean = " ".join(clean.split())[:60].strip(" .")
    return clean or "model"


def _stem(report: dict) -> str:
    return report.get("stem") or stem_of(report.get("file", ""))


def names(report_or_stem) -> dict[str, str]:
    """Every deliverable's file name, each carrying the model's own name.

    One place, so the terminal, the GUI and the review page all agree on
    what a file is called and none of them writes a bare "dimensions.xlsx"
    again. Readable words with ' - ' between them, the same shape as the
    Artifacts folder's names (core.config._artifact_stem)."""
    stem = (report_or_stem if isinstance(report_or_stem, str)
            else _stem(report_or_stem))
    return {
        "xlsx":       f"{stem} - dimensions.xlsx",
        "png":        f"{stem} - drawing sheet.png",
        "dxf":        f"{stem} - drawing sheet.dxf",
        "review":     f"{stem} - change review.html",
        "modified":   f"{stem} - modified.step",
        "xlsx_after": f"{stem} - dimensions after change.xlsx",
        "png_after":  f"{stem} - drawing sheet after change.png",
        "after_dir":  f"{stem} - after change",
        "conversation": f"{stem} - conversation.json",
    }


def modified_name(report_or_stem) -> str:
    """The modified file's REAL name, stamped with when it was built.

    names()['modified'] is a fixed, un-stamped base — the same literal
    string on every Edit of the same model, in a FRESH numbered sibling
    folder each time (output_dir()). That left the file itself with no
    way to tell one build from another once it left its folder, or once
    two builds' folders sat side by side: both held a file named
    identically "<stem> - modified.step". This is what the worker that
    actually writes the file asks for instead — never names() itself,
    which is called more than once per build (the pre-build confirm
    message, the actual write) and would stamp a different moment each
    time if it carried the clock itself."""
    stem = (report_or_stem if isinstance(report_or_stem, str)
            else _stem(report_or_stem))
    return f"{stem} - modified {_dt.datetime.now():%Y-%m-%d %H%M%S}.step"


def flat_image_name(stem: str, part_name: str, index: int) -> str:
    """The standalone cutting image for one part's flat pattern only, no
    isometric column: 'Assem1 - top - flat pattern.png'."""
    safe = re.sub(r"[^\w.-]", "_", part_name or "") or f"part{index}"
    return f"{stem} - {safe} - flat pattern.png"


def flat_dxf_name(stem: str, part_name: str, index: int) -> str:
    """The same part's flat pattern as a 1:1 cut file:
    'Assem1 - top - flat pattern.dxf'."""
    return flat_image_name(stem, part_name, index)[:-len(".png")] + ".dxf"


def ai_sheet_name(stem: str, n: int, ext: str = ".png") -> str:
    """What /step-auto's returned drawing is saved as."""
    return f"{stem} - AI drawing sheet {n}{ext or '.png'}"


def output_dir(target: str, root: str = "") -> str:
    """The folder one model's files go into: <root>/<stem>.

    `root` is where the person said their STEP work should live (the GUI
    asks; the terminal has /step-folder); empty means DEFAULT_OUT_ROOT. A
    folder that already holds files gets a numbered sibling — 'Assem1 (2)',
    'Assem1 (3)' — the way Finder and Explorer do it, so measuring the same
    model twice never silently overwrites the first sheet. Nothing is
    created here; the writers make the folder when they write."""
    root = os.path.abspath(os.path.expanduser(root or DEFAULT_OUT_ROOT))
    stem = stem_of(target)
    first = os.path.join(root, stem)
    if not os.path.isdir(first) or not os.listdir(first):
        return first
    n = 2
    while True:
        cand = os.path.join(root, f"{stem} ({n})")
        if not os.path.isdir(cand) or not os.listdir(cand):
            return cand
        n += 1


# ── reading the file, names kept ─────────────────────────────────────────────

def _name_of(label) -> str:
    n = TDataStd_Name()
    if label.FindAttribute(TDataStd_Name.GetID_s(), n):
        return TCollection_AsciiString(n.Get()).ToCString()
    return ""


def load_parts(path: str) -> list[tuple[str, object]]:
    """[(part name, cadquery Shape)] with assembly placement applied.

    Through the XCAF reader rather than the plain importer, because the
    plain importer throws the part names away — and "top: 101.00 x 93.00"
    is worth a great deal more than "part 2: 101.00 x 93.00".
    """
    doc = TDocStd_Document(TCollection_ExtendedString("prism-step"))
    reader = STEPCAFControl_Reader()
    reader.SetNameMode(True)
    if reader.ReadFile(path) != IFSelect_RetDone:
        raise StepError(f"Could not read {os.path.basename(path)} — is it a "
                        "STEP file?")
    reader.Transfer(doc)
    tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    free = TDF_LabelSequence()
    tool.GetFreeShapes(free)

    parts: list[tuple[str, object]] = []
    for i in range(1, free.Length() + 1):
        root = free.Value(i)
        comps = TDF_LabelSequence()
        if tool.GetComponents_s(root, comps) and comps.Length():
            for j in range(1, comps.Length() + 1):
                comp = comps.Value(j)
                name = _name_of(comp)
                ref = TDF_Label()
                if tool.GetReferredShape_s(comp, ref):
                    name = _name_of(ref) or name
                parts.append((name or f"part {len(parts) + 1}",
                              _cq.Shape.cast(tool.GetShape_s(comp))))
        else:
            parts.append((_name_of(root) or f"part {len(parts) + 1}",
                          _cq.Shape.cast(tool.GetShape_s(root))))
    if not parts:
        raise StepError("The file holds no solid parts.")
    return parts


# ── measuring ────────────────────────────────────────────────────────────────

def _is_bore(f, ad, cyl, umin: float, umax: float, vmin: float, vmax: float) -> bool:
    """True when a CYLINDER face is a real hole -- concave, material on the
    outside and open space on the inside -- rather than a boss, a pin, or a
    rounded OUTER corner or edge.

    An angular-span test (a hole sweeps 360 degrees, a corner fillet only
    sweeps a partial arc) was tried first and is WRONG: a slot's two
    rounded ends are legitimately partial arcs too (180 or even 90 degrees)
    and are meant to count as holes (see _holes_of's own "a slot's two
    rounded ends" note) -- that test broke a real, already-pinned drawing
    test the moment it was tried against Assem1.STEP's own vent slots.

    The reliable test is concave vs convex: sample one real point ON the
    face (never the face's own area centroid -- that collapses onto the
    axis for any face sweeping a full circle, which is every plain round
    hole, making "which way is outward" undefined for the single most
    common case) and compare its outward surface normal against the
    direction away from the axis at that same point. A hole's outward
    normal points back toward the axis (dot < 0, confirmed on real holes
    in both step_file_demo/PET_CORE_TEST_B.STEP and Assem1.STEP, full
    circles and slot-end arcs alike); a rounded OUTER corner points away
    from it (dot > 0, confirmed on PET_CORE_TEST_B.STEP's own 4 corner
    fillets, R6 "4 PL." -- without this test they read as a phantom
    "Ø12 x4" hole that is not on the customer's own hole schedule at all)."""
    u = 0.5 * (umin + umax)
    v = 0.5 * (vmin + vmax)
    pnt = ad.Value(u, v)
    sample = _np.array([pnt.X(), pnt.Y(), pnt.Z()])
    axis_p, axis_d = cyl.Axis().Location(), cyl.Axis().Direction()
    axis_pt = _np.array([axis_p.X(), axis_p.Y(), axis_p.Z()])
    axis_dir = _np.array([axis_d.X(), axis_d.Y(), axis_d.Z()])
    radial = sample - axis_pt
    radial = radial - _np.dot(radial, axis_dir) * axis_dir
    rlen = _np.linalg.norm(radial)
    if rlen < 1e-6:
        return True                      # degenerate sample point -- a hole
    normal = f.normalAt(_cq.Vector(pnt.X(), pnt.Y(), pnt.Z()))
    return float(_np.dot(_np.array([normal.x, normal.y, normal.z]),
                         radial / rlen)) < 0


def _holes_of(shape) -> list[dict]:
    """Cylindrical faces grouped by AXIS, then by diameter: [{dia_mm, count}].

    Every CYLINDER face anchored at the same axis point is ONE hole, even
    when it steps through more than one diameter along its length — a
    counterbore, a countersink lead-in, a thread's own crest bands —
    reported by the LARGEST diameter seen at that axis, the hole's real
    overall opening, never invented. Before this, each diameter band at one
    axis was counted as its own hole: a real customer part
    (step_file_demo/PET CORE 02 06.STEP) has one threaded, chamfered bore
    that read as FOUR separate "holes" (16.50 / 18.00 / 19.00 / 24.50 mm) —
    found by reading that file's own faces directly: same axis point,
    fifteen near-zero-length cylinder slivers from the thread crests among
    them, every one a sliver of the same feature, inflating this part's
    hole table from a true 16 positions to 19.

    Positions are distinct cylinder axes, so a hole counted from both its
    halves stays one hole. A slot's two rounded ends are still two
    positions — genuinely different axes, two circles on the drawing.

    Also excludes a rounded OUTER corner or edge fillet, via _is_bore's
    concave/convex test — see that function's own docstring for why an
    angular-span test was tried first and is wrong.
    """
    counts: dict[float, int] = {}
    for inst in _hole_instances(shape):
        dia = inst["dia_mm"]
        counts[dia] = counts.get(dia, 0) + 1
    return [{"dia_mm": dia, "count": n} for dia, n in sorted(counts.items())]


def _hole_instances(shape) -> list[dict]:
    """Every real hole as its own row in 3D: [{dia_mm, axis_pt, axis_dir}].

    The per-instance version of _holes_of's grouped-by-diameter counts --
    same axis-merge rule (one axis point is one hole, reported by the
    LARGEST diameter along it) and the same _is_bore concave/convex
    filter, factored out here because both _holes_of (the counts) and
    _named_holes (tagging each one for the drawing) need the identical
    underlying list and must never quietly disagree about what counts as
    a hole."""
    by_axis: dict[tuple, dict] = {}
    for f in shape.Faces():
        if f.geomType() != "CYLINDER":
            continue
        face = TopoDS.Face_s(f.wrapped)
        ad = BRepAdaptor_Surface(face)
        cyl = ad.Cylinder()
        umin, umax, vmin, vmax = BRepTools.UVBounds_s(face)
        if not _is_bore(f, ad, cyl, umin, umax, vmin, vmax):
            continue                        # a rounded outer corner, not a hole
        p, d = cyl.Axis().Location(), cyl.Axis().Direction()
        key = (round(p.X(), 1), round(p.Y(), 1), round(p.Z(), 1))
        dia = round(2 * cyl.Radius(), 2)
        rec = by_axis.get(key)
        if rec is None:
            rec = by_axis[key] = {
                "dia_mm": dia,
                "axis_pt": _np.array([p.X(), p.Y(), p.Z()]),
                "axis_dir": _np.array([d.X(), d.Y(), d.Z()]),
                "_bands": {}}
        elif dia > rec["dia_mm"]:
            rec["dia_mm"] = dia
        # Bore length along the axis, per diameter band (a hole's two
        # half-cylinders share one band; a counterbore adds a second).
        rec["_bands"][dia] = max(rec["_bands"].get(dia, 0.0), vmax - vmin)
    try:
        bb = shape.BoundingBox()
        span = (bb.xlen, bb.ylen, bb.zlen)
    except Exception:
        span = None
    for rec in by_axis.values():
        length = sum(rec.pop("_bands").values())
        rec["depth_mm"] = round(length, 2)
        # Through = the bore runs the whole part along its own axis.
        along = (sum(abs(float(a)) * sp for a, sp in
                     zip(rec["axis_dir"], span)) if span else None)
        rec["through"] = bool(along and length >= along - 0.3)
    return list(by_axis.values())


_AXIS_INDEX = {"x": 0, "y": 1, "z": 2}


def _named_holes(shape) -> list[dict]:
    """Every real hole, tagged and assigned to the one view that shows it
    as a circle: [{tag, dia_mm, axis_pt, axis_dir, view}] -- what
    _draw_part points a leader arrow at and lists in the per-hole
    schedule, the way a customer's own hole-callout drawing does (seen on
    a real sample, step_file_demo/PET_CORE_TEST_B.STEP's own PDF: every
    hole individually tagged B1-B23 with an arrow on the view it opens
    on). Tags are "H1", "H2", ... in drawing order -- FRONT VIEW's holes,
    then TOP VIEW's, then SIDE VIEW's, top-to-bottom and left-to-right
    within each -- so the same part tags the same way every time it is
    drawn.

    "view" is whichever of _VIEWS looks most nearly straight down the
    hole's own axis (the largest |axis_dir . view_normal|) -- the one
    view where the hole is a circle to point at, not a cylindrical edge
    seen side-on."""
    order = {v[0]: i for i, v in enumerate(_VIEWS)}
    tagged = []
    for inst in _hole_instances(shape):
        view = max(_VIEWS, key=lambda v: abs(float(
            _np.dot(inst["axis_dir"], _np.array(v[1], dtype=float)))))
        ax_w, ax_h = view[3]
        tagged.append({**inst, "view": view[0],
                      "_u": inst["axis_pt"][_AXIS_INDEX[ax_w]],
                      "_w": inst["axis_pt"][_AXIS_INDEX[ax_h]]})
    tagged.sort(key=lambda h: (order[h["view"]], -h["_w"], h["_u"]))
    for i, h in enumerate(tagged, 1):
        h["tag"] = f"H{i}"
        del h["_u"], h["_w"]
    return tagged


# ── flat pattern (unfolding a formed sheet-metal part) ──────────────────────
#
# A formed bend, as OCCT models it, is a cylindrical strip between two flat
# faces -- two of them, actually: an inner and an outer surface, the
# thickness apart, because the material has thickness. OCCT also leaves a
# small cylindrical fillet at almost every hole's edge, which is ALSO a
# partial cylinder and would otherwise be indistinguishable from a real
# bend. The one reliable difference, found by reading a real customer
# STEP file's faces directly rather than guessing: a bend's cylindrical
# face is as long as the panel it folds (tens or hundreds of mm); a hole's
# edge fillet is only ever as long as the sheet is thick (under 1 mm on
# the sample job). `_bend_candidates` uses exactly that.
#
# Unfolding itself: walk the bend graph from the largest flat face (kept
# fixed), and at each bend rotate the NEXT flat face about the bend's own
# axis by the bend's own measured angle, so its normal ends up parallel to
# the fixed face's -- exact rigid rotation, not an approximation. The
# rotation alone leaves the two faces' edges the FORMED distance apart
# (going around the bend radius); the flat pattern needs them the FLAT
# distance apart instead, so that gap is measured after the rotation and
# corrected to the real bend-allowance figure
# (angle x (radius + K x thickness)) along the same direction the rotation
# already put them in. A part whose bends do not resolve this way --
# anything beyond straight folds between flat panels -- is left unfolded,
# not guessed at.

def _cyl_info(f) -> dict:
    """A cylindrical face's radius, angular span, axial length and axis
    line -- everything both hole detection and bend detection read off a
    CYLINDER face, in one place so the two methods cannot disagree."""
    ad = BRepAdaptor_Surface(TopoDS.Face_s(f.wrapped))
    cyl = ad.Cylinder()
    umin, umax, vmin, vmax = BRepTools.UVBounds_s(TopoDS.Face_s(f.wrapped))
    axis = cyl.Axis()
    loc, d = axis.Location(), axis.Direction()
    return {
        "face": f, "radius": cyl.Radius(), "span": umax - umin,
        "vlen": vmax - vmin,
        "axis_pt": _np.array([loc.X(), loc.Y(), loc.Z()]),
        "axis_dir": _np.array([d.X(), d.Y(), d.Z()]),
    }


def _bend_candidates(all_faces: list, thickness_mm: float) -> list[dict]:
    """Cylindrical faces long enough to be a structural bend -- see the
    note above this section for why axial length, not angular span, is
    the discriminator that actually holds up on real geometry.

    Takes the shape's faces as a list the caller already fetched, not the
    shape itself -- cadquery's `.Faces()` hands back a fresh wrapper
    object on every call, so an `id()` taken here and one taken from a
    separate `.Faces()` call elsewhere never compare equal even for the
    same underlying face. Every caller in this module shares one list."""
    min_len = max(5.0, 4 * thickness_mm)
    out = []
    for f in all_faces:
        if f.geomType() != "CYLINDER":
            continue
        info = _cyl_info(f)
        if info["vlen"] < min_len:
            continue
        if info["span"] > _math.radians(179):
            continue          # a full cylinder is a hole or a boss
        out.append(info)
    return out


def _seam_edges(face, vlen: float) -> list:
    """A bend face's two LONG edges -- the seams to the flat panel on
    each side -- as opposed to its two short curved ends."""
    return [e for e in face.Edges() if e.Length() > 0.8 * vlen]


def _same_axis_line(a: dict, b: dict, tol: float = 0.5) -> bool:
    """True when two cylindrical faces share one axis line -- the inner
    and outer surfaces of the SAME bend, not two different bends."""
    d1, d2 = a["axis_dir"], b["axis_dir"]
    if _np.linalg.norm(_np.cross(d1, d2)) > 1e-3:
        return False
    p = a["axis_pt"] - b["axis_pt"]
    return float(_np.linalg.norm(_np.cross(p, d2))) < tol


def _group_bends(all_faces: list, thickness_mm: float) -> list[dict]:
    """One entry per real bend line: its inner radius and angle (the
    smaller of the inner/outer cylindrical face pair OCCT models it
    with), and the two flat faces it connects, each with the edge that
    seams to it. A bend whose seam edge touches anything other than
    exactly one other flat face is skipped -- a face the flat pattern
    will not show, honestly, rather than a guess."""
    candidates = _bend_candidates(all_faces, thickness_mm)
    used = [False] * len(candidates)
    groups = []
    for i, c in enumerate(candidates):
        if used[i]:
            continue
        cluster = [c]
        used[i] = True
        for j in range(i + 1, len(candidates)):
            if not used[j] and _same_axis_line(c, candidates[j]):
                cluster.append(candidates[j])
                used[j] = True
        inner = min(cluster, key=lambda x: x["radius"])
        seams = _seam_edges(inner["face"], inner["vlen"])
        if len(seams) != 2:
            continue
        sides = []
        ok = True
        for e in seams:
            touching = [f for f in all_faces
                       if f.geomType() == "PLANE"
                       and not f.wrapped.IsSame(inner["face"].wrapped)
                       and any(e2.wrapped.IsSame(e.wrapped) for e2 in f.Edges())]
            if len(touching) != 1:
                ok = False
                break
            sides.append((touching[0], e))
        if not ok:
            continue
        axis_dir = inner["axis_dir"]
        groups.append({
            "radius_mm": inner["radius"], "angle_rad": inner["span"],
            "axis_pt": inner["axis_pt"],
            "axis_dir": axis_dir / _np.linalg.norm(axis_dir),
            "sides": sides,
        })
    return groups


def _bend_allowance(radius_mm: float, angle_rad: float, thickness_mm: float,
                    k_factor: float) -> float:
    """The flat length a bend uses -- the neutral axis' arc length, not
    the formed part's own (larger) outer radius or (smaller) inner one."""
    return angle_rad * (radius_mm + k_factor * thickness_mm)


def _face_normal(face) -> "_np.ndarray":
    n = face.normalAt()
    return _np.array([n.x, n.y, n.z])


def _rotation_matrix(axis_dir: "_np.ndarray", angle: float) -> "_np.ndarray":
    """Rodrigues' formula: the 3x3 rotation by `angle` about the unit
    vector `axis_dir`, through the origin."""
    ax = axis_dir / _np.linalg.norm(axis_dir)
    K = _np.array([[0, -ax[2], ax[1]], [ax[2], 0, -ax[0]], [-ax[1], ax[0], 0]])
    return _np.eye(3) + _math.sin(angle) * K + (1 - _math.cos(angle)) * (K @ K)


def _align_rotation(a: "_np.ndarray", b: "_np.ndarray") -> "_np.ndarray":
    """The rotation that carries unit vector `a` onto unit vector `b`."""
    a = a / _np.linalg.norm(a)
    b = b / _np.linalg.norm(b)
    v = _np.cross(a, b)
    s = float(_np.linalg.norm(v))
    c = float(_np.dot(a, b))
    if s < 1e-9:
        if c > 0:
            return _np.eye(3)
        perp = _np.array([1.0, 0.0, 0.0]) if abs(a[0]) < 0.9 else _np.array([0.0, 1.0, 0.0])
        axis = _np.cross(a, perp)
        return _rotation_matrix(axis / _np.linalg.norm(axis), _math.pi)
    K = _np.array([[0, -v[2], v[1]], [v[2], 0, -v[0]], [-v[1], v[0], 0]])
    return _np.eye(3) + K + K @ K * ((1 - c) / (s * s))


class _Xf:
    """A rigid transform, p -> R @ p + t. Small enough to be a tuple, kept
    as a class so `.apply`/`.apply_vec` read as what they do at each call
    site instead of a matrix multiply that has to be checked every time."""
    __slots__ = ("R", "t")

    def __init__(self, R=None, t=None):
        self.R = R if R is not None else _np.eye(3)
        self.t = t if t is not None else _np.zeros(3)

    def apply(self, p):
        return self.R @ p + self.t

    def apply_vec(self, v):
        return self.R @ v

    @staticmethod
    def compose(outer: "_Xf", inner: "_Xf") -> "_Xf":
        """`outer` applied after `inner`."""
        return _Xf(outer.R @ inner.R, outer.R @ inner.t + outer.t)


def _rotate_about_axis(axis_pt, axis_dir, angle: float) -> _Xf:
    """A rigid transform: rotate by `angle` about the LINE through
    `axis_pt` in direction `axis_dir`, both already in the frame this
    transform will be applied in."""
    R = _rotation_matrix(axis_dir, angle)
    return _Xf(R, axis_pt - R @ axis_pt)


def _unfold_across(bend: dict, f, xf_f: _Xf, other,
                   thickness_mm: float, k_factor: float) -> _Xf | None:
    """`other`'s transform, given `f` is already correctly placed: rotate
    `other` about the bend's own axis (carried into `f`'s frame) so its
    normal matches `f`'s, then push it out along the axis-to-seam radial
    direction by the real bend-allowance distance.

    That push is exact, not measured-and-corrected: `e_here` and
    `e_there` are the bend's own two boundary edges, both at the SAME
    radius from the SAME axis (they belong to one cylindrical face), so
    rotating `other` by the bend's own measured angle always lands
    `e_there` exactly ON `e_here` -- a zero gap every time, by
    construction, whatever the bend allowance should be. Measuring "the
    gap" there and correcting toward the target — an earlier version of
    this function did exactly that — reads back a real distance and a
    real direction, but the distance is always zero and the direction is
    just floating-point noise, so the correction it computed was zero
    too, silently, for every bend on every part. The fix does not need a
    measurement: the direction to push `other` out along is simply away
    from the axis, along the line from the axis to the (coincident) seam
    point -- exact, and it does not depend on measuring a gap that never
    existed to measure."""
    (fa, ea), (fb, eb) = bend["sides"]
    if fa.wrapped.IsSame(f.wrapped):
        e_here = ea
    elif fb.wrapped.IsSame(f.wrapped):
        e_here = eb
    else:
        return None

    axis_pt_t = xf_f.apply(bend["axis_pt"])
    axis_dir_t = xf_f.apply_vec(bend["axis_dir"])
    axis_dir_t = axis_dir_t / _np.linalg.norm(axis_dir_t)

    n_other_t = xf_f.apply_vec(_face_normal(other))
    n_f_t = xf_f.apply_vec(_face_normal(f))
    cos_a = float(_np.clip(_np.dot(n_other_t, n_f_t), -1.0, 1.0))
    sin_a = float(_np.dot(_np.cross(n_other_t, n_f_t), axis_dir_t))
    angle = _math.atan2(sin_a, cos_a)

    xf_raw = _Xf.compose(_rotate_about_axis(axis_pt_t, axis_dir_t, angle), xf_f)

    p_here = xf_f.apply(_np.array([e_here.Center().x, e_here.Center().y,
                                   e_here.Center().z]))
    # The direction to push `other` further along: from the seam, toward
    # where `other`'s own body actually sits (its centre, carried through
    # the same rotation), with the along-the-fold component removed so
    # what is left is purely "how far into the panel, across the fold".
    #
    # An earlier version measured from the bend's cylinder AXIS instead of
    # from `other` itself, on the assumption the axis sits in f's own
    # plane. It does not: the bend's cylindrical face is tangent to f's
    # plane, so the axis sits one bend-radius OFF it, along f's normal —
    # and on this geometry that off-plane offset was the axis-to-seam
    # vector's ONLY real content, so removing the fold-line component left
    # nothing (or, before that, left the correction pointing off the flat
    # plane in Z instead of across it) — either way, no in-plane push, and
    # a bigger K-factor changed nothing _unfold()'s own flat_size_mm could
    # see. `other`'s own centre has no such degeneracy: it is never on the
    # fold line itself.
    p_other = xf_raw.apply(_np.array([other.Center().x, other.Center().y,
                                      other.Center().z]))
    radial = p_other - p_here
    radial = radial - _np.dot(radial, axis_dir_t) * axis_dir_t
    radial = radial - _np.dot(radial, n_f_t) * n_f_t
    r_len = float(_np.linalg.norm(radial))
    if r_len < 1e-9:
        return _Xf(xf_raw.R, xf_raw.t)
    target = _bend_allowance(bend["radius_mm"], bend["angle_rad"],
                             thickness_mm, k_factor)
    correction = target * (radial / r_len)
    return _Xf(xf_raw.R, xf_raw.t + correction)


def _flatten_faces(bends: list[dict], planar_faces: list,
                   thickness_mm: float, k_factor: float
                   ) -> tuple[dict, list[dict]]:
    """BFS from the largest flat face, placing every face the bend graph
    reaches from it. Returns ({id(face.wrapped): _Xf}, [bend, ...] the
    faces this reached were placed by)."""
    if not planar_faces:
        return {}, []
    face_by_id = {id(f.wrapped): f for f in planar_faces}
    adjacency: dict = {}
    nodes: dict = {}
    for bend in bends:
        (fa, _ea), (fb, _eb) = bend["sides"]
        ida, idb = id(fa.wrapped), id(fb.wrapped)
        if ida not in face_by_id or idb not in face_by_id:
            continue
        adjacency.setdefault(ida, []).append((bend, fb))
        adjacency.setdefault(idb, []).append((bend, fa))
        nodes[ida], nodes[idb] = fa, fb
    if not nodes:
        return {}, []

    # A solid sheet has TWO faces per panel -- the surfaces on either side
    # of the material, thickness apart, same area, opposite normals. Only
    # one of the two is ever the one a bend's cylindrical face actually
    # touches; picking root from every planar face (rather than only the
    # ones the bend graph can reach) risked picking the untouched twin and
    # finding the whole graph unreachable from it.
    root = max(nodes.values(), key=lambda f: f.Area())
    R0 = _align_rotation(_face_normal(root), _np.array([0.0, 0.0, 1.0]))
    c = _np.array([root.Center().x, root.Center().y, root.Center().z])
    xf = {id(root.wrapped): _Xf(R0, c - R0 @ c)}
    placed_bends: list[dict] = []
    queue = [root]
    while queue:
        f = queue.pop(0)
        fid = id(f.wrapped)
        for bend, other in adjacency.get(fid, ()):
            oid = id(other.wrapped)
            if oid in xf:
                continue
            xf_other = _unfold_across(bend, f, xf[fid], other,
                                      thickness_mm, k_factor)
            if xf_other is None:
                continue
            xf[oid] = xf_other
            placed_bends.append(bend)
            queue.append(other)
    return xf, placed_bends


def _wire_points(wire) -> list:
    """A wire's vertices in connected order -- BRepTools_WireExplorer,
    not a plain face/edge iteration, because those do not promise the
    order an outline needs to draw correctly."""
    pts = []
    exp = BRepTools_WireExplorer(wire.wrapped)
    while exp.More():
        v = exp.CurrentVertex()
        p = BRep_Tool.Pnt_s(v)
        pts.append(_np.array([p.X(), p.Y(), p.Z()]))
        exp.Next()
    return pts


def _holes_detail(shape, thickness_mm: float) -> list[dict]:
    """Every hole as its own record -- diameter and 3D axis point -- the
    per-instance version of _holes_of's grouped counts, for placing each
    one on the flat pattern rather than just counting them.

    A hole drawn on the flat pattern excludes anything long enough to be a
    bend by the same test _bend_candidates uses, so a fold line is never
    drawn as a circle -- and, like _holes_of, excludes a rounded OUTER
    corner or edge fillet via _is_bore's concave/convex test (see that
    function's own docstring).

    Like _holes_of, a stepped/countersunk/threaded hole's several diameter
    bands at one axis are drawn as ONE circle, labelled with the LARGEST of
    them -- not whichever face OCCT happened to hand back first (arbitrary
    iteration order), which could otherwise draw a different number here
    than the one _holes_of put in the table for the very same hole."""
    min_len = max(5.0, 4 * thickness_mm)
    by_axis: dict[tuple, tuple] = {}   # key -> (dia_mm, axis_pt)
    for f in shape.Faces():
        if f.geomType() != "CYLINDER":
            continue
        face = TopoDS.Face_s(f.wrapped)
        ad = BRepAdaptor_Surface(face)
        cyl = ad.Cylinder()
        umin, umax, vmin, vmax = BRepTools.UVBounds_s(face)
        if (vmax - vmin) >= min_len:
            continue                        # a bend, not a hole
        if not _is_bore(f, ad, cyl, umin, umax, vmin, vmax):
            continue                        # a rounded outer corner, not a hole
        p = cyl.Axis().Location()
        key = (round(p.X(), 1), round(p.Y(), 1), round(p.Z(), 1))
        dia = round(2 * cyl.Radius(), 2)
        if key not in by_axis or dia > by_axis[key][0]:
            by_axis[key] = (dia, _np.array([p.X(), p.Y(), p.Z()]))
    return [{"dia_mm": dia, "axis_pt": axis_pt}
            for dia, axis_pt in by_axis.values()]


def _hole_face_of(axis_pt, placed_faces: list, thickness_mm: float):
    """Which flat face a hole belongs to: nearest first by perpendicular
    distance to the plane -- exact for a thin sheet, where a through-hole's
    axis is only ever a fraction of a millimetre off either face it passes
    through -- but on a part with several small flanges, more than one
    plane can pass close to the same point (two tabs bent to a similar
    angle, offset by only a thickness or two). Among the planes that are
    genuinely close, the tie-breaker is which one the point is actually
    NEAR IN-PLANE, by distance to that face's own centre -- a coplanar
    face on the far side of the part loses to the one the hole is really
    sitting on."""
    near = []
    for f in placed_faces:
        c = _np.array([f.Center().x, f.Center().y, f.Center().z])
        n = _face_normal(f)
        d = abs(float(_np.dot(axis_pt - c, n)))
        near.append((d, f, c))
    if not near:
        return None
    near.sort(key=lambda t: t[0])
    closest_d = near[0][0]
    candidates = [(f, c) for d, f, c in near if d < closest_d + 2 * thickness_mm]
    return min(candidates, key=lambda fc: float(_np.linalg.norm(axis_pt - fc[1])))[0]


def _is_trivial_leftover(face, placed_faces: list, thickness_mm: float) -> bool:
    """True when a face the bend graph never reached is not actually
    missing information -- verified against a real part (Assem1's "side")
    where every one of these turned out to be one of two things: the
    material's own edge-thickness wall (a sliver no wider than the sheet
    is thick, already implied by the step it walls -- the step itself IS
    in the placed face's own outline, this is just its side) or the
    untouched BACK of an already-placed panel (same shape, one thickness
    away, facing the opposite way -- a solid sheet has two faces per
    panel and only one of them is ever what a bend's cylindrical face
    touches). Both are real faces in the model; neither is a feature a
    "faces not shown" warning should be alarming anyone about."""
    bb = face.BoundingBox()
    dims = sorted(d for d in (bb.xlen, bb.ylen, bb.zlen) if d > 1e-6)
    if dims and dims[0] <= 1.5 * thickness_mm:
        return True
    if face.Area() <= max(9.0, thickness_mm * 10):
        return True
    n = _face_normal(face)
    c = _np.array([face.Center().x, face.Center().y, face.Center().z])
    for pf in placed_faces:
        if abs(pf.Area() - face.Area()) > max(1.0, 0.02 * pf.Area()):
            continue
        if _np.dot(n, _face_normal(pf)) > -0.9:
            continue
        pc = _np.array([pf.Center().x, pf.Center().y, pf.Center().z])
        gap = abs(float(_np.dot(c - pc, n)))
        if 0.2 * thickness_mm <= gap <= 4.0 * thickness_mm:
            return True
    return False


def unfold(shape, thickness_mm: float, k_factor: float = 0.0) -> dict | None:
    """The flat pattern of a formed sheet-metal part: every flat panel
    rotated back about its real bend lines into one plane, holes carried
    along at their true flat positions, each bend's flat length from the
    bend-allowance formula -- never the panel's own curved (formed)
    geometry, which is the finished part, not what a cutting list quotes.

    None when this part is not a simple bent sheet -- anything beyond
    straight folds between flat panels is left unmeasured here rather
    than approximated, the same rule _project() already follows for a
    view that cannot be drawn.
    """
    k = k_factor if k_factor > 0 else _DEFAULT_K_FACTOR
    try:
        all_faces = list(shape.Faces())     # fetched once -- see _bend_candidates
        planar = [f for f in all_faces if f.geomType() == "PLANE"]
        if len(planar) < 2:
            return None
        bends = _group_bends(all_faces, thickness_mm)
        if not bends:
            return None
        xf, placed = _flatten_faces(bends, planar, thickness_mm, k)
        if len(xf) < 2 or not placed:
            return None

        placed_faces = [f for f in planar if id(f.wrapped) in xf]
        panels = []
        cutouts = []
        all_xy = []
        for f in placed_faces:
            xfm = xf[id(f.wrapped)]
            outline = [xfm.apply(p) for p in _wire_points(f.outerWire())]
            xy = [(round(float(q[0]), 2), round(float(q[1]), 2)) for q in outline]
            panels.append(xy)
            all_xy += xy
            # A face's OUTER wire is its panel boundary; anything cut out of
            # the middle of it -- a window, a slot -- is one of its INNER
            # wires, and was never looked at here at all: a real window on
            # a real customer part (46mm square, confirmed against the
            # geometry directly) was simply invisible on the flat pattern.
            # A round hole's own inner wire is degenerate under this test
            # (its two-vertex seam collapses to ~zero width in at least one
            # direction) and is already drawn, correctly, as a circle from
            # its cylindrical face — only a wire with real extent in BOTH
            # directions is a shape this loop needs to draw for itself.
            for wire in f.innerWires():
                pts = [xfm.apply(p) for p in _wire_points(wire)]
                if len(pts) < 3:
                    continue
                cxs = [float(p[0]) for p in pts]
                cys = [float(p[1]) for p in pts]
                if max(cxs) - min(cxs) < 1.0 or max(cys) - min(cys) < 1.0:
                    continue
                cutouts.append([(round(float(p[0]), 2), round(float(p[1]), 2))
                                for p in pts])
        if not all_xy:
            return None
        xs = [p[0] for p in all_xy]
        ys = [p[1] for p in all_xy]
        x0, y0 = min(xs), min(ys)
        panels = [[(round(x - x0, 2), round(y - y0, 2)) for x, y in poly]
                  for poly in panels]
        cutouts = [[(round(x - x0, 2), round(y - y0, 2)) for x, y in poly]
                  for poly in cutouts]
        flat_w, flat_h = round(max(xs) - x0, 2), round(max(ys) - y0, 2)

        holes = []
        for h in _holes_detail(shape, thickness_mm):
            face = _hole_face_of(h["axis_pt"], placed_faces, thickness_mm)
            if face is None:
                continue
            q = xf[id(face.wrapped)].apply(h["axis_pt"])
            holes.append({"dia_mm": h["dia_mm"],
                          "x": round(float(q[0]) - x0, 2),
                          "y": round(float(q[1]) - y0, 2)})

        bend_lines = []
        for bend in placed:
            (fa, ea), (fb, eb) = bend["sides"]
            face, edge = (fa, ea) if id(fa.wrapped) in xf else (fb, eb)
            xfm = xf[id(face.wrapped)]
            p1 = xfm.apply(_np.array([edge.Center().x, edge.Center().y,
                                      edge.Center().z]))
            d = xfm.apply_vec(bend["axis_dir"])
            half = bend.get("vlen", 20.0) / 2 or 20.0
            a = p1 - d * half
            b = p1 + d * half
            bend_lines.append({
                "x1": round(float(a[0]) - x0, 2), "y1": round(float(a[1]) - y0, 2),
                "x2": round(float(b[0]) - x0, 2), "y2": round(float(b[1]) - y0, 2),
                "angle_deg": round(_math.degrees(bend["angle_rad"]), 1),
                "radius_mm": round(bend["radius_mm"], 2),
            })

        leftover = [f for f in planar if id(f.wrapped) not in xf]
        hidden_meaningful = sum(
            1 for f in leftover
            if not _is_trivial_leftover(f, placed_faces, thickness_mm))

        return {
            "flat_size_mm": (flat_w, flat_h),
            "panels": panels,
            "cutouts": cutouts,
            "holes": holes,
            "bend_lines": bend_lines,
            "k_factor": round(k, 4),
            "faces_unfolded": len(xf), "faces_total": len(planar),
            "faces_hidden_meaningful": hidden_meaningful,
        }
    except Exception:                                   # noqa: BLE001
        return None


def solve_k_factor(report: dict, part_name: str, target_mm: float,
                    axis: str = "w") -> float | None:
    """The K-factor that reproduces a flat size the shop already knows is
    correct — from a past job, from experience, from a fabricator's own
    reference sheet — instead of trusting Prism's default (or a guess)
    outright.

    Bend allowance is exactly linear in k (_bend_allowance is
    angle*radius + angle*k*thickness), and every placed point's flat
    position is a straight sum of bend-allowance terms along its own
    path back to the root panel — so the whole flat size is linear in k
    too. Two real unfolds pin that line down exactly; no search, no
    iteration.

    `report` is the dict analyse() returned for this job (it carries the
    loaded shapes under "_shapes" and each part's measured thickness).
    `axis` is "w" for the flat pattern's width, "h" for its height —
    whichever one the shop's own known figure is for. None when the part
    is not found, did not unfold, or the solved k falls outside (0, 1) —
    a target that could not really have come from this part's own
    geometry, most likely the wrong figure or the wrong part."""
    shapes = dict(report.get("_shapes") or [])
    shape = shapes.get(part_name)
    if shape is None:
        return None
    thickness = next((p["thickness_mm"] for p in report["parts"]
                      if p["name"] == part_name), None)
    if not thickness:
        return None
    idx = 0 if axis == "w" else 1
    r0 = unfold(shape, thickness, 0.1)
    r1 = unfold(shape, thickness, 0.9)
    if r0 is None or r1 is None:
        return None
    s0, s1 = r0["flat_size_mm"][idx], r1["flat_size_mm"][idx]
    if abs(s1 - s0) < 1e-6:
        return None
    k = 0.1 + (target_mm - s0) * (0.9 - 0.1) / (s1 - s0)
    if not (0.0 < k < 1.0):
        return None
    return round(k, 4)


def _measure(name: str, shape, mode: str = "metal", k_factor: float = 0.0) -> dict:
    bb = shape.BoundingBox()
    dims = sorted((bb.xlen, bb.ylen, bb.zlen), reverse=True)
    volume = shape.Volume()             # mm3
    area = shape.Area()                 # mm2
    thickness = round(2 * volume / area, 2) if area else 0.0
    return {
        "name": name,
        "size_mm": tuple(round(d, 2) for d in dims),
        # Exact for a plain sheet; slightly under for a part full of holes.
        "thickness_mm": thickness,
        "volume_cm3": round(volume / 1000.0, 2),
        "area_cm2": round(area / 100.0, 2),
        "holes": _holes_of(shape),
        # None for plastic (there is no flat pattern to a moulded part), and
        # None for a metal part whose bends did not resolve to simple folds
        # between flat panels — see unfold()'s own docstring for why that is
        # left unmeasured rather than approximated.
        "flat": unfold(shape, thickness, k_factor) if mode == "metal" else None,
    }


def analyse(path: str, mode: str = "metal", k_factor: float = 0.0,
            material: str = "", density: float = 0.0) -> dict:
    """Measure every part of a STEP file. Offline; nothing leaves here.

    `k_factor` is the bend-allowance K-factor a flat pattern is unfolded
    with — the customer's own shop value when they have one, Prism's
    default (_DEFAULT_K_FACTOR) otherwise. Always stated in the report,
    so a default is never mistaken for a confirmed shop figure.

    `material` / `density` (g/cm3): the material the person picked for the
    weight (material_for). Not chosen, the sheet lists the usual ones.
    """
    ok, why = available()
    if not ok:
        raise StepError(why)
    if mode not in MODES:
        raise StepError(f"Mode must be one of {MODES}, not {mode!r}.")
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.exists(path):
        raise StepError(f"No such file: {path}")
    if not path.lower().endswith(_EXTS):
        raise StepError("That is not a .step/.stp file.")

    named = load_parts(path)
    parts = [_measure(name, shape, mode, k_factor) for name, shape in named]
    chosen = material_for(mode, material, density)
    for part in parts:
        part["material"] = chosen
    parts.sort(key=lambda p: -p["volume_cm3"])

    compound = _cq.Compound.makeCompound([s for _, s in named])
    bb = compound.BoundingBox()
    overall = tuple(round(d, 2)
                    for d in sorted((bb.xlen, bb.ylen, bb.zlen), reverse=True))

    warnings = [
        "Sizes are the FORMED part as modelled — for bent sheet metal "
        "this is the finished part, not the unfolded flat sheet a "
        "cutting list quotes.",
        "Thickness is an estimate (2 x volume / surface); a part full "
        "of holes reads a little under its nominal sheet.",
        "A slot's two rounded ends count as two hole positions.",
    ]
    if chosen:
        warnings.append(f"Weight uses {chosen['name']} at "
                        f"{chosen['density_g_cm3']:g} g/cm3 (as chosen).")
    if mode == "metal":
        used_k = k_factor if k_factor > 0 else _DEFAULT_K_FACTOR
        source = "as entered" if k_factor > 0 else "Prism's default — confirm with the shop before quoting"
        warnings.append(f"Flat pattern bend allowance uses K-factor "
                        f"{used_k:.4f} ({source}).")
        unresolved = [p["name"] for p in parts if p["flat"] is None]
        if unresolved:
            warnings.append(
                "No flat pattern for " + ", ".join(unresolved) + " — its "
                "bends did not resolve to simple folds between flat panels; "
                "the size shown for it is the formed part only.")

    return {
        "file": os.path.basename(path),
        "path": path,
        # The name every deliverable is prefixed with — see names().
        "stem": stem_of(path),
        "mode": mode,
        "parts": parts,
        "overall_mm": overall,
        "k_factor": round(k_factor if k_factor > 0 else _DEFAULT_K_FACTOR, 4),
        "material": chosen,
        "_shapes": named,       # for the renderer; stripped before saving
        "warnings": warnings,
    }


# ── words and numbers out ────────────────────────────────────────────────────

def _weights(volume_cm3: float, mode: str, material: dict | None = None) -> str:
    if material:
        return (f"{material['name']} {volume_cm3 * material['density_g_cm3']:.2f} g "
                f"(at {material['density_g_cm3']:g} g/cm3)")
    return " · ".join(f"{name} {volume_cm3 * dens:.2f} g"
                      for name, dens in _DENSITY[mode])


def _material_word(report_or_part: dict, mode: str) -> str:
    """The material as printed on the sheet: the chosen one, else what the
    sheet always said (CRC for metal)."""
    m = report_or_part.get("material")
    if m:
        return m["name"]
    return "CRC" if mode == "metal" else "moulded plastic"


def _caption(part: dict, mode: str) -> str:
    L, W, H = part["size_mm"]
    stock = (f"t≈{part['thickness_mm']:.2f} mm sheet" if mode == "metal"
             else f"wall≈{part['thickness_mm']:.2f} mm")
    return f"{L:.2f} x {W:.2f} x {H:.2f} mm · {stock} — 1 nos"


def report_text(report: dict) -> str:
    lines = [f"STEP MEASUREMENT — {report['file']}   "
             f"({report['mode']} moulding)",
             "",
             f"  Assembly overall    {report['overall_mm'][0]:.2f} x "
             f"{report['overall_mm'][1]:.2f} x {report['overall_mm'][2]:.2f} mm",
             f"  Parts               {len(report['parts'])}",
             ""]
    for i, part in enumerate(report["parts"], 1):
        lines.append(f"  {i}) {part['name']}  —  {_caption(part, report['mode'])}")
        lines.append(f"     volume {part['volume_cm3']:.2f} cm3 · "
                     f"weight {_weights(part['volume_cm3'], report['mode'], part.get('material'))}")
        if part["holes"]:
            lines.append("     holes  " + " · ".join(
                f"Ø{h['dia_mm']:g} x {h['count']}" for h in part["holes"]))
        lines.append("")
    for w in report["warnings"]:
        lines.append(f"  ! {w}")
    lines.append("")
    lines.append("  Measured offline from the geometry itself — the STEP "
                 "file never leaves this machine and no AI ever sees it.")
    return "\n".join(lines)


def write_xlsx(report: dict, path: str) -> str:
    """The estimator's sheet: one row per part, then every hole."""
    if not HAVE_XLSX:
        raise StepError("Writing Excel needs the openpyxl package.")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Parts"
    bold = openpyxl.styles.Font(bold=True)

    ws.append([f"{report['file']} — {report['mode']} moulding — "
               f"measured {_dt.date.today().strftime('%d-%m-%Y')}"])
    ws["A1"].font = bold
    ws.append([])
    header = ["Sr", "Part", "L (mm)", "W (mm)", "H (mm)",
              "Thickness est (mm)", "Volume (cm3)",
              "Weight (g)", "Holes", "Line for the drawing",
              # Appended, not inserted -- every existing column keeps its
              # letter, so a customer's own formula referencing column C or
              # H does not silently start pointing at the wrong figure.
              "Flat L (mm)", "Flat W (mm)"]
    ws.append(header)
    for cell in ws[ws.max_row]:
        cell.font = bold
    first = _DENSITY[report["mode"]][0]
    if report.get("material"):
        first = (report["material"]["name"], report["material"]["density_g_cm3"])
    for i, part in enumerate(report["parts"], 1):
        L, W, H = part["size_mm"]
        holes = " · ".join(f"Ø{h['dia_mm']:g} x {h['count']}"
                           for h in part["holes"]) or "—"
        flat = part.get("flat")
        flat_l, flat_w = flat["flat_size_mm"] if flat else ("", "")
        ws.append([i, part["name"], L, W, H, part["thickness_mm"],
                   part["volume_cm3"],
                   round(part["volume_cm3"] * first[1], 2),
                   holes, f"{i}) {_caption(part, report['mode'])}",
                   flat_l, flat_w])
    ws.append([])
    ws.append(["Assembly overall",
               f"{report['overall_mm'][0]:.2f} x {report['overall_mm'][1]:.2f}"
               f" x {report['overall_mm'][2]:.2f} mm"])
    ws.append([f"Weight column uses {first[0]} at {first[1]} g/cm3."])
    if report["mode"] == "metal":
        ws.append([f"Flat L/W use K-factor {report.get('k_factor', _DEFAULT_K_FACTOR):.4f} "
                   "— blank where the part's bends did not resolve to "
                   "simple folds (see the warnings below)."])
    for w in report["warnings"]:
        ws.append([f"! {w}"])
    for col, width in zip("ABCDEFGHIJKL",
                          (4, 14, 10, 10, 10, 16, 12, 12, 40, 44, 12, 12)):
        ws.column_dimensions[col].width = width

    shapes = dict(report.get("_shapes") or [])
    holes_ws = wb.create_sheet("Holes")
    holes_ws.append(["Part", "Diameter (mm)", "Positions", "Tags"])
    for cell in holes_ws[1]:
        cell.font = bold
    for part in report["parts"]:
        # Same tags the drawing and the AI prompt use (flat-pattern ones
        # when this part has a flat pattern, the formed 3D ones otherwise)
        # — grouped by diameter here only to keep one row per diameter,
        # matching this sheet's own existing shape; the estimator reading
        # a 7-hole Ø6 row still sees which tags those seven are.
        by_dia: dict[float, list] = {}
        flat = part.get("flat")
        if flat and flat.get("holes"):
            tags, _counts = _flat_named_holes(flat)
            for tag, h in zip(tags, flat["holes"]):
                by_dia.setdefault(h["dia_mm"], []).append(tag)
        else:
            shape = shapes.get(part["name"])
            if shape is not None:
                for h in _named_holes(shape):
                    by_dia.setdefault(h["dia_mm"], []).append(h["tag"])
        for h in part["holes"]:
            seen_tags: list = []
            for tag in by_dia.get(h["dia_mm"], []):
                if tag not in seen_tags:
                    seen_tags.append(tag)
            holes_ws.append([part["name"], h["dia_mm"], h["count"],
                            ", ".join(seen_tags)])
    for col, width in zip("ABCD", (14, 14, 10, 30)):
        holes_ws.column_dimensions[col].width = width

    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    wb.save(path)
    return path


# ── the dimensioned drawing sheet — drawn by Prism, no AI ──────────────────
#
# What the fab's estimator actually hands round is a dimension sheet: three
# orthographic views of each part with the overall sizes on dimension lines,
# a hole table, notes and a title block. /step-auto used to ask an image
# model for that from the measured numbers, which took minutes and came back
# looking right while quietly mis-stating a figure. Every line below is
# projected from the real geometry (OpenCascade hidden-line removal), every
# number is the measured one to two decimals, and it takes a second.

# The three standard views. `n` is the direction the camera looks FROM (the
# convention cadquery's exporter uses), `x` the axis that reads left-to-right
# on paper — fixed explicitly so Z is always up in the front and side views
# and Y is up in the top view, instead of whatever OpenCascade picks.
_VIEWS = (
    ("FRONT VIEW", (0, -1, 0), (1, 0, 0), ("x", "z")),
    ("TOP VIEW",   (0, 0, 1),  (1, 0, 0), ("x", "y")),
    ("SIDE VIEW",  (1, 0, 0),  (0, 1, 0), ("y", "z")),
)


def _project(shape, n, x=None) -> dict | None:
    """One orthographic view of a shape: {"visible": [svg path d…],
    "hidden": [...], "bb": (xmin, xmax, ymin, ymax)} in model millimetres,
    hidden lines removed the way a drawing office does it. None when the
    projection fails — a view that cannot be drawn must not sink the sheet."""
    try:
        from cadquery.occ_impl.exporters.svg import getPaths
        from cadquery.occ_impl.shapes import TOLERANCE, Shape, Compound
        from OCP.BRepLib import BRepLib
        from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
        from OCP.HLRAlgo import HLRAlgo_Projector
        from OCP.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape

        hlr = HLRBRep_Algo()
        hlr.Add(shape.wrapped)
        cs = (gp_Ax2(gp_Pnt(), gp_Dir(*n), gp_Dir(*x)) if x
              else gp_Ax2(gp_Pnt(), gp_Dir(*n)))
        hlr.Projector(HLRAlgo_Projector(cs))
        hlr.Update()
        hlr.Hide()
        hs = HLRBRep_HLRToShape(hlr)
        visible = [c for c in (hs.VCompound(), hs.Rg1LineVCompound(),
                               hs.OutLineVCompound()) if not c.IsNull()]
        hidden = [c for c in (hs.HCompound(), hs.OutLineHCompound())
                  if not c.IsNull()]
        for el in visible + hidden:
            BRepLib.BuildCurves3d_s(el, TOLERANCE)
        visible = [Shape(c) for c in visible]
        hidden = [Shape(c) for c in hidden]
        hidden_paths, visible_paths = getPaths(visible, hidden)
        if not visible_paths and not hidden_paths:
            return None
        bb = Compound.makeCompound(hidden + visible).BoundingBox()
        return {"visible": visible_paths, "hidden": hidden_paths,
                "bb": (bb.xmin, bb.xmax, bb.ymin, bb.ymax)}
    except Exception:                               # noqa: BLE001
        return None


def _extents(shape) -> dict:
    bb = shape.BoundingBox()
    return {"x": bb.xlen, "y": bb.ylen, "z": bb.zlen}


def _svg_path_points(d: str) -> list:
    """An SVG path's `d` string as a list of polylines (one per subpath).

    cadquery's own getPaths() (used by _project) has already flattened
    every curve to short line segments before handing the path back --
    checked directly against this file's own real sample, every path it
    produces uses only M (move) and L (line), never a curve command --
    so a plain M/L reader is enough; nothing here approximates an arc,
    it only ever has to read straight ones cadquery already drew."""
    subpaths: list = []
    cur: list | None = None
    for m in re.finditer(r"([ML])\s*(-?[\d.]+)[,\s]+(-?[\d.]+)", d):
        cmd, x, y = m.group(1), float(m.group(2)), float(m.group(3))
        if cmd == "M" or cur is None:
            cur = [(x, y)]
            subpaths.append(cur)
        else:
            cur.append((x, y))
    return subpaths


class _Sheet:
    """An SVG page being drawn, in pixels. Small helpers so the layout code
    reads as a drawing, not as string concatenation."""

    W = 1240                    # A4 portrait at ~150 dpi; the height grows
    M = 44                      # page margin
    FONT = "-apple-system,'Segoe UI',Helvetica,Arial,sans-serif"

    def __init__(self):
        self.items: list[str] = []
        self.y = self.M         # the next free row

    def text(self, x, y, s, size=13, anchor="start", weight="normal",
             fill="#111", rotate=None):
        import html as _html
        tr = f' transform="rotate({rotate} {x} {y})"' if rotate else ""
        self.items.append(
            f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" '
            f'text-anchor="{anchor}" font-weight="{weight}" fill="{fill}"'
            f'{tr}>{_html.escape(str(s))}</text>')

    def measure(self, s, size=13, weight="normal") -> float:
        """Rendered width of `s` in px. The SVG page is drawn by whatever
        font the viewer has, so this is a deliberately generous estimate."""
        return len(str(s)) * size * (0.58 if weight == "bold" else 0.55)

    def line(self, x1, y1, x2, y2, w=1, color="#111", dash=""):
        d = f' stroke-dasharray="{dash}"' if dash else ""
        self.items.append(
            f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
            f'stroke="{color}" stroke-width="{w}"{d}/>')

    def rect(self, x, y, w, h, stroke="#111", fill="none", sw=1):
        self.items.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" '
            f'stroke="{stroke}" fill="{fill}" stroke-width="{sw}"/>')

    def polygon(self, points, fill="none", stroke="#111", sw=1):
        """A closed outline from (x, y) pixel points — a panel edge, a
        cutout. Its own method (not a raw items.append) so the same call
        works against _Canvas's raster backend too."""
        d = "M " + " L ".join(f"{x:.1f},{y:.1f}" for x, y in points) + " Z"
        self.items.append(f'<path d="{d}" fill="{fill}" stroke="{stroke}" '
                          f'stroke-width="{sw}"/>')

    def circle(self, cx, cy, r, fill="none", stroke="#111", sw=1):
        self.items.append(
            f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="{fill}" '
            f'stroke="{stroke}" stroke-width="{sw}"/>')

    def arrow(self, x, y, dx, dy):
        """A filled arrowhead at (x, y) pointing along (dx, dy)."""
        import math
        L, Wd = 9.0, 3.2
        ang = math.atan2(dy, dx)
        bx, by = x - L * math.cos(ang), y - L * math.sin(ang)
        px, py = -math.sin(ang) * Wd, math.cos(ang) * Wd
        self.items.append(
            f'<polygon points="{x:.1f},{y:.1f} {bx + px:.1f},{by + py:.1f} '
            f'{bx - px:.1f},{by - py:.1f}" fill="#111"/>')

    def view(self, proj: dict, x0, y0, scale, w_px, h_px):
        """Draw a projection into the box at (x0, y0) of w_px x h_px, model
        units scaled by `scale`, centred. Returns the drawn extents
        (left, top, right, bottom) in px for the dimension lines."""
        xmin, xmax, ymin, ymax = proj["bb"]
        dw, dh = (xmax - xmin) * scale, (ymax - ymin) * scale
        left = x0 + (w_px - dw) / 2
        top = y0 + (h_px - dh) / 2
        # SVG y runs down the page; model y runs up. Flip about the box.
        tx = left - xmin * scale
        ty = top + ymax * scale
        g = (f'<g transform="translate({tx:.2f},{ty:.2f}) '
             f'scale({scale:.4f},{-scale:.4f})" fill="none" '
             f'vector-effect="non-scaling-stroke">')
        sw = 1.1 / scale
        g += (f'<g stroke="#8a8f94" stroke-width="{sw:.3f}" '
              f'stroke-dasharray="{3 / scale:.3f},{2 / scale:.3f}">'
              + "".join(f'<path d="{d}"/>' for d in proj["hidden"]) + "</g>")
        g += (f'<g stroke="#111" stroke-width="{sw:.3f}">'
              + "".join(f'<path d="{d}"/>' for d in proj["visible"]) + "</g>")
        g += "</g>"
        self.items.append(g)
        return left, top, left + dw, top + dh

    # Below this many pixels a figure no longer fits between its own
    # arrowheads; the arrows go outside and the figure beside them, the way
    # a draughtsman dimensions a sheet edge.
    NARROW = 46

    def dim_h(self, left, right, y, value):
        """A horizontal dimension under a view: extension ticks, a line with
        arrowheads, the figure above it. `value` in mm, two decimals."""
        self.line(left, y - 12, left, y + 4, w=0.8)
        self.line(right, y - 12, right, y + 4, w=0.8)
        label = f"{value:.2f}"
        if right - left >= self.NARROW:
            self.line(left, y, right, y, w=0.9)
            self.arrow(left, y, -1, 0)
            self.arrow(right, y, 1, 0)
            self.text((left + right) / 2, y - 5, label, size=13,
                      anchor="middle")
        else:
            self.line(left - 16, y, right + 16, y, w=0.9)
            self.arrow(left, y, 1, 0)
            self.arrow(right, y, -1, 0)
            self.text(right + 22, y + 4, label, size=13, anchor="start")

    def dim_v(self, top, bottom, x, value, label_above=False):
        """A vertical dimension beside a view, the figure reading upward."""
        self.line(x - 12, top, x + 4, top, w=0.8)
        self.line(x - 12, bottom, x + 4, bottom, w=0.8)
        label = f"{value:.2f}"
        if bottom - top >= self.NARROW:
            self.line(x, top, x, bottom, w=0.9)
            self.arrow(x, top, 0, -1)
            self.arrow(x, bottom, 0, 1)
            self.text(x + 14, (top + bottom) / 2 + 4, label, size=13,
                      anchor="middle", rotate=-90)
        else:
            self.line(x, top - 16, x, bottom + 16, w=0.9)
            self.arrow(x, top, 0, 1)
            self.arrow(x, bottom, 0, -1)
            # A narrow figure normally hangs below the line; label_above
            # lifts it clear of a narrow dim_h figure at the corner.
            self.text(x, top - 20 if label_above else bottom + 32, label,
                      size=13, anchor="middle")

    def svg(self, height) -> str:
        return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.W}" '
                f'height="{height:.0f}" viewBox="0 0 {self.W} {height:.0f}" '
                f'font-family="{self.FONT}"><rect width="100%" height="100%" '
                'fill="#fff"/>' + "".join(self.items) + "</svg>")


def _step_font_path(bold: bool = False) -> str:
    """Prism's own bundled body font (Barlow, which has x - Ø ≈ and the
    other glyphs the sheet prints), found wherever the app keeps its assets
    -- next to the engine, one or two folders up, or inside a frozen
    bundle -- then a system font that also carries them. Empty only when
    none of that exists; _Canvas then falls back to Pillow's built-in font
    and swaps any glyph it lacks for plain ASCII (see _Canvas._safe), so a
    missing font can no longer print boxes."""
    name = "Barlow-Bold.ttf" if bold else "Barlow-Regular.ttf"
    here = os.path.dirname(os.path.abspath(__file__))
    roots = [os.path.join(here, *([".."] * n), "assets", "fonts")
             for n in (1, 2, 3)]
    frozen = getattr(sys, "_MEIPASS", "")
    if frozen:
        roots += [os.path.join(frozen, "assets", "fonts"),
                  os.path.join(frozen, "prism_gui", "assets", "fonts")]
    cands = [os.path.join(r, name) for r in roots]
    sysfonts = (
        ("DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf", "NotoSans-Bold.ttf",
         "arialbd.ttf", "Arial Bold.ttf", "segoeuib.ttf")
        if bold else
        ("DejaVuSans.ttf", "LiberationSans-Regular.ttf", "NotoSans-Regular.ttf",
         "arial.ttf", "Arial.ttf", "segoeui.ttf"))
    for d in ("/usr/share/fonts/truetype/dejavu",
              "/usr/share/fonts/truetype/liberation",
              "/usr/share/fonts/truetype/noto", "/usr/share/fonts/TTF",
              "/Library/Fonts", "/System/Library/Fonts/Supplemental",
              "C:\\Windows\\Fonts"):
        cands += [os.path.join(d, f) for f in sysfonts]
    for c in cands:
        if os.path.isfile(c):
            return os.path.abspath(c)
    return ""


# What a plain font gets when it lacks a glyph the sheet prints.
_ASCII_FALLBACK = {"—": "-", "–": "-", "−": "-", "×": "x", "≈": "~",
                   "·": "-", "Ø": "D", "ø": "d", "⌀": "D", "→": "->",
                   "≥": ">=", "≤": "<=", "°": " deg", "’": "'", "“": '"',
                   "”": '"', "…": "..."}


def _glyph_ok(font, ch: str) -> bool:
    """True when `font` really draws `ch` -- not its empty-box .notdef."""
    def ink(c):
        im = _PILImage.new("L", (int(font.size * 2) + 8, int(font.size * 2) + 8))
        _PILImageDraw.Draw(im).text((4, 4), c, font=font, fill=255)
        return font.getlength(c), im.tobytes()
    try:
        return ink(ch) != ink("\U0010fffe")
    except Exception:
        return False


class _Canvas:
    """The same page _Sheet lays out, rasterised straight to a PIL image --
    no browser, no SVG renderer, nothing beyond the Pillow dependency Reel
    already requires. Every public method matches _Sheet's own signature,
    so _draw_flat_pattern, _draw_part, _title_block and _lay_out_sheet run
    against either backend unmodified — draw calls are only recorded here
    (as _Sheet records SVG strings) and actually rasterised in image(),
    once the final page height is known."""

    W = _Sheet.W
    M = _Sheet.M
    NARROW = _Sheet.NARROW
    SCALE = 2                   # supersample, then downsize -- crisper
                                # text and lines than drawing at 1:1 would.

    def __init__(self):
        self.y = self.M
        self._ops: list = []
        self._fonts: dict = {}

    # Borrowed unbound: both only ever call self.line/self.arrow/self.text,
    # which this class implements with matching signatures.
    dim_h = _Sheet.dim_h
    dim_v = _Sheet.dim_v

    def _safe(self, s: str, size, bold) -> str:
        """`s` with every glyph the page font cannot draw swapped for plain
        ASCII, so a missing glyph never prints as an empty box."""
        font = self._font(size, bold)
        out = []
        for ch in str(s):
            if ch.isascii() or _glyph_ok(font, ch):
                out.append(ch)
            else:
                import unicodedata
                alt = _ASCII_FALLBACK.get(ch) or unicodedata.normalize(
                    "NFKD", ch).encode("ascii", "ignore").decode() or "?"
                out.append(alt)
        return "".join(out)

    def measure(self, s, size=13, weight="normal") -> float:
        """Rendered width of `s` in px, from the page font itself."""
        bold = weight == "bold"
        return self._font(size, bold).getlength(
            self._safe(s, size, bold)) / self.SCALE

    def text(self, x, y, s, size=13, anchor="start", weight="normal",
             fill="#111", rotate=None):
        self._ops.append(("text", x, y, self._safe(s, size, weight == "bold"),
                          size, anchor, weight == "bold", fill, rotate))

    def line(self, x1, y1, x2, y2, w=1, color="#111", dash=""):
        self._ops.append(("line", x1, y1, x2, y2, w, color, dash))

    def rect(self, x, y, w, h, stroke="#111", fill="none", sw=1):
        self._ops.append(("rect", x, y, w, h, stroke, fill, sw))

    def polygon(self, points, fill="none", stroke="#111", sw=1):
        self._ops.append(("polygon", list(points), fill, stroke, sw))

    def circle(self, cx, cy, r, fill="none", stroke="#111", sw=1):
        self._ops.append(("circle", cx, cy, r, fill, stroke, sw))

    def arrow(self, x, y, dx, dy):
        L, Wd = 9.0, 3.2
        ang = _math.atan2(dy, dx)
        bx, by = x - L * _math.cos(ang), y - L * _math.sin(ang)
        px, py = -_math.sin(ang) * Wd, _math.cos(ang) * Wd
        self._ops.append(("polygon", [(x, y), (bx + px, by + py),
                                      (bx - px, by - py)], "#111", "#111", 0))

    def view(self, proj: dict, x0, y0, scale, w_px, h_px):
        """Same contract as _Sheet.view: draws the projection, returns its
        drawn extents. getPaths()'s own path strings are read back into
        point lists by _svg_path_points -- see that function for why a
        plain M/L reader is enough here."""
        xmin, xmax, ymin, ymax = proj["bb"]
        dw, dh = (xmax - xmin) * scale, (ymax - ymin) * scale
        left = x0 + (w_px - dw) / 2
        top = y0 + (h_px - dh) / 2
        tx = left - xmin * scale
        ty = top + ymax * scale
        for d, color, dash in ((p, "#8a8f94", (3, 2)) for p in proj["hidden"]):
            for sub in _svg_path_points(d):
                pts = [(tx + px * scale, ty - py * scale) for px, py in sub]
                self._ops.append(("polyline", pts, color, 1.1, dash))
        for d in proj["visible"]:
            for sub in _svg_path_points(d):
                pts = [(tx + px * scale, ty - py * scale) for px, py in sub]
                self._ops.append(("polyline", pts, "#111", 1.1, None))
        return left, top, left + dw, top + dh

    def _font(self, size, bold):
        key = (round(size), bold)
        if key in self._fonts:
            return self._fonts[key]
        path = _step_font_path(bold)
        px = max(1, round(size * self.SCALE))
        f = (_PILImageFont.truetype(path, px) if path
             else _PILImageFont.load_default(size=px))
        self._fonts[key] = f
        return f

    @staticmethod
    def _dashed(draw, pts, color, width, dash):
        """A polyline with an SVG-style (on, off) dasharray -- PIL has no
        native dashed stroke, so each segment is walked and only the 'on'
        portion of every dash cycle is actually drawn."""
        on, off = dash
        cycle = on + off
        for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
            seg = _math.hypot(x2 - x1, y2 - y1)
            if seg < 1e-6:
                continue
            ux, uy = (x2 - x1) / seg, (y2 - y1) / seg
            d = 0.0
            while d < seg:
                d2 = min(d + on, seg)
                draw.line([(x1 + ux * d, y1 + uy * d),
                          (x1 + ux * d2, y1 + uy * d2)],
                         fill=color, width=width)
                d += cycle

    def image(self, height):
        """Rasterises every recorded op onto a white page of exactly
        (W, height) — supersampled then downsized, the way Reel's own
        title cards are drawn, for text and thin lines that hold up when
        someone actually zooms into the cutting drawing."""
        s = self.SCALE
        h_px = max(int(round(height)) + 20, 60) * s
        img = _PILImage.new("RGB", (self.W * s, h_px), "white")
        draw = _PILImageDraw.Draw(img)

        def col(c):
            return c if c != "none" else None

        for op in self._ops:
            kind = op[0]
            if kind == "text":
                _, x, y, text, size, anchor, bold, fill, rotate = op
                font = self._font(size, bold)
                bbox = draw.textbbox((0, 0), text, font=font)
                tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
                ascent, _descent = font.getmetrics()
                px, py = x * s, y * s - ascent
                if anchor == "middle":
                    px -= tw / 2
                elif anchor == "end":
                    px -= tw
                if rotate:
                    # The only rotated text this file ever draws is
                    # dim_v's vertical figure, anchor="middle" at
                    # rotate=-90 -- so (x, y) is already that text's own
                    # centre once turned vertical, and pasting the
                    # rotated layer centred on it is exact, not a
                    # general-angle approximation.
                    #
                    # textbbox's own top-left (bbox[0], bbox[1]) is not
                    # (0, 0) -- a font's internal ascent/leading offsets
                    # it -- so drawing flush at (4, 4) without correcting
                    # for that clipped the glyphs against this tightly
                    # sized layer; drawing at (4 - bbox[0], 4 - bbox[1])
                    # lands the actual ink there instead.
                    layer = _PILImage.new("RGBA",
                                          (int(tw) + 8, int(th) + 8), (0, 0, 0, 0))
                    ld = _PILImageDraw.Draw(layer)
                    ld.text((4 - bbox[0], 4 - bbox[1]), text, font=font,
                           fill=col(fill))
                    rotated = layer.rotate(-90, expand=True,
                                           resample=_PILImage.BICUBIC)
                    img.paste(rotated,
                             (int(x * s - rotated.width / 2),
                              int(y * s - rotated.height / 2)), rotated)
                else:
                    draw.text((px, py), text, font=font, fill=col(fill))
            elif kind == "line":
                _, x1, y1, x2, y2, w, color, dash = op
                width = max(1, round(w * s))
                p1, p2 = (x1 * s, y1 * s), (x2 * s, y2 * s)
                if dash:
                    parts = [float(v) for v in str(dash).split(",")]
                    on = parts[0] * s
                    off = (parts[1] if len(parts) > 1 else parts[0]) * s
                    self._dashed(draw, [p1, p2], color, width, (on, off))
                else:
                    draw.line([p1, p2], fill=color, width=width)
            elif kind == "rect":
                _, x, y, w, h, stroke, fill, sw = op
                draw.rectangle([x * s, y * s, (x + w) * s, (y + h) * s],
                               outline=stroke, fill=col(fill),
                               width=max(1, round(sw * s)))
            elif kind == "polygon":
                _, points, fill, stroke, sw = op
                pts = [(px * s, py * s) for px, py in points]
                draw.polygon(pts, outline=stroke, fill=col(fill))
            elif kind == "circle":
                _, cx, cy, r, fill, stroke, sw = op
                bb = [(cx - r) * s, (cy - r) * s, (cx + r) * s, (cy + r) * s]
                draw.ellipse(bb, outline=stroke, fill=col(fill),
                            width=max(1, round(sw * s)))
            elif kind == "polyline":
                _, pts, color, w, dash = op
                spts = [(px * s, py * s) for px, py in pts]
                width = max(1, round(w * s))
                if dash:
                    self._dashed(draw, spts, color, width,
                                (dash[0] * s, dash[1] * s))
                elif len(spts) >= 2:
                    draw.line(spts, fill=color, width=width, joint="curve")
        if s != 1:
            img = img.resize((self.W, h_px // s), _PILImage.LANCZOS)
        return img


class _DxfSheet(_Canvas):
    """The same page again, written as a DXF a CAD program can open and
    edit. It records exactly what _Canvas records (it IS a _Canvas, so the
    layout, the text measuring and every coordinate are the PNG's own) and
    writes the ops as DXF entities instead of pixels.

    Units are millimetres on an A4-wide page: the sheet is laid out 1240 px
    wide at ~150 dpi, so one px is 25.4/150 mm. The part views on it are
    drawn to the sheet's own scale, like any drawing sheet; the 1:1 file a
    machine cuts from is write_flat_dxf's, not this one."""

    PX_MM = 25.4 / 150

    def save_dxf(self, height, path: str) -> str:
        import ezdxf
        from ezdxf.enums import TextEntityAlignment
        doc = ezdxf.new("R2013", setup=True)
        doc.header["$INSUNITS"] = 4                    # millimetres
        doc.header["$LTSCALE"] = 0.5
        for name, color in (("SHEET", 7), ("HIDDEN", 8), ("TEXT", 7)):
            doc.layers.add(name, color=color)
        msp = doc.modelspace()
        k = self.PX_MM
        page_h = max(float(height), 60.0) + 20

        def P(x, y):
            return (x * k, (page_h - y) * k)

        def rgb(c):
            c = (c or "").lstrip("#")
            if len(c) == 3:
                c = "".join(ch * 2 for ch in c)
            try:
                return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
            except (ValueError, IndexError):
                return None

        def attribs(layer, color=None, dash=False):
            d = {"layer": layer}
            v = rgb(color)
            if v and v != (17, 17, 17) and v != (0, 0, 0):
                d["true_color"] = ezdxf.colors.rgb2int(v)
            if dash:
                d["linetype"] = "DASHED"
            return d

        def dark(c):
            v = rgb(c)
            return v is not None and sum(v) / 3 < 128

        align = {"start": TextEntityAlignment.LEFT,
                 "middle": TextEntityAlignment.CENTER,
                 "end": TextEntityAlignment.RIGHT}
        msp.add_lwpolyline([P(0, 0), P(self.W, 0), P(self.W, page_h),
                            P(0, page_h)], close=True,
                           dxfattribs={"layer": "SHEET", "color": 8})
        for op in self._ops:
            kind = op[0]
            if kind == "text":
                _, x, y, text, size, anchor, bold, fill, rotate = op
                t = msp.add_text(str(text), height=size * 0.7 * k,
                                 dxfattribs=attribs("TEXT", fill))
                # SVG turns -90 with y running down; DXF's y runs up.
                if rotate:
                    t.dxf.rotation = -float(rotate)
                t.set_placement(P(x, y), align=align.get(anchor,
                                TextEntityAlignment.LEFT))
            elif kind == "line":
                _, x1, y1, x2, y2, w, color, dash = op
                msp.add_line(P(x1, y1), P(x2, y2),
                             dxfattribs=attribs("SHEET", color, bool(dash)))
            elif kind == "rect":
                _, x, y, w, h, stroke, fill, sw = op
                if stroke and stroke != "none":
                    msp.add_lwpolyline([P(x, y), P(x + w, y), P(x + w, y + h),
                                        P(x, y + h)], close=True,
                                       dxfattribs=attribs("SHEET", stroke))
            elif kind == "polygon":
                _, points, fill, stroke, sw = op
                pts = [P(px, py) for px, py in points]
                if len(pts) < 3:
                    continue
                if fill and fill != "none" and dark(fill):
                    hatch = msp.add_hatch(dxfattribs=attribs("SHEET", fill))
                    hatch.set_solid_fill(rgb=rgb(fill))
                    hatch.paths.add_polyline_path(pts, is_closed=True)
                if sw and stroke and stroke != "none":
                    msp.add_lwpolyline(pts, close=True,
                                       dxfattribs=attribs("SHEET", stroke))
            elif kind == "circle":
                _, cx, cy, r, fill, stroke, sw = op
                msp.add_circle(P(cx, cy), r * k,
                               dxfattribs=attribs("SHEET", stroke if stroke != "none" else fill))
            elif kind == "polyline":
                _, pts, color, w, dash = op
                if len(pts) >= 2:
                    msp.add_lwpolyline([P(px, py) for px, py in pts],
                                       dxfattribs=attribs("HIDDEN" if dash else "SHEET",
                                                          color, bool(dash)))
        doc.saveas(path)
        return path


def _bend_strip(ea, eb):
    """The bend strip between two panels' facing edges: only as wide as the
    stretch where the two edges actually face each other. Where one flange
    is shorter (a bend relief, a notch at the end of the bend) that end
    stays open, as it is in the part; a hull of the two edges would have
    closed it."""
    from shapely.geometry import Polygon
    from shapely.ops import unary_union
    # The bend runs along the facing edge's longest straight segment (the
    # edge piece near the other panel also catches a sliver of each side
    # edge, which must not tilt the direction).
    segs = []
    for g in getattr(unary_union([ea]), "geoms", [ea]):
        cs = list(g.coords)
        segs += list(zip(cs, cs[1:]))
    if not segs:
        return None
    (x0, y0), (x1, y1) = max(segs, key=lambda pq: (pq[0][0] - pq[1][0]) ** 2
                             + (pq[0][1] - pq[1][1]) ** 2)
    L = _math.hypot(x1 - x0, y1 - y0)
    if L < 1e-6:
        return None
    ux, uy = (x1 - x0) / L, (y1 - y0) / L

    def span(g):
        cs = [c for part in getattr(g, "geoms", [g]) for c in part.coords]
        us = [(cx - x0) * ux + (cy - y0) * uy for cx, cy in cs]
        return min(us), max(us)

    (a0, a1), (b0, b1) = span(ea), span(eb)
    lo, hi = max(a0, b0), min(a1, b1)
    if hi - lo <= 1e-6:
        return None
    big = 1e4
    nx, ny = -uy, ux
    band = Polygon([(x0 + ux * lo + nx * big, y0 + uy * lo + ny * big),
                    (x0 + ux * hi + nx * big, y0 + uy * hi + ny * big),
                    (x0 + ux * hi - nx * big, y0 + uy * hi - ny * big),
                    (x0 + ux * lo - nx * big, y0 + uy * lo - ny * big)])
    return unary_union([ea, eb]).convex_hull.intersection(band)


def _flat_outline(flat: dict, thickness_mm: float):
    """The flat pattern's ONE cut outline: every panel, joined across each
    bend strip. unfold() keeps each flat face as its own panel with the bend
    allowance left as a gap between them (that is what the PNG draws), but a
    cutting machine needs one closed boundary, not a rectangle per face with
    the bends cut through. Each pair of panels a bend apart is joined by the
    hull of their two facing edges -- exactly the strip, so a real notch or
    relief elsewhere on the edge is never filled in, the way closing the
    whole shape with a buffer would."""
    from shapely.geometry import Polygon
    from shapely.ops import unary_union
    polys = [Polygon(p).buffer(0) for p in flat["panels"] if len(p) >= 3]
    polys = [p for p in polys if not p.is_empty]
    if not polys:
        return None
    k = float(flat.get("k_factor") or _DEFAULT_K_FACTOR)
    gap = 0.0
    for b in flat.get("bend_lines") or []:
        ang = _math.radians(abs(float(b.get("angle_deg") or 0)))
        gap = max(gap, ang * (float(b.get("radius_mm") or 0) + k * thickness_mm))
    pieces = list(polys)
    if gap > 0:
        reach = gap * 1.15 + 0.2
        for i in range(len(polys)):
            for j in range(i + 1, len(polys)):
                a, b = polys[i], polys[j]
                if a.distance(b) > reach:
                    continue
                ea = a.boundary.intersection(b.buffer(reach))
                eb = b.boundary.intersection(a.buffer(reach))
                if ea.is_empty or eb.is_empty:
                    continue
                strip = _bend_strip(ea, eb)
                if strip is not None and strip.area > 0:
                    pieces.append(strip)
    return unary_union(pieces)


def write_flat_dxf(part: dict, path: str) -> str:
    """One part's flat pattern as a 1:1 DXF in millimetres -- the file a
    laser or punch takes. Layer CUT: the outline, every window and every
    hole. Layer BEND: the bend lines (marked, never cut). Layer NOTES: what
    it is and which K-factor unfolded it, under the part, so the file still
    says where its size came from once it is passed along."""
    import ezdxf
    flat = part["flat"]
    t = float(part.get("thickness_mm") or 0)
    doc = ezdxf.new("R2013", setup=True)
    doc.header["$INSUNITS"] = 4
    doc.layers.add("CUT", color=7)
    doc.layers.add("BEND", color=1, linetype="DASHED")
    doc.layers.add("NOTES", color=3)
    msp = doc.modelspace()

    def ring(coords):
        pts = [(round(x, 4), round(y, 4)) for x, y in coords]
        if len(pts) > 1 and pts[0] == pts[-1]:
            pts = pts[:-1]
        if len(pts) >= 3:
            msp.add_lwpolyline(pts, close=True, dxfattribs={"layer": "CUT"})

    shape = _flat_outline(flat, t)
    if shape is not None:
        geoms = getattr(shape, "geoms", [shape])
        for g in geoms:
            if g.geom_type != "Polygon":
                continue
            ring(g.exterior.coords)
            for hole in g.interiors:
                ring(hole.coords)
    for poly in flat.get("cutouts") or []:
        ring(poly)
    for h in flat.get("holes") or []:
        msp.add_circle((h["x"], h["y"]), float(h["dia_mm"]) / 2,
                       dxfattribs={"layer": "CUT"})
    for b in flat.get("bend_lines") or []:
        msp.add_line((b["x1"], b["y1"]), (b["x2"], b["y2"]),
                     dxfattribs={"layer": "BEND"})
    fw, fh = flat["flat_size_mm"]
    note = (f"{part.get('name', '')}: flat {fw:.2f} x {fh:.2f} mm, "
            f"thickness {t:.2f} mm, K-factor {float(flat.get('k_factor') or 0):g}. "
            "Units mm, 1:1. Cut layer CUT; layer BEND is the bend lines, do not cut.")
    msp.add_text(note, height=max(2.5, min(fw, fh) / 40),
                 dxfattribs={"layer": "NOTES"}).set_placement((0, -8))
    doc.saveas(path)
    return path


_GENERIC_NAME = re.compile(
    r"open\s*cascade|step\s*translator|^\s*$|^(none|null|unnamed|untitled|"
    r"no ?name|product|part|assembly|compound|shape)[\s_\-.0-9]*$", re.I)


def _part_title(part: dict, file_name: str = "") -> str:
    """The name a part carries on the sheet. A STEP exporter's own banner
    ("Open CASCADE STEP translator 7.9 1") is not a part name; the file's
    own name is."""
    name = str(part.get("name") or "")
    if _GENERIC_NAME.search(name):
        stem = os.path.splitext(os.path.basename(str(file_name or "")))[0]
        return stem or name or "part"
    return name


def _wrap_text(sh, text: str, size: float, width: float, weight="normal",
               max_lines: int = 2) -> list[str]:
    """`text` broken at spaces into at most `max_lines` lines that fit
    `width` px; the last line is cut with '...' if it still does not."""
    words, lines, cur = str(text).split(" "), [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if cur and sh.measure(trial, size, weight) > width:
            lines.append(cur)
            cur = w
        else:
            cur = trial
    lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines - 1] + [" ".join(lines[max_lines - 1:])]
    last = lines[-1]
    while len(last) > 1 and sh.measure(last, size, weight) > width:
        last = last[:-2] + "..." if not last.endswith("...") else (
            last[:-4] + "...")
    lines[-1] = last
    return lines


def _seg_hits_box(p, q, box, pad=0.0) -> bool:
    """Does the segment p-q touch `box` (x0, y0, x1, y1)? Liang-Barsky."""
    x0, y0, x1, y1 = box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad
    dx, dy = q[0] - p[0], q[1] - p[1]
    t0, t1 = 0.0, 1.0
    for pp, qq in ((-dx, p[0] - x0), (dx, x1 - p[0]),
                   (-dy, p[1] - y0), (dy, y1 - p[1])):
        if abs(pp) < 1e-9:
            if qq < 0:
                return False
        else:
            t = qq / pp
            if pp < 0:
                t0 = max(t0, t)
            else:
                t1 = min(t1, t)
            if t0 > t1:
                return False
    return True


def _seg_pt_dist(p, q, c) -> float:
    dx, dy = q[0] - p[0], q[1] - p[1]
    L2 = dx * dx + dy * dy
    t = 0.0 if L2 < 1e-9 else max(0.0, min(1.0, (
        (c[0] - p[0]) * dx + (c[1] - p[1]) * dy) / L2))
    return _math.hypot(p[0] + t * dx - c[0], p[1] + t * dy - c[1])


def _segs_cross(a, b, c, d) -> bool:
    def o(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    return (o(a, b, c) * o(a, b, d) < 0) and (o(c, d, a) * o(c, d, b) < 0)


def _tag_holes(sh, holes: list, outline: tuple, obstacles: list) -> list:
    """Numbers every hole of one view OUTSIDE the part's outline, the way a
    draughtsman does: the tag (same H-number as the hole table) sits in a
    clear lane above or left of the view, and a thin leader runs from it to
    the hole's rim. `holes` = [(tag, cx, cy, r)] in page px; `outline` =
    (left, top, right, bottom) of the drawn view; `obstacles` = boxes a tag
    must stay off (view title, dimension lines). A tag never lands on the
    outline, another tag, an obstacle, or its leader on another hole or
    leader. Returns the tag boxes placed (for callers/tests)."""
    left, top, right, bottom = outline
    size = 11.5
    placed: list = []                 # tag boxes
    leaders: list = []                # ((x0,y0),(x1,y1))
    fence = (left - 3, top - 3, right + 3, bottom + 3)

    def candidates(tag_w, cx, cy):
        h = 13.0
        out = []
        for tier in (0, 1):                      # lanes above the view
            ty = top - 11 - tier * 16
            for k in range(0, 60):
                for sgn in ((1,) if k == 0 else (1, -1)):
                    tx = cx + sgn * k * 5
                    if left - 44 <= tx <= right + 4:
                        out.append((tx, ty, (tx, ty + h / 2), tier,
                                    k * 5))
        lx = left - 10 - tag_w / 2               # lane left of the view
        for k in range(0, 80):
            for sgn in ((1,) if k == 0 else (1, -1)):
                ty = cy + sgn * k * 5
                if top - 4 <= ty <= bottom + 4:
                    out.append((lx, ty, (lx + tag_w / 2, ty), 0, k * 5))
        return out

    circles = [(h[1], h[2], h[3]) for h in holes]

    def circle_hit(box) -> bool:
        return any(_seg_hits_box((c[0], c[1]), (c[0], c[1]),
                                 box, pad=c[2] + 1.5) for c in circles)

    # Holes nearest the top-left corner first: they get the short leaders,
    # the rest fan out behind them.
    for tag, cx, cy, r in sorted(holes, key=lambda h: h[1] + 1.2 * h[2]):
        tw = sh.measure(tag, size, "bold") + 4
        others = [h for h in holes if h[0] != tag]
        best = None
        for tx, ty, anchor, tier, off in candidates(tw, cx, cy):
            box = (tx - tw / 2, ty - 6.5, tx + tw / 2, ty + 6.5)
            if _boxes_overlap(box, fence, 0):
                continue
            if any(_boxes_overlap(box, o, 1.0) for o in obstacles):
                continue
            if any(_boxes_overlap(box, o, 2.0) for o in placed):
                continue
            if any(_seg_hits_box(l[0], l[1], box) for l in leaders):
                continue
            ang = _math.atan2(anchor[1] - cy, anchor[0] - cx)
            rim = (cx + r * _math.cos(ang), cy + r * _math.sin(ang))
            if any(_seg_hits_box(anchor, rim, o) for o in placed):
                continue
            if any(_seg_pt_dist(anchor, rim, (o[1], o[2])) < o[3] + 2
                   for o in others):
                continue                  # would run through another hole
            crossings = sum(_segs_cross(anchor, rim, l[0], l[1])
                            for l in leaders)
            score = (_math.hypot(anchor[0] - rim[0], anchor[1] - rim[1])
                     + tier * 10 + off * 0.2 + crossings * 40)
            if best is None or score < best[0]:
                best = (score, tx, ty, box, (anchor, rim), rim)
        if best is None:
            # No clear lane (a very crowded view): beside the hole itself,
            # off every other circle, tag and leader -- still numbered.
            for dist in (r + 10, r + 16, r + 24, r + 34, r + 46):
                for deg in range(-90, 270, 20):
                    tx = cx + dist * _math.cos(_math.radians(deg))
                    ty = cy + dist * _math.sin(_math.radians(deg))
                    box = (tx - tw / 2, ty - 6.5, tx + tw / 2, ty + 6.5)
                    if (not any(_boxes_overlap(box, o, 2.0) for o in placed)
                            and not circle_hit(box)
                            and not any(_seg_hits_box(l[0], l[1], box)
                                        for l in leaders)
                            and not any(_boxes_overlap(box, o, 1.0)
                                        for o in obstacles)):
                        best = (0, tx, ty, box, None, None)
                        break
                if best:
                    break
        if best is None:
            # Last resort: the nearest free paper anywhere around the view,
            # even touching a hole's rim -- a hole is never left unnumbered.
            spots = sorted(((px, py) for px in range(int(left - 44),
                                                     int(right + 8), 6)
                            for py in range(int(top - 40), int(bottom + 6), 6)),
                           key=lambda q: _math.hypot(q[0] - cx, q[1] - cy))
            for tx, ty in spots:
                box = (tx - tw / 2, ty - 6.5, tx + tw / 2, ty + 6.5)
                if (not any(_boxes_overlap(box, o, 1.0) for o in placed)
                        and not any(_boxes_overlap(box, o, 1.0)
                                    for o in obstacles)):
                    best = (0, tx, ty, box, None, None)
                    break
        if best is None:
            continue
        _sc, tx, ty, box, seg, rim = best
        placed.append(box)
        if seg:
            leaders.append(seg)
            sh.line(seg[0][0], seg[0][1], rim[0], rim[1], w=0.7,
                    color="#1a5fb4")
            sh.circle(rim[0], rim[1], 1.6, fill="#1a5fb4", stroke="#1a5fb4",
                      sw=0.5)
        sh.text(tx, ty + 4, tag, size=size, anchor="middle", weight="bold",
                fill="#1a5fb4")
    return placed


# The axis each view looks along, and the face names at its low / high end
# (the front view looks from -Y, the top view from +Z, the side from +X).
_FACE_AXIS = {"FRONT VIEW": (1, "Front", "Back"),
              "TOP VIEW": (2, "Bottom", "Top"),
              "SIDE VIEW": (0, "Left", "Right")}
_ORIGIN_RED = "#c01c28"


def _part_bounds(shape) -> tuple[tuple, tuple]:
    """(lowest X, Y, Z), (highest X, Y, Z) of the part."""
    bb = shape.BoundingBox()
    return ((float(bb.xmin), float(bb.ymin), float(bb.zmin)),
            (float(bb.xmax), float(bb.ymax), float(bb.zmax)))


def _face_word(h: dict, lo: tuple, hi: tuple) -> str:
    """The face a hole opens on, by where its centre sits along the axis its
    view looks down: the nearer end of the part. A through hole opens on
    both, so both are named ("Left/Right")."""
    axis, low, high = _FACE_AXIS.get(h.get("view", ""), (None, "", ""))
    if axis is None:
        return "-"
    if h.get("through"):
        return f"{low}/{high}"
    c = float(h["axis_pt"][axis])
    return low if c - lo[axis] <= hi[axis] - c else high


def _origin_mark(sh, x: float, y: float) -> None:
    """A small red cross in a circle: X, Y, Z = 0 for the hole table."""
    sh.circle(x, y, 4.5, stroke=_ORIGIN_RED, sw=1.2)
    sh.line(x - 7, y, x + 7, y, w=1, color=_ORIGIN_RED)
    sh.line(x, y - 7, x, y + 7, w=1, color=_ORIGIN_RED)


def _depth_words(h: dict) -> str:
    if h.get("through"):
        return "Through"
    if h.get("depth_mm"):
        return f"{h['depth_mm']:.2f} deep"
    return "-"


def _wrap_words(sh, text: str, size: float, width: float,
                sep: str = ", ") -> list[str]:
    """`text` split at `sep` into lines no wider than `width`."""
    lines, cur = [], ""
    for part in text.split(sep):
        trial = f"{cur}{sep}{part}" if cur else part
        if cur and sh.measure(trial, size) > width:
            lines.append(cur + sep.rstrip())
            cur = part
        else:
            cur = trial
    lines.append(cur)
    return lines


def _grid(sh, x: float, y: float, heads: list, rows: list, aligns: str,
          max_w: float, size: float = 11.5, wrap_col: int = -1,
          tag_col: int = -1) -> float:
    """A ruled table, top-left at (x, y), sized to its content and never
    wider than `max_w`: a shaded header, light stripes on every other row,
    text columns ("l" in `aligns`) left-aligned and numbers ("r")
    right-aligned. `wrap_col` may run onto more lines (split at commas);
    `tag_col` is drawn in the hole-tag blue. Returns the height."""
    pad = 8
    n = len(heads)
    while True:
        widths = [max([sh.measure(heads[i], size, "bold")]
                      + [sh.measure(r[i], size) for r in rows]) + 2 * pad
                  for i in range(n)]
        if wrap_col >= 0 and sum(widths) > max_w:
            rest = sum(w for i, w in enumerate(widths) if i != wrap_col)
            widths[wrap_col] = max(max_w - rest,
                                   sh.measure(heads[wrap_col], size, "bold")
                                   + 2 * pad)
        if sum(widths) <= max_w or size <= 8:
            break
        size -= 0.5
    cells = [[(_wrap_words(sh, c, size, widths[i] - 2 * pad)
               if i == wrap_col else [c]) for i, c in enumerate(r)]
             for r in rows]
    line_h = size + 5
    row_hs = [max(len(c) for c in r) * line_h + 5 for r in cells]
    head_h = size + 12
    tw, th = sum(widths), head_h + sum(row_hs)
    sh.rect(x, y, tw, head_h, stroke="#555", fill="#e9ecef", sw=1)
    ry = y + head_h
    for k, rh in enumerate(row_hs):
        if k % 2:
            sh.rect(x, ry, tw, rh, stroke="#f6f7f9", fill="#f6f7f9", sw=1)
        if k:
            sh.line(x, ry, x + tw, ry, w=0.5, color="#c8ccd2")
        ry += rh
    sh.rect(x, y, tw, th, stroke="#555", sw=1.2)
    cx = x
    for i, wdt in enumerate(widths):
        if i:
            sh.line(cx, y, cx, y + th, w=0.6, color="#9aa0a6")
        left = aligns[i] == "l"
        tx = cx + pad if left else cx + wdt - pad
        anchor = "start" if left else "end"
        sh.text(tx, y + head_h - 8, heads[i], size=size, weight="bold",
                anchor=anchor)
        ry = y + head_h
        for k, r in enumerate(cells):
            for j, ln in enumerate(r[i]):
                sh.text(tx, ry + (j + 1) * line_h - 1, ln, size=size,
                        anchor=anchor,
                        weight="bold" if i == tag_col else "normal",
                        fill="#1a5fb4" if i == tag_col else "#111")
            ry += row_hs[k]
        cx += wdt
    return th


def _hole_table(sh, x: float, y: float, named: list, max_w: float,
                origin=(0.0, 0.0, 0.0), top=None) -> float:
    """The per-part hole schedule, drawn top-left at (x, y), never wider
    than `max_w`; returns its whole height. Three parts:

      1. one row per hole: its tag, size, depth ("Through" or "N deep"),
         the face it opens on (Front/Back, Top/Bottom, Left/Right; both for
         a through hole) and its centre, measured from the part's corner
         marked in red on each view (`origin`; `top` is the far corner)
      2. two plain lines saying how to read X, Y, Z and FACE
      3. SAME HOLES: each size and depth once, how many, and which tags --
         what a machinist sets a drill up for."""
    hi = top if top is not None else origin
    rows = []
    for h in named:
        p = h["axis_pt"]
        rows.append([h["tag"], f"{h['dia_mm']:.2f}", _depth_words(h),
                     _face_word(h, origin, hi) if top is not None else "-",
                     f"{p[0] - origin[0]:.2f}", f"{p[1] - origin[1]:.2f}",
                     f"{p[2] - origin[2]:.2f}"])
    h1 = _grid(sh, x, y, ["HOLE", "Ø DIA", "DEPTH", "FACE", "X", "Y", "Z"],
               rows, "lrllrrr", max_w, tag_col=0)
    ny = y + h1 + 18
    note = ("X, Y, Z: centre of each hole, measured from the corner marked "
            "in red on each view. FACE: the side of the part the hole opens on.")
    for ln in _wrap_words(sh, note, 10.5, max_w, sep=" "):
        sh.text(x, ny, ln, size=10.5, fill="#555")
        ny += 15
    groups: dict = {}
    for h in named:
        key = (h["dia_mm"], _depth_words(h))
        groups.setdefault(key, []).append(h["tag"])
    order = sorted(groups, key=lambda k: (-k[0], k[1]))
    summary = [[str(len(groups[k])), f"{k[0]:.2f}", k[1],
                ", ".join(groups[k])] for k in order]
    sy = ny + 16
    sh.text(x, sy, "SAME HOLES", size=12, weight="bold")
    h2 = _grid(sh, x, sy + 8, ["QTY", "Ø DIA", "DEPTH", "HOLES"], summary,
               "rrll", max_w, wrap_col=3)
    return (sy + 8 + h2) - y


def _draw_part(sh: _Sheet, index: int, part: dict, shape, mode: str,
               file_name: str = "") -> None:
    """One part's band: caption and isometric on the left, front over top in
    the middle, side over the per-hole schedule on the right — the layout
    of the hand-made sheet, and of the sheet the image model used to draw.

    Every real hole is tagged (H1, H2, ...) and pointed at with a leader
    arrow on whichever view shows it as a circle, the way a customer's own
    hole-callout drawing does it (seen on a real sample, step_file_demo/
    PET_CORE_TEST_B.STEP's own PDF: every hole individually tagged with an
    arrow). _named_holes does the tagging; _place_label (already used the
    same way for the flat pattern's own diameter callouts) routes each tag
    clear of the view's own geometry and of every other tag already placed,
    so a tight cluster of holes still reads instead of overlapping."""
    M, W = sh.M, sh.W
    y0 = sh.y
    ext = _extents(shape)
    origin, far = _part_bounds(shape)
    named = _named_holes(shape)
    by_view: dict[str, list] = {}
    for h in named:
        by_view.setdefault(h["view"], []).append(h)
    col1, col2, col3 = M, 400, 830
    vw, vh = 350, 230                 # each view's box
    # One scale for all three views of a part, so the front's width and the
    # top's width are the same line — and never larger than the box allows.
    pad = 1.0
    # Each view keeps a lane of clear paper left of and above its part for
    # the hole tags (see _tag_holes), so the part is scaled into the box
    # less that lane.
    aw, ah = vw - 2 * 44, vh - 56
    scale = min(aw / (ext["x"] + pad), aw / (ext["y"] + pad),
                ah / (ext["y"] + pad), ah / (ext["z"] + pad),
                6.0)                  # never blow a tiny part up past 6 px/mm
    scale = max(scale, 0.05)

    # ── caption + isometric ───────────────────────────────────────────
    cap = _wrap_text(sh, f"{index}) {_part_title(part, file_name).upper()}"
                     " — 1 NOS", 19, col2 - col1 - 24, "bold")
    for k, ln in enumerate(cap):
        sh.text(col1, y0 + 22 + k * 22, ln, size=19, weight="bold")
    cy_ = y0 + 22 + (len(cap) - 1) * 22
    stock = (f"t≈{part['thickness_mm']:.2f} mm SHEET" if mode == "metal"
             else f"wall≈{part['thickness_mm']:.2f} mm")
    sh.text(col1 + 10, cy_ + 22, stock, size=13, fill="#333")
    iso_top = cy_ + 38
    iso = _project(shape, (1, -1.2, 1))
    if iso:
        xmin, xmax, ymin, ymax = iso["bb"]
        s_iso = min(300 / max(xmax - xmin, 1e-6), 240 / max(ymax - ymin, 1e-6),
                    scale * 0.85)
        sh.view(iso, col1, iso_top, s_iso, 320, 250)

    # ── front over top ────────────────────────────────────────────────
    y_front = y0 + 30
    y_top = y_front + vh + 70
    y_side = y_front
    boxes = {"FRONT VIEW": (col2, y_front), "TOP VIEW": (col2, y_top),
             "SIDE VIEW": (col3, y_side)}
    bottom_used = y_top + vh + 40
    for title, n, xdir, (ax_w, ax_h) in _VIEWS:
        bx, by = boxes[title]
        sh.text(bx + vw / 2, by - 8, title, size=13, anchor="middle",
                weight="bold", fill="#222")
        proj = _project(shape, n, xdir)
        if not proj:
            sh.text(bx + vw / 2, by + vh / 2, "(view could not be drawn)",
                    size=12, anchor="middle", fill="#8a9098")
            continue
        left, top, right, bottom = sh.view(proj, bx, by, scale, vw, vh)
        sh.dim_h(left, right, bottom + 24, ext[ax_w])
        sh.dim_v(top, bottom, right + 26, ext[ax_h], label_above=True)
        if named:                     # X, Y, Z = 0 for the hole table
            xmin, _xmax, _ymin, ymax = proj["bb"]
            o = dict(zip("xyz", origin))
            _origin_mark(sh, left - xmin * scale + o[ax_w] * scale,
                         top + ymax * scale - o[ax_h] * scale)

        # ── tag + leader for every hole this view shows as a circle,
        # the tag outside the outline and clear of the dimension lines ───
        xmin, _xmax, _ymin, ymax = proj["bb"]
        tx0, ty0 = left - xmin * scale, top + ymax * scale
        pts = []
        for h in by_view.get(title, []):
            u = float(h["axis_pt"][_AXIS_INDEX[ax_w]])
            w_ = float(h["axis_pt"][_AXIS_INDEX[ax_h]])
            pts.append((h["tag"], tx0 + u * scale, ty0 - w_ * scale,
                        max(h["dia_mm"] / 2 * scale, 1.3)))
        if pts:
            tw_ = sh.measure(title, 13, "bold")
            _tag_holes(sh, pts, (left, top, right, bottom), [
                (bx + vw / 2 - tw_ / 2 - 2, by - 22, bx + vw / 2 + tw_ / 2 + 2,
                 by - 4),                                  # the view's title
                (left - 8, bottom + 6, right + 8, bottom + 40),   # width dim
                (right + 6, top - 36, right + 64, bottom + 40),   # height dim
            ])

    # ── per-hole schedule under the side view ───────────────────────────
    ty = y_side + vh + 70
    tx = col3
    sh.text(tx, ty - 8, f"HOLE TABLE ({len(named)})" if named else "HOLES",
            size=13, weight="bold")
    if named:
        sh.text(W - M, ty - 8, "all sizes in mm", size=11, anchor="end",
                fill="#555")
        table_h = _hole_table(sh, tx, ty, named, W - M - tx, origin, far) + 8
    else:
        sh.text(tx, ty + 14, "no holes", size=13, fill="#555")
        table_h = 30
    # weight lines, under the isometric
    wy = iso_top + 262
    sh.text(col1 + 10, wy, f"volume {part['volume_cm3']:.2f} cm3", size=11.5,
            fill="#444")
    lines, cur = [], ""
    for item in _weights(part['volume_cm3'], mode, part.get('material')).split(" · "):
        trial = f"{cur}  /  {item}" if cur else item
        if cur and sh.measure(trial, 11.5) > col2 - col1 - 34:
            lines.append(cur)
            cur = item
        else:
            cur = trial
    lines.append(cur)
    for k, ln in enumerate(lines):
        sh.text(col1 + 10, wy + 17 * (k + 1), ln, size=11.5, fill="#444")
    wy += 17 * len(lines)

    band_bottom = max(bottom_used, ty + table_h + 10, wy + 70)
    sh.line(M, band_bottom, W - M, band_bottom, w=1.2, color="#222")
    sh.y = band_bottom + 22


def _cluster(values: list[float], tol: float = 1.0) -> list[float]:
    """Nearby numbers merged into one representative value each — so ten
    holes down one row read as one dimension line, the way a draughtsman
    would, not ten near-duplicate ones stacked on each other."""
    out: list[float] = []
    for v in sorted(values):
        if out and v - out[-1] <= tol:
            continue
        out.append(v)
    return out


_CHAIN_MAX_STOPS = 9      # 0, up to 7 interior stops, and the far edge


def _chain_points(values: list[float], span: float, min_gap: float = 0.5
                  ) -> list[float] | None:
    """The stops a dimension CHAIN runs between: 0, every clustered
    feature position, and the far edge — so what gets drawn is the GAP
    between one feature and the next (26.5 -> 90.5 -> 50 -> 3.5, summing
    to the whole), the way the reference sheet dimensions it, not each
    feature's bare distance from a datum that a reader has to subtract by
    hand to find the distance between two holes.

    Both edges (0 and `span`) always survive thinning, even when the
    nearest real feature sits within `min_gap` of one — dropping the
    edge itself, which an earlier version did, silently shortened the
    whole chain (it stopped 2 mm short of the part's own measured
    height, on a real job, because the last vent hole happened to sit
    just inside that tolerance of the top edge). When a feature is too
    close to an edge to get its own segment, the FEATURE is the one that
    gives way, folded into the edge segment instead.

    None when there would be more stops than a chain can show without
    the labels running into each other regardless of clustering — a
    ventilation grille's slot row, not a handful of mounting holes; the
    caller falls back to leaving it undimensioned rather than drawing an
    unreadable comb of digits."""
    pts = sorted(set(round(v, 2) for v in values))
    pts = [p for p in pts if min_gap < p < span - min_gap]
    thinned = [0.0]
    for p in pts:
        if p - thinned[-1] > min_gap:
            thinned.append(p)
    span = round(span, 2)
    if thinned[-1] >= span - min_gap:
        thinned[-1] = span
    else:
        thinned.append(span)
    if len(thinned) > _CHAIN_MAX_STOPS:
        return None
    return thinned


def _label_box(x: float, y: float, text: str, size: float,
              anchor: str) -> tuple:
    """A red callout's approximate footprint in page pixels — not exact
    font metrics (those are a drawing-time concern, resolved separately
    by each backend), just consistent enough to catch the real collision
    this exists for: two different features' labels landing in the same
    few pixels on a real generated job (a hole's diameter and a small
    cutout's size, both placed 'beside their own shape' with no idea the
    other one was there)."""
    w = 0.58 * size * len(text)
    h = size * 1.15
    if anchor == "middle":
        x -= w / 2
    return (x, y - h * 0.82, x + w, y + h * 0.18)


def _boxes_overlap(a: tuple, b: tuple, pad: float = 1.5) -> bool:
    return not (a[2] + pad < b[0] or b[2] + pad < a[0]
               or a[3] + pad < b[1] or b[3] + pad < a[1])


def _place_label(anchor_pt: tuple, default_pt: tuple, text: str,
                 size: float, anchor_mode: str, placed: list) -> tuple:
    """Where a callout actually lands: flush at its own feature's default
    spot when nothing else claims that ground, pushed further out along
    a leader line -- first straight along the same direction, then
    fanned out to other compass directions -- the first time it would
    collide with a label already placed. `placed` collects every label's
    box as it is resolved, so each new one avoids every earlier one, not
    just its own immediate neighbour. Returns (x, y, needed_a_leader)."""
    ax, ay = anchor_pt
    dx0, dy0 = default_pt[0] - ax, default_pt[1] - ay
    dist = max(_math.hypot(dx0, dy0), 1.0)
    ux, uy = dx0 / dist, dy0 / dist
    tried = [(ax + ux * dist * m, ay + uy * dist * m)
             for m in (1.0, 2.2, 3.6, 5.2, 7.0)]
    for deg in (45, -45, 90, -90, 135, -135, 180):
        rad = _math.radians(deg)
        rux = ux * _math.cos(rad) - uy * _math.sin(rad)
        ruy = ux * _math.sin(rad) + uy * _math.cos(rad)
        tried.append((ax + rux * dist * 3.2, ay + ruy * dist * 3.2))
    for i, (cx, cy) in enumerate(tried):
        box = _label_box(cx, cy, text, size, anchor_mode)
        if not any(_boxes_overlap(box, b) for b in placed):
            placed.append(box)
            return cx, cy, i > 0
    # Nothing tried was clear -- every real feature still gets a number
    # rather than being silently dropped; the furthest straight-line try
    # is the least crowded of the ones already checked.
    cx, cy = tried[4]
    placed.append(_label_box(cx, cy, text, size, anchor_mode))
    return cx, cy, True


_CROWD = 8   # a repeated pattern at or past this count tags as one GROUP


def _flat_named_holes(flat: dict) -> tuple[list[str], dict[float, int]]:
    """Tags for flat["holes"], aligned one-for-one with that list (same
    index, same order) so the cutting drawing and the AI prompt can never
    disagree about which hole "H5" means — both read this one function,
    not two separate tagging schemes. Also returns the per-diameter count,
    which both callers need anyway (the drawing's crowd check, the
    prompt's group note).

    Tag order is reading order (top row first, left to right), computed
    separately from the alignment above. A repeated pattern at or past
    _CROWD gets one GROUP tag ("G1") shared by every hole of that one
    diameter instead of its own tag each — found live on a real part
    (Assem1.STEP's top panel has an 18-hole Ø3 vent row): eighteen
    individual leader arrows crossing a space that size read as noise,
    not information, on the drawing this was built to fix for."""
    holes = flat["holes"]
    counts: dict[float, int] = {}
    for h in holes:
        counts[h["dia_mm"]] = counts.get(h["dia_mm"], 0) + 1
    order = sorted(range(len(holes)), key=lambda i: (-holes[i]["y"], holes[i]["x"]))
    group_tags: dict[float, str] = {}
    tags: list[str] = [""] * len(holes)
    rank = 0
    for idx in order:
        dia = holes[idx]["dia_mm"]
        if counts[dia] >= _CROWD:
            if dia not in group_tags:
                rank += 1
                group_tags[dia] = f"G{rank}"
            tags[idx] = group_tags[dia]
        else:
            rank += 1
            tags[idx] = f"H{rank}"
    return tags, counts


def _draw_flat_pattern(sh: _Sheet, index: int, part: dict, shape,
                       with_isometric: bool = True, file_name: str = "") -> None:
    """The section a shop-floor worker actually reads: the flat sheet a
    cutting list quotes from, on its own — not folded into a table of
    figures they have to cross-reference. Every hole carries its own
    diameter right beside it, and its position is dimensioned from the
    panel's own edges, the way the customer's own reference sheet does
    it — because the person cutting this is not assumed to be someone
    who already knows to go look a code up in a legend.

    `with_isometric=False` drops the isometric column and gives the flat
    pattern the whole page width instead — the per-part cutting image
    _render_flat_image builds, where a 3D reference view is not the
    point and the extra width means a bigger, clearer drawing."""
    flat = part["flat"]
    M, W = sh.M, sh.W
    y0 = sh.y
    fw, fh = flat["flat_size_mm"]

    sh.text(M, y0 + 22, f"{index}) {_part_title(part, file_name).upper()}", size=19,
            weight="bold")
    sh.text(M + 10, y0 + 44,
            f"{fw:.2f} x {fh:.2f} x {part['thickness_mm']:.2f} mm "
            f"{_material_word(part, 'metal').lower()} — 1 nos",
            size=13, fill="#333")
    y0 += 56

    # ── two clearly separated sections, side by side (or one, full width
    # and full height, when there is no isometric column to share the
    # page with — a standalone cutting image gets the whole page, not
    # just the corner the combined sheet's layout would give it) ───────
    split = (W - M - 340) if with_isometric else (W - M)
    box_h_avail = 340 if with_isometric else 560
    if with_isometric:
        sh.text((M + split) / 2, y0 + 14, "FLAT PATTERN", size=14,
                anchor="middle", weight="bold", fill="#222")
        sh.text((split + 20 + W - M) / 2, y0 + 14, "ISOMETRIC", size=14,
                anchor="middle", weight="bold", fill="#222")
        sh.line(split + 10, y0, split + 10, y0 + 420, w=1, color="#ccc")

    # Reserve a dimensioning margin on the top and left of the outline for
    # the position CHAIN — one row/column, the width a dim_h/dim_v span
    # needs, not the several staggered rows an earlier version needed to
    # keep individual absolute-position labels from overlapping. A chain
    # only ever has one label per gap, in one line, so it needs less room
    # than that did, not more — even though it says more.
    # The panel's own outline carries real dimensioned geometry too -- a
    # stepped or notched corner, not just where holes sit -- so its own
    # vertices join the same chain a hole position would, the way the
    # reference sheet dimensions a step in the edge exactly like it
    # dimensions a hole: a gap on the same line, not a shape left to be
    # read off the drawing by eye.
    outline_x = [x for poly in flat["panels"] for x, _y in poly]
    outline_y = [y for poly in flat["panels"] for _x, y in poly]
    pos_x = _cluster([h["x"] for h in flat["holes"]] + outline_x)
    pos_y = _cluster([h["y"] for h in flat["holes"]] + outline_y)
    top_margin = 34 if pos_x else 0
    left_margin = 46 if pos_y else 0

    box_w, box_h = split - M - left_margin - 10, box_h_avail - top_margin
    scale = min(box_w / max(fw, 1), box_h / max(fh, 1), 6.0)
    scale = max(scale, 0.05)
    x0 = M + left_margin
    y_top = y0 + 34 + top_margin
    left, top, right, bottom = x0, y_top, x0 + fw * scale, y_top + fh * scale

    def X(x):
        return left + x * scale

    def Y(y):
        return bottom - y * scale             # model y up, svg y down

    for poly in flat["panels"]:
        sh.polygon([(X(x), Y(y)) for x, y in poly], sw=1.2)
    # A window cut into a panel, or a slot -- anything that is not a plain
    # round hole -- drawn as its own real outline, filled white so it
    # reads as an opening rather than a second panel sitting on top, with
    # its own width x height labelled the way the reference sheet marks
    # its 46 x 46 square: a size on the drawing, not just a shape.
    #
    # One label per DISTINCT size, the same rule the hole diameters
    # already follow, and for the same reason: a ventilation grille is
    # dozens of identically-sized rectangular cutouts, and a label on
    # every one of them is the same overlapping-digits mess a tick on
    # every hole was, just with cutouts instead of holes making it.
    #
    # Every label placed anywhere on this drawing -- a cutout's size, a
    # hole's diameter -- shares this one obstacle list, so a hole's Ø
    # and a nearby cutout's size (different features, no idea about each
    # other) cannot both land on the same few pixels, and neither can
    # land on top of a THIRD feature's own drawn shape -- both really
    # happened on a real generated job: a hole and a cutout a few mm
    # apart each labelled "beside its own shape" with no view of the
    # other, and separately a cutout's label spilling onto a different
    # nearby hole's circle. _place_label pushes whichever label loses
    # its default spot out along a thin leader line instead, the way a
    # crowded real drawing points a callout at its feature from open
    # space rather than cramming the number into occupied ground.
    #
    # Two passes, not one: every shape is drawn and registered as an
    # obstacle FIRST, so that when cutout and hole labels are placed
    # second, each one already knows about every shape on the page --
    # not just the ones drawn earlier in a single combined pass, which
    # is what let a cutout's label miss a hole that was only drawn
    # (and only became an obstacle) afterwards.
    label_boxes: list = []
    labelled_cutout_sizes: set[tuple] = set()
    cutouts_to_label = []
    for poly in flat.get("cutouts", []):
        pts = [(X(x), Y(y)) for x, y in poly]
        sh.polygon(pts, fill="#fff")
        pxs, pys = [p[0] for p in pts], [p[1] for p in pts]
        label_boxes.append((min(pxs), min(pys), max(pxs), max(pys)))
        cxs = [p[0] for p in poly]
        cys = [p[1] for p in poly]
        cw, ch = max(cxs) - min(cxs), max(cys) - min(cys)
        key = (round(cw, 1), round(ch, 1))
        if key in labelled_cutout_sizes:
            continue
        labelled_cutout_sizes.add(key)
        cutouts_to_label.append((cw, ch, cxs, cys))
    for bl in flat["bend_lines"]:
        sh.line(X(bl["x1"]), Y(bl["y1"]), X(bl["x2"]), Y(bl["y2"]),
                w=0.8, color="#b33", dash="4,3")

    # Every real hole gets its own tag (H1, H2, ...) — or, past _CROWD
    # repeats of one diameter, one shared group tag — the same tags
    # _flat_named_holes hands to the AI prompt, so a customer's own
    # hole-callout PDF (step_file_demo/PET_CORE_TEST_B.STEP's own: every
    # hole individually tagged with an arrow) has a real match here too,
    # and "H5" on the drawing is "H5" in the answer, never two different
    # holes with the same name.
    hole_tags, counts = _flat_named_holes(flat)
    labelled_groups: set[float] = set()
    holes_to_label = []
    for i, h in enumerate(flat["holes"]):
        r = max(h["dia_mm"] / 2 * scale, 1.3)
        cx, cy = X(h["x"]), Y(h["y"])
        sh.circle(cx, cy, r)
        label_boxes.append((cx - r, cy - r, cx + r, cy + r))
        if counts[h["dia_mm"]] >= _CROWD:
            if h["dia_mm"] in labelled_groups:
                continue
            labelled_groups.add(h["dia_mm"])
        holes_to_label.append((cx, cy, r, h["dia_mm"], hole_tags[i]))

    # A window cut into a panel, or a slot -- anything that is not a
    # plain round hole -- gets its own width x height labelled the way
    # the reference sheet marks its 46 x 46 square: a size on the
    # drawing, not just a shape.
    for cw, ch, cxs, cys in cutouts_to_label:
        text = f"{cw:.2f} x {ch:.2f}"
        if cw * scale > 60 and ch * scale > 20:
            # Room for the label inside the opening itself -- never
            # crowded enough in practice to need a leader, but still
            # registered so a later label does not land on top of it.
            x_mid, y_mid = (min(cxs) + max(cxs)) / 2, (min(cys) + max(cys)) / 2
            xm, ym = X(x_mid), Y(y_mid)
            sh.text(xm, ym, text, size=9.5, anchor="middle", fill="#a33")
            label_boxes.append(_label_box(xm, ym, text, 9.5, "middle"))
        else:
            # Too small to hold its own label without the text spilling
            # out past the shape (a corner relief a few mm across) — put
            # it beside the cutout instead, the same convention a small
            # hole's own diameter label already uses.
            anchor_pt = (X(max(cxs)), Y(min(cys)))
            lx, ly, leadered = _place_label(
                anchor_pt, (anchor_pt[0] + 3, anchor_pt[1] - 2), text, 9.5,
                "start", label_boxes)
            if leadered:
                sh.line(anchor_pt[0], anchor_pt[1], lx, ly, w=0.6,
                       color="#a33")
            sh.text(lx, ly, text, size=9.5, fill="#a33")

    # Every hole individually tagged and pointed at, not grouped by size —
    # "which hole do you mean" always has a real answer on this drawing.
    # Except a crowded repeated pattern (see _CROWD above), tagged once as
    # a group — "Gn Ø.. x N" — pointed at its first instance only.
    for cx, cy, r, dia, tag in holes_to_label:
        text = (f"{tag} Ø{dia:g} x {counts[dia]}" if tag.startswith("G")
                else f"{tag} Ø{dia:g}")
        lx, ly, leadered = _place_label(
            (cx, cy), (cx + r + 16, cy - r - 10), text, 9.5, "start",
            label_boxes)
        if leadered:
            sh.line(lx, ly, cx, cy, w=0.6, color="#1a5fb4")
        sh.arrow(cx, cy, cx - lx, cy - ly)
        sh.text(lx, ly, text, size=9.5, weight="bold", fill="#1a5fb4")

    # Position dimensions as a CHAIN — the gap from the edge to the first
    # feature, then feature to feature, then the last feature to the far
    # edge — each its own little arrowed span, the way the reference
    # sheet's own "26.5 / 90.5 / 50 / 3.5" reads: distances BETWEEN
    # things, not each thing's bare distance from a datum a reader has to
    # subtract by hand to get the distance between two holes.
    #
    # Clustered a second time here, in PIXEL space at this part's actual
    # scale — the first pass (in mm, sizing the margin above) can leave
    # two stops only a few pixels apart on a small part or a tight hole
    # pattern (a ventilation grille's slots, a dozen positions in 60 mm),
    # and the mm tolerance that is fine for one part is too fine for a
    # smaller one at a different scale.
    #
    # The tolerance is derived straight from _Sheet.NARROW, dim_h/dim_v's
    # own threshold for pushing a span's arrows and label outward instead
    # of fitting them inside it — so every surviving segment clears that
    # threshold by construction, rather than being clustered by an
    # unrelated pixel figure and then separately checked (and dropped
    # wholesale) against it. One span pushed outward reads fine; two
    # narrow spans next to each other push their overflow labels into
    # each other, which built-by-construction ones never do.
    min_px = _Sheet.NARROW + 8
    chain_x = _chain_points(pos_x, fw, min_gap=max(1.0, min_px / scale))
    chain_y = _chain_points(pos_y, fh, min_gap=max(1.0, min_px / scale))

    row_x, col_y = y0 + 34, x0 - 30
    skipped_axis = False
    if chain_x:
        for a, b in zip(chain_x, chain_x[1:]):
            sh.dim_h(X(a), X(b), row_x, b - a)
    else:
        skipped_axis = True
    if chain_y:
        for a, b in zip(chain_y, chain_y[1:]):
            sh.dim_v(Y(b), Y(a), col_y, b - a)
    else:
        skipped_axis = True

    sh.dim_h(left, right, bottom + 24, fw)
    sh.dim_v(top, bottom, right + 26, fh)

    # ── isometric, in its own clearly separated column ──────────────────
    bottom_edge = bottom
    if with_isometric:
        iso_x, iso_w = split + 30, W - M - split - 30
        iso = _project(shape, (1, -1.2, 1)) if shape is not None else None
        if iso:
            xmin, xmax, ymin, ymax = iso["bb"]
            s_iso = min(iso_w / max(xmax - xmin, 1e-6),
                       260 / max(ymax - ymin, 1e-6))
            sh.view(iso, iso_x, y_top, s_iso, iso_w, 260)
        else:
            sh.text(iso_x + iso_w / 2, y_top + 120,
                    "(view could not be drawn)", size=12, anchor="middle",
                    fill="#8a9098")
        bottom_edge = max(bottom_edge, y_top + 338)

    # ── hole-count summary, a quick tally under both sections — the
    # detail is already on the drawing itself; this is only "how many of
    # each size" for ordering tooling, not something that must be
    # cross-referenced to read the drawing. Material figures live here
    # too, whether or not there is an isometric column to have carried
    # them instead. ─────────────────────────────────────────────────────
    sy = max(bottom_edge + 60, y_top + 60)
    sh.text(M, sy, f"t≈{part['thickness_mm']:.2f} mm sheet · volume "
            f"{part['volume_cm3']:.2f} cm3 · {_weights(part['volume_cm3'], 'metal', part.get('material'))}",
            size=11.5, fill="#444")
    sy += 20
    rows = flat["holes"]
    if rows:
        counts: dict[float, int] = {}
        for h in rows:
            counts[h["dia_mm"]] = counts.get(h["dia_mm"], 0) + 1
        summary = "  ·  ".join(f"Ø{dia:g} x {n}"
                               for dia, n in sorted(counts.items()))
        sh.text(M, sy, f"HOLE COUNT — {summary}", size=11.5, fill="#444")
        sy += 18
    if flat.get("faces_hidden_meaningful", 0) > 0:
        sh.text(M, sy,
                f"{flat['faces_hidden_meaningful']} face(s) off the main "
                "bend chain could not be unfolded and are not shown — "
                "check this part's flat pattern against the formed model "
                "before cutting", size=11, fill="#8a6d1f")
        sy += 20
    if skipped_axis:
        sh.text(M, sy,
                "A row or column of holes here is too closely packed to "
                "dimension individually (a vent, a repeated pattern) — "
                "shown to scale on the drawing, not called out one by "
                "one.", size=11, fill="#8a6d1f")
        sy += 20

    band_bottom = sy + 10
    sh.line(M, band_bottom, W - M, band_bottom, w=1.2, color="#222")
    sh.y = band_bottom + 22


def _title_block(sh: _Sheet, report: dict) -> None:
    M, W = sh.M, sh.W
    y = sh.y
    sh.text(M, y + 16, "NOTES:", size=12.5, weight="bold")
    any_flat = any(p.get("flat") for p in report["parts"])
    flat_note = (
        f"Flat pattern shown where the bends resolve to simple folds "
        f"(K-factor {report.get('k_factor', _DEFAULT_K_FACTOR):.4f}); the "
        "3-view drawing above is still the formed part as modelled."
        if any_flat else
        "Sizes are of the FORMED part as modelled; this part's flat "
        "pattern did not resolve to simple folds and is not shown."
    )
    notes = ["All dimensions are in millimetres (mm), to two decimals.",
             flat_note,
             "Thickness is an estimate (2 x volume / surface area).",
             "Hole counts are distinct hole positions; a slot reads as two."]
    for k, n in enumerate(notes):
        sh.text(M + 14, y + 36 + k * 18, f"{k + 1}. {n}", size=12, fill="#222")
    y += 36 + len(notes) * 18 + 16
    rows = [("JOB NAME:", report["file"], "DRAWN BY:", "Prism"),
            ("MATERIAL:", (_material_word(report, report["mode"]).upper()
                           + (" SHEET" if report["mode"] == "metal" else ""))
             if report.get("material") else
             ("CRC SHEET" if report["mode"] == "metal" else "MOULDED PLASTIC"),
             "DATE:",
             _dt.date.today().strftime("%d-%m-%Y")),
            ("SCALE:", "NTS", "REMARKS:", "Measured offline by Prism — the "
                                         "STEP file never left this machine")]
    rh = 34
    sh.rect(M, y, W - 2 * M, rh * len(rows), sw=1.4)
    mid = (W + M) / 2 - 60
    for k, (a, b, c, d) in enumerate(rows):
        yy = y + k * rh
        if k:
            sh.line(M, yy, W - M, yy, w=0.8)
        sh.line(mid, yy, mid, yy + rh, w=0.8)
        sh.text(M + 12, yy + 22, a, size=11.5, fill="#444")
        sh.text(M + 140, yy + 22, b, size=15)
        sh.text(mid + 12, yy + 22, c, size=11.5, fill="#444")
        sh.text(mid + 120, yy + 22, d, size=14)
    sh.y = y + rh * len(rows) + sh.M


def _lay_out_sheet(sh, report: dict) -> None:
    """Every part's flat pattern (or formed 3-view), hole table, notes and
    title block, laid out onto `sh` — an _Sheet (SVG) or a _Canvas (PIL
    raster); this only calls the shared drawing methods, so the one
    layout serves both backends. Pure geometry and the measured figures;
    no AI."""
    o = report["overall_mm"]
    sh.text(sh.M, sh.y + 8, f"{report['file']} — measured drawing sheet",
            size=20, weight="bold")
    sh.text(sh.M, sh.y + 30,
            f"{report['mode']} moulding · assembly overall {o[0]:.2f} x "
            f"{o[1]:.2f} x {o[2]:.2f} mm · {len(report['parts'])} part(s) · "
            f"measured offline by Prism, "
            f"{_dt.date.today().strftime('%d-%m-%Y')}",
            size=13, fill="#555")
    sh.y += 56
    sh.line(sh.M, sh.y, sh.W - sh.M, sh.y, w=1.2, color="#222")
    sh.y += 22
    shapes = dict((name, s) for name, s in report.get("_shapes") or [])
    for i, part in enumerate(report["parts"], 1):
        shape = shapes.get(part["name"])
        if shape is None:
            sh.text(sh.M, sh.y + 22, f"{i}) {_part_title(part, report['file']).upper()} — "
                    f"{_caption(part, report['mode'])}", size=16, weight="bold")
            sh.text(sh.M + 10, sh.y + 44, "(no geometry to draw)", size=12,
                    fill="#8a9098")
            sh.y += 70
            continue
        # Flat pattern + isometric is the section a shop-floor worker
        # actually reads, and it is what most of these parts get: the
        # formed 3-view (_draw_part) is now only the fallback for a part
        # whose bends did not resolve to simple folds, where it is the
        # only real drawing there is to show.
        if part.get("flat"):
            _draw_flat_pattern(sh, i, part, shape, file_name=report['file'])
        else:
            _draw_part(sh, i, part, shape, report["mode"], report["file"])
    _title_block(sh, report)


def sheet_svg(report: dict) -> str:
    """The whole dimensioned sheet as one SVG string — every part's three
    views with its overall sizes on dimension lines, hole table, notes and
    title block. Pure geometry and the measured figures; no AI."""
    sh = _Sheet()
    _lay_out_sheet(sh, report)
    return sh.svg(sh.y)


def render_sheet(report: dict, out_dir: str) -> dict:
    """The whole job's deliverable images, drawn straight to PNG — no
    HTML, no SVG file, no browser: Pillow rasterises the same layout
    _Sheet would have written as SVG (_Canvas, _lay_out_sheet), the way
    Reel already draws its own frames. Two kinds of file:

      · '<model> - drawing sheet.png'         — everything: every part's
        flat pattern (or formed 3-view) and isometric, one page;
      · '<model> - <part> - flat pattern.png' — one per part that has a
        flat pattern, that part alone, full page, no isometric column —
        the image a person actually cuts from.

    Returns {"png": <everything path>, "flats": {part_name: path, ...}}.
    A part whose bends never resolved to a flat pattern has no entry in
    "flats" — there is no flat cutting image for a part that has none,
    the same honesty unfold() itself already follows."""
    os.makedirs(out_dir, exist_ok=True)
    stem = _stem(report)
    out = names(stem)
    shapes = dict((name, s) for name, s in report.get("_shapes") or [])

    sh = _Canvas()
    _lay_out_sheet(sh, report)
    png_path = os.path.join(out_dir, out["png"])
    sh.image(sh.y).save(png_path)

    # The same page as a DXF, and each flat pattern as a 1:1 cut file. A
    # DXF that cannot be written never costs the PNG (the deliverable a
    # person already relies on): it is reported, not raised.
    dxf_path, flat_dxfs, dxf_error = "", {}, ""
    try:
        dsh = _DxfSheet()
        _lay_out_sheet(dsh, report)
        dxf_path = dsh.save_dxf(dsh.y, os.path.join(out_dir, out["dxf"]))
        for i, part in enumerate(report["parts"], 1):
            if part.get("flat"):
                flat_dxfs[part["name"]] = write_flat_dxf(
                    part, os.path.join(out_dir,
                                       flat_dxf_name(stem, part["name"], i)))
    except Exception as e:                              # noqa: BLE001
        dxf_error = str(e) or e.__class__.__name__

    flats: dict[str, str] = {}
    for i, part in enumerate(report["parts"], 1):
        if not part.get("flat"):
            continue
        fsh = _Canvas()
        _draw_flat_pattern(fsh, i, part, shapes.get(part["name"]),
                           with_isometric=False, file_name=report["file"])
        fpath = os.path.join(out_dir,
                             flat_image_name(stem, part["name"], i))
        fsh.image(fsh.y).save(fpath)
        flats[part["name"]] = fpath

    return {"png": png_path, "flats": flats, "dxf": dxf_path,
            "flat_dxfs": flat_dxfs, "dxf_error": dxf_error}


def auto_brief(report: dict) -> str:
    """The prompt /step-auto hands the image agent.

    The security model lives IN the prompt: only these measured figures and
    Prism's own plain render travel to the tool — the customer's STEP file
    stays on this machine, and the brief says so out loud, so the agent
    neither asks for the model nor invents a number to fill a gap.
    """
    o = report["overall_mm"]
    lines = [
        "Draw ONE professional sheet-metal fabrication drawing sheet as a "
        "single portrait image, in the plain style of a manufacturer's "
        "hand-made dimension sheet: black line-work on white, one labelled "
        "view per part, dimension lines with arrowheads for length, width "
        "and height, hole callouts written as diameter x count, and a small "
        "title block at the bottom.",
        "",
        "Every figure below was MEASURED OFFLINE by Prism from the "
        "customer's CAD model. The model itself is confidential and is not "
        "shared — the attached image is Prism's own plain render of the "
        "parts, for view reference only.",
        "",
        f"Job: {report['file']} · {report['mode']} moulding · "
        f"assembly overall {o[0]:.2f} x {o[1]:.2f} x {o[2]:.2f} mm · "
        f"{len(report['parts'])} part(s)",
        "",
    ]
    for i, part in enumerate(report["parts"], 1):
        L, W, H = part["size_mm"]
        lines.append(f"{i}) {part['name']} — {L:.2f} x {W:.2f} x {H:.2f} mm "
                     f"· sheet t≈{part['thickness_mm']:.2f} mm · 1 nos")
        if part["holes"]:
            lines.append("   holes: " + " · ".join(
                f"Ø{h['dia_mm']:g} x {h['count']}" for h in part["holes"]))
    lines += [
        "",
        "Title block: job name, material "
        + ((_material_word(report, report["mode"])
            + (" sheet" if report["mode"] == "metal" else ""))
           if report.get("material") else
           ("CRC sheet" if report["mode"] == "metal" else "moulded plastic"))
        + ", scale NTS, today's date, and the line "
          "'Measured offline by Prism'.",
        "Rules: use EXACTLY the numbers above — do not round, convert or "
        "invent any dimension, and do not add parts or holes that are not "
        "listed. Label every part with its name.",
        "Never label any view 'flat pattern' or 'developed' — no unfolded "
        "flat has been computed, and a fabricator would cut from it. Views "
        "are of the FORMED part only. Do not state any tolerance, grade or "
        "finish that is not written above; general notes may only say the "
        "dimensions are in millimetres and hole positions are indicative.",
    ]
    return "\n".join(lines) + _SK.addendum("step.auto")


# ── /step-ask: a question → the model's advice → its own plan → applied ────
# The customer's model still never leaves this machine. Claude Haiku 5.5
# (or Claude Sonnet 5.5) gets the measured numbers and the question;
# reviewing its own advice into a plan is the same call, same model; and
# the geometry edits themselves happen HERE, in cadquery, on a copy.

PLAN_OPS = ("enlarge_hole", "scale")


def _part_lines(report: dict) -> str:
    """One line per part, then its holes — individually tagged (H1, H2,
    ...), with a position, so a question like "which hole do you mean" has
    a real answer to give back: before this, the text only ever said
    "Ø19.0 x 1" with no name and no position for anything to point at, so
    no model, however good, could ever answer that question from this
    prompt alone.

    The SAME tags the drawing uses: a part with a flat pattern reads
    _flat_named_holes (flat-pattern x/y, "H5" there means the same hole as
    "H5" drawn on the cutting sheet); one without reads _named_holes on
    the live shape (formed 3D x/y/z, matching the 3-view drawing's own
    tags) when the shapes are still on the report (the normal case, during
    a real run). Falls back to the old grouped-by-diameter line only for a
    report reloaded from disk, where `_shapes` was stripped before saving
    (render_sheet needs the same fallback for the same reason)."""
    shapes = dict(report.get("_shapes") or [])
    lines = []
    for i, part in enumerate(report["parts"], 1):
        L, W, H = part["size_mm"]
        lines.append(f"{i}) {part['name']} — {L:.2f} x {W:.2f} x {H:.2f} mm "
                     f"· wall/sheet t≈{part['thickness_mm']:.2f} mm · "
                     f"volume {part['volume_cm3']:.2f} cm3")
        flat = part.get("flat")
        shape = shapes.get(part["name"])
        if flat and flat.get("holes"):
            tags, counts = _flat_named_holes(flat)
            seen_groups: set[str] = set()
            items = []
            for tag, h in zip(tags, flat["holes"]):
                if tag.startswith("G"):
                    if tag in seen_groups:
                        continue
                    seen_groups.add(tag)
                    items.append(f"{tag} Ø{h['dia_mm']:g} x "
                                f"{counts[h['dia_mm']]} (a repeated pattern "
                                "— positions vary, see the drawing)")
                else:
                    items.append(f"{tag} Ø{h['dia_mm']:g} (flat "
                                f"X={h['x']:.2f} Y={h['y']:.2f})")
            lines.append("   holes: " + " · ".join(items))
            continue
        named = _named_holes(shape) if shape is not None else []
        if named:
            lines.append("   holes: " + " · ".join(
                f"{h['tag']} Ø{h['dia_mm']:g} (X={h['axis_pt'][0]:.2f} "
                f"Y={h['axis_pt'][1]:.2f} Z={h['axis_pt'][2]:.2f})"
                for h in named))
        elif part["holes"]:
            lines.append("   holes: " + " · ".join(
                f"Ø{h['dia_mm']:g} x {h['count']}" for h in part["holes"]))
    return "\n".join(lines)


def ask_prompt(report: dict, question: str) -> str:
    """What the chosen model is asked — Claude Haiku 5.5 by default, or
    Claude Sonnet 5.5, called directly through OpenRouter. Numbers (and,
    only with the person's own consent each session, Prism's own rendered
    picture of the parts) and the question — never the model itself. The
    answer now renders as real Markdown (headers, bold, lists and tables
    all render — see addons/step/workbench.py's _Markdown), so the format
    instructions ask for that structure directly — but ONLY for an
    open-ended question. Reported live, 2026-11-06: asked plainly "how
    many holes are there", Haiku correctly said 23 and named every tag —
    then also produced a full Makeability / Cost drivers / Changes
    write-up nobody asked for, because the old prompt demanded that
    structure unconditionally. The prompt now tells the model to size its
    answer to the question: a factual one gets a sentence or two, nothing
    else. Same prompt for every model, so the difference is the model,
    not the ask."""
    o = report["overall_mm"]
    return (
        f"You are advising a {report['mode']} moulding shop on a customer's "
        "part. The CAD model is confidential and cannot be shown to you — "
        "everything known about it was measured offline and is below. Each "
        "hole has its own tag (H1, H2, ...) and position — use the tag "
        "when you mean one specific hole, so the answer can be pinned "
        "down to exactly which one, not just a diameter that may repeat.\n\n"
        f"Job: {report['file']} · assembly overall "
        f"{o[0]:.2f} x {o[1]:.2f} x {o[2]:.2f} mm · "
        f"{len(report['parts'])} part(s)\n"
        f"{_part_lines(report)}\n\n"
        f"The customer asks: {question}\n\n"
        "Answer the question actually asked, matched to its own size — "
        "do not pad a simple question with a full report.\n\n"
        "A FACTUAL question (how many, which, what size, where) gets ONE "
        "or TWO plain sentences and nothing else: no headers, no "
        "'Makeability', no cost drivers, no list of what else you'd need "
        "to know, no suggestions — just the answer, from the figures "
        "above. If it names one hole, use its TAG.\n\n"
        "An OPEN-ENDED question (how do I make this lighter, what would "
        "you change, review this part) earns the fuller write-up: start "
        "with ONE direct sentence, then short practical suggestions "
        "grounded ONLY in the figures above — never invent a feature you "
        "cannot see. A hole size or scale change must name the part, the "
        "hole TAG, current Ø, new Ø (or scale factor), and why. Say "
        "plainly which ONE change matters most — do not weight every "
        "suggestion equally. Mark anything needing the customer's own "
        "designer (ribs, draft, wall changes) as their decision, not "
        "ours. Only here, format as Markdown: a short ## header per "
        "section, **bold** for the one change that matters most, a "
        "numbered or bulleted list for multiple points (one blank line "
        "between items so they render as a real list). A table is fine "
        "for a handful of before/after numbers; skip it otherwise.\n\n"
        "Never cite rule numbers or name reference material — explain "
        "the reasoning itself, in your own words."
        + _SK.addendum("step.ask"))


def plan_prompt(report: dict, question: str, suggestions: str) -> str:
    """What the reviewing agent is asked: turn the advice into a strict
    machine plan of ONLY the operations Prism can execute locally."""
    return (
        "You are the reviewing engineer. Below are offline measurements of "
        "a confidential CAD model (the model itself is not shared) and a "
        "first advisor's suggestions. Decide which changes are right, then "
        "answer with ONE JSON object and nothing else.\n\n"
        f"MEASURED ({report['mode']} moulding, {report['file']}):\n"
        f"{_part_lines(report)}\n\n"
        f"THE CUSTOMER ASKED: {question}\n\n"
        f"FIRST ADVISOR SAID:\n{suggestions}\n\n"
        "Prism can execute exactly two operations on the model, locally:\n"
        '  {"op": "enlarge_hole", "part": "<part name or all>", '
        '"dia_mm": <current>, "new_dia_mm": <bigger>, '
        '"hole": "<tag, e.g. H5, or omit>", "why": "..."}\n'
        '  {"op": "scale", "part": "<part name or all>", '
        '"factor": <0.2..5>, "why": "..."}\n\n'
        '"hole" is optional: give the ONE tag (from the measurements above) '
        "when the request is about one specific hole, so only that hole "
        "changes; omit it when every hole of that diameter should change "
        "together, the same as before.\n\n"
        "Answer format:\n"
        '{"changes": [ ...only the two ops above, only if truly right... ],\n'
        ' "advice":  [ "every other worthwhile suggestion, as a sentence" ]}\n\n'
        "Rules: use only part names, hole diameters and hole tags that "
        "appear in the measurements. A hole can only be enlarged, never "
        "shrunk. When no executable change is justified, return an empty "
        "changes list — an honest empty list beats an invented edit."
        + _SK.addendum("step.plan"))


def _valid_change(ch) -> dict | None:
    if not isinstance(ch, dict):
        return None
    part = str(ch.get("part") or "all").strip() or "all"
    why = str(ch.get("why") or "")[:240]
    try:
        if ch.get("op") == "enlarge_hole":
            dia, new = float(ch["dia_mm"]), float(ch["new_dia_mm"])
            if not 0 < dia < new:
                return None
            hole = str(ch.get("hole") or "").strip()
            return {"op": "enlarge_hole", "part": part, "dia_mm": round(dia, 2),
                    "new_dia_mm": round(new, 2), "hole": hole, "why": why}
        if ch.get("op") == "scale":
            factor = float(ch["factor"])
            if not 0.2 <= factor <= 5 or factor == 1:
                return None
            return {"op": "scale", "part": part,
                    "factor": round(factor, 4), "why": why}
    except (KeyError, TypeError, ValueError):
        return None
    return None


def parse_plan(texts: list[str]) -> tuple[dict | None, str]:
    """Newest capture that parses — the tab also holds the prompt Prism
    typed, which carries the example schema inside it."""
    import json
    for t in reversed([t for t in texts if t and t.strip()]):
        s, e = t.find("{"), t.rfind("}") + 1
        if s == -1 or e <= s:
            continue
        try:
            raw = json.loads(t[s:e])
        except ValueError:
            continue
        if not isinstance(raw, dict) or not (
                "changes" in raw or "advice" in raw):
            continue
        changes = [c for c in map(_valid_change, raw.get("changes") or [])
                   if c]
        advice = [str(a).strip() for a in (raw.get("advice") or [])
                  if str(a).strip()][:12]
        return {"changes": changes, "advice": advice}, ""
    return None, "The agent returned no JSON plan Prism could read."


def _enlarged(shape, dia: float, new_dia: float, hole_tag: str = ""):
    """Cut a bigger cylinder along every existing axis of the Ø`dia` holes —
    or, when `hole_tag` names one (e.g. "H5", from _named_holes, the same
    tags the drawing and the prompts use), only that ONE axis, so "enlarge
    H5" cannot also enlarge every other hole that happens to share its
    diameter. Enlarge only — shrinking would mean adding material, which a
    boolean cut cannot do and _valid_change refuses upstream."""
    bb = shape.BoundingBox()
    span = (bb.xlen ** 2 + bb.ylen ** 2 + bb.zlen ** 2) ** 0.5 or 1.0
    # Every Ø`dia` hole axis on the part, once each.
    found: dict = {}
    for f in shape.Faces():
        if f.geomType() != "CYLINDER":
            continue
        cyl = BRepAdaptor_Surface(TopoDS.Face_s(f.wrapped)).Cylinder()
        if abs(2 * cyl.Radius() - dia) > 0.05:
            continue
        ax = cyl.Axis()
        loc, d = ax.Location(), ax.Direction()
        found.setdefault((round(loc.X(), 1), round(loc.Y(), 1), round(loc.Z(), 1)), (loc, d))
    keys = list(found)
    if hole_tag and not hole_tag.upper().startswith("G"):
        # Two tag schemes exist: _named_holes (3D views) and, for sheet metal,
        # _flat_named_holes (the flat-pattern drawing and the AI prompt, where
        # Assem1's top H3 is the Ø13 hole while _named_holes' H3 is a Ø3 vent
        # hole). A tag whose hole here is the asked size is used as it is. One
        # that points at another size is from the other scheme: with exactly
        # ONE Ø`dia` hole on the part there is nothing to guess; with several
        # it refuses rather than enlarge them all (19 Nov 2026).
        tagged = next((h for h in _named_holes(shape) if h["tag"] == hole_tag), None)
        if tagged is not None and abs(float(tagged["dia_mm"]) - dia) <= 0.05:
            p = tagged["axis_pt"]
            want = (round(float(p[0]), 1), round(float(p[1]), 1), round(float(p[2]), 1))
            keys = [k for k in keys if k == want]
        elif len(keys) != 1:
            keys = []
    # A "G" tag is a drawing GROUP: every hole of that one size.
    for k in keys:
        loc, d = found[k]
        start = _cq.Vector(loc.X(), loc.Y(), loc.Z()) - \
            _cq.Vector(d.X(), d.Y(), d.Z()) * span
        shape = shape.cut(_cq.Solid.makeCylinder(
            new_dia / 2, 2 * span, pnt=start,
            dir=_cq.Vector(d.X(), d.Y(), d.Z())))
    return shape, len(keys)


def _scaled(shape, factor: float):
    """gp_Trsf, not transformGeometry: the general transform rewrites every
    cylinder as a b-spline, and a hole that is no longer a CYLINDER face
    vanishes from _holes_of — the re-measure would deny holes that exist."""
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCP.gp import gp_Pnt, gp_Trsf
    t = gp_Trsf()
    t.SetScale(gp_Pnt(0, 0, 0), factor)
    return _cq.Shape.cast(
        BRepBuilderAPI_Transform(shape.wrapped, t, True).Shape())


def _part_name_matches(ch_part: str, real_name: str) -> bool:
    """A reviewing agent's plan names a part by typing it, not by picking
    it off a list — and it reliably adds things the measured name never
    had, e.g. "PET CORE 02 06" came back as "PET CORE 02 06 — 1 NOS" (a
    quantity annotation it invented). An exact match then silently finds
    NO part at all: predicted_parts() shows no change, and apply_plan()
    either skips the edit or — if it was the only change in the plan —
    raises "Nothing in the plan could be applied", with a real, specific,
    reviewed plan never actually reaching the file. The real name as a
    case-insensitive PREFIX of what the plan wrote is accepted instead;
    the model's own real part names are the only things checked against,
    so this cannot match the WRONG part, only a wordier name for the
    right one."""
    ch_part, real_name = ch_part.strip(), real_name.strip()
    if ch_part == real_name:
        return True
    return ch_part.casefold().startswith(real_name.casefold())


def apply_plan(path: str, plan: dict, out_path: str) -> dict:
    """Execute the validated plan on a COPY; the original file is never
    written. Returns {"out": path, "log": [human lines]}."""
    parts = load_parts(path)
    by_name = dict(parts)
    log = []
    for ch in plan.get("changes") or []:
        names = ([n for n, _s in parts] if ch["part"] == "all"
                 else [n for n, _s in parts
                      if _part_name_matches(ch["part"], n)])
        if not names:
            log.append(f"! no part called '{ch['part']}' — skipped")
            continue
        for name in names:
            if ch["op"] == "enlarge_hole":
                hole_tag = ch.get("hole") or ""
                shape, n = _enlarged(by_name[name], ch["dia_mm"],
                                     ch["new_dia_mm"], hole_tag)
                if n:
                    by_name[name] = shape
                    which = f"{hole_tag} " if hole_tag else ""
                    log.append(f"{which}Ø{ch['dia_mm']:g} → "
                               f"Ø{ch['new_dia_mm']:g} on {name}: "
                               f"{n} hole(s) enlarged")
                elif ch["part"] != "all" or hole_tag:
                    log.append(f"! no Ø{ch['dia_mm']:g} hole "
                               f"{f'tagged {hole_tag} ' if hole_tag else ''}"
                               f"on {name} — skipped")
            elif ch["op"] == "scale":
                by_name[name] = _scaled(by_name[name], ch["factor"])
                log.append(f"{name} scaled x {ch['factor']:g}")
    if not any(not line.startswith("!") for line in log):
        # Say WHY: the skip lines were built for exactly this and then
        # dropped, so the window could only say "nothing could be applied".
        why = "; ".join(line.lstrip("! ") for line in log if line.startswith("!"))
        raise StepError("Nothing in the plan could be applied — "
                        "the model was not written."
                        + (f" ({why})" if why else ""))
    asm = _cq.Assembly()
    for name, _s in parts:
        asm.add(by_name[name], name=name)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    asm.export(out_path)
    return {"out": out_path, "log": log}


def predicted_parts(report: dict, plan: dict) -> list[dict]:
    """What the parts SHOULD measure after the plan — arithmetic on the
    measured figures, for the review page. The real answer still comes from
    re-measuring the built file; this is the promise the user approves."""
    import copy
    parts = copy.deepcopy(report["parts"])
    for ch in plan.get("changes") or []:
        for p in parts:
            if ch["part"] != "all" and not _part_name_matches(
                    ch["part"], p["name"]):
                continue
            if ch["op"] == "enlarge_hole":
                merged: dict[float, int] = {}
                for h in p["holes"]:
                    merged[h["dia_mm"]] = merged.get(h["dia_mm"], 0) + h["count"]
                if ch.get("hole"):
                    # One tagged hole: move exactly one position out of its
                    # old diameter's group and into the new one — the
                    # other holes sharing that diameter are untouched.
                    old, new = ch["dia_mm"], ch["new_dia_mm"]
                    if merged.get(old, 0) > 0:
                        merged[old] -= 1
                        if merged[old] <= 0:
                            del merged[old]
                        merged[new] = merged.get(new, 0) + 1
                else:
                    for dia in [d for d in merged
                               if abs(d - ch["dia_mm"]) <= 0.05]:
                        merged[ch["new_dia_mm"]] = (
                            merged.get(ch["new_dia_mm"], 0) + merged.pop(dia))
                p["holes"] = [{"dia_mm": d, "count": c}
                              for d, c in sorted(merged.items())]
            elif ch["op"] == "scale":
                f = ch["factor"]
                p["size_mm"] = tuple(round(v * f, 2) for v in p["size_mm"])
                p["thickness_mm"] = round(p["thickness_mm"] * f, 2)
                p["volume_cm3"] = round(p["volume_cm3"] * f ** 3, 2)
                p["holes"] = [{"dia_mm": round(h["dia_mm"] * f, 2),
                               "count": h["count"]} for h in p["holes"]]
    return parts


def _holes_str(part: dict) -> str:
    return " · ".join(f"Ø{h['dia_mm']:g} x {h['count']}"
                      for h in part["holes"]) or "—"


def review_html(report: dict, plan: dict, out_dir: str,
                question: str = "", after: dict | None = None) -> str:
    """The approval page: every dimension before and after, side by side,
    with the drawing image — written BEFORE anything is built, so the user
    confirms against what they can see, not against terminal text. Called
    again with `after` (the re-measured report) once modified.step exists,
    so the same page becomes the record of what was actually done."""
    import html as _html

    before = report["parts"]
    shown = ([{"name": p["name"], "size_mm": p["size_mm"],
               "thickness_mm": p["thickness_mm"],
               "volume_cm3": p["volume_cm3"], "holes": p["holes"]}
              for p in after["parts"]] if after
             else predicted_parts(report, plan))
    by_after = {p["name"]: p for p in shown}

    if after:
        banner = (f"<div class='banner'>{_html.escape(names(report)['modified'])}"
                  " is BUILT — the After column is re-measured from the new "
                  "file, not predicted.</div>")
    else:
        # No "answer Y/N here" — this page is shown from two different
        # places (the terminal's own Y/N prompt, and the GUI's own
        # Build/Cancel buttons next to it) and used to name only the
        # terminal, which confused the GUI's own confirm into looking like
        # dead instructions nothing on screen matched.
        # Name the real button (owner, 20 Nov 2026: "it is asking for
        # confirmation but there is no button for that" -- this page is a
        # document, the button is under the plan in Prism). A plan with no
        # change cannot be confirmed at all, so it says that instead.
        if plan.get("changes"):
            banner = ("<div class='banner'>Nothing is built yet. This is the "
                      "plan for "
                      f"{_html.escape(names(report)['modified'])}. To build it, "
                      "press <b>Build the modified model</b> under the plan in "
                      "Prism's STEP screen (or answer Y in the terminal); "
                      "<b>Not now</b> stops here.</div>")
        else:
            banner = ("<div class='banner'>Nothing will be built: Prism found "
                      "no change it can make from this request. The notes "
                      "below say what it needs — say it and press "
                      "<b>Make a change</b> again.</div>")

    def fmt(size):
        return f"{size[0]:.2f} x {size[1]:.2f} x {size[2]:.2f}"

    change_rows = []
    for ch in plan.get("changes") or []:
        what = (f"Hole Ø{ch['dia_mm']:g} → Ø{ch['new_dia_mm']:g}"
                if ch["op"] == "enlarge_hole"
                else f"Scale x {ch['factor']:g}")
        change_rows.append(
            f"<tr><td>{_html.escape(ch['part'])}</td>"
            f"<td>{_html.escape(what)}</td>"
            f"<td>{_html.escape(ch.get('why') or '')}</td></tr>")

    part_rows = []
    for p in before:
        q = by_after.get(p["name"], p)
        changed_size = p["size_mm"] != q["size_mm"]
        changed_holes = _holes_str(p) != _holes_str(q)
        mark = " class='changed'"
        part_rows.append(
            "<tr>"
            f"<td>{_html.escape(p['name'])}</td>"
            f"<td>{fmt(p['size_mm'])}</td>"
            f"<td{mark if changed_size else ''}>{fmt(q['size_mm'])}</td>"
            f"<td>{_holes_str(p)}</td>"
            f"<td{mark if changed_holes else ''}>{_holes_str(q)}</td>"
            f"<td>{p['thickness_mm']:.2f} → {q['thickness_mm']:.2f}</td>"
            "</tr>")

    advice = "".join(f"<li>{_html.escape(a)}</li>"
                     for a in plan.get("advice") or [])
    out = names(report)
    imgs = []
    if os.path.exists(os.path.join(out_dir, out["png"])):
        imgs.append(("The part as received", out["png"]))
    if after and os.path.exists(os.path.join(out_dir, out["png_after"])):
        imgs.append(("The modified model — drawn from the BUILT file",
                     out["png_after"]))
    img = "".join(f"<h2>{t}</h2><img src='{_quote(f)}'>" for t, f in imgs)

    page = (
        "<!doctype html><meta charset='utf-8'>"
        f"<title>{_html.escape(report['file'])} — change review</title>"
        "<style>body{font-family:-apple-system,Segoe UI,sans-serif;margin:32px "
        "auto;max-width:1000px;color:#1c2733;background:#fafbfc;padding:0 16px}"
        "h1{font-size:22px}h2{font-size:15px;margin-top:28px}"
        "table{border-collapse:collapse;width:100%;font-size:13.5px}"
        "th,td{border:1px solid #d7dade;padding:7px 10px;text-align:left}"
        "th{background:#eef1f4}td.changed{background:#e7f6ec;font-weight:600}"
        ".banner{background:#fff4d6;border:1px solid #e3c96e;padding:12px "
        "16px;border-radius:8px;margin:14px 0;font-weight:600}"
        ".banner.built{background:#e7f6ec;border-color:#7cc796}"
        ".q{color:#41586e}img{max-width:100%;border:1px solid #d7dade;"
        "border-radius:8px}.note{color:#8a6d1f;font-size:12.5px}</style>"
        f"<h1>{_html.escape(report['file'])} — change review</h1>"
        f"<p class='q'>Asked: {_html.escape(question)}</p>"
        f"{banner}"
        "<h2>Changes Prism will make"
        + (" (made)" if after else "") + "</h2>"
        "<table><tr><th>Part</th><th>Change</th><th>Why</th></tr>"
        + "".join(change_rows) + "</table>"
        "<h2>Every dimension, before → after</h2>"
        "<table><tr><th>Part</th><th>Size before (mm)</th>"
        f"<th>Size {'after' if after else 'after (predicted)'} (mm)</th>"
        "<th>Holes before</th>"
        f"<th>Holes {'after' if after else 'after (predicted)'}</th>"
        "<th>t (mm)</th></tr>"
        + "".join(part_rows) + "</table>"
        + (f"<h2>For the designer (not applied)</h2><ul>{advice}</ul>"
           if advice else "")
        + img
        + "<p class='note'>Measured offline by Prism — the STEP file never "
          "left this machine; the edits run locally on a copy.</p>")

    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, out["review"])
    with open(path, "w", encoding="utf-8") as f:
        f.write(page)
    return path


# ── material / mould catalog lookup ─────────────────────────────────────
#
# A shop that moulds oil seals/O-rings keeps its own spreadsheet of what
# Sr No of raw material and which mould make each size. An inquiry gives
# the finished part's ID and OD; the person's job used to be "scan the
# sheet by eye." This reads that sheet once (CSV or XLSX, the customer's
# own file, never touched or re-saved by Prism) and answers the one
# question a shop actually asks: for this ID x OD, which Sr Nos?
#
# No AI is involved anywhere in this path -- it is the same offline rule
# as the rest of this module, just arithmetic (|catalog - inquiry| against
# a tolerance) instead of geometry.

class CatalogError(Exception):
    """A sentence for the user, not a stack trace -- same contract as
    StepError above."""


# Header spellings this accepts, canonicalised the same loose way as
# core.quoting's own rate-list reader: lower-case, collapsed whitespace.
# Deliberately narrow on the Sr No columns (always "material"/"mould" +
# "sr no") so the catalog's own running Sr No column (just "Sr No") is
# never mistaken for either of them.
_CATALOG_ALIASES = {
    "product_id_mm": ("product id mm", "id mm", "inner diameter mm", "id",
                      "inner dia mm", "inner diameter", "bore mm"),
    "product_od_mm": ("product od mm", "od mm", "outer diameter mm", "od",
                      "outer dia mm", "outer diameter"),
    "id_tolerance_mm": ("id tolerance mm", "id tolerance", "id tol mm",
                        "id tol"),
    "od_tolerance_mm": ("od tolerance mm", "od tolerance", "od tol mm",
                        "od tol"),
    "material_sr_no": ("material sr no", "material sr. no",
                       "material serial no", "material no", "mat sr no"),
    "mould_sr_no": ("mould sr no", "mould sr. no", "mould serial no",
                   "mould no", "mold sr no", "mold sr. no"),
}

# How far the inquiry's ID/OD may sit from a catalog row before it no
# longer counts as that size -- used only when the row's own file has no
# tolerance column to say otherwise. Oil-seal ID/OD is usually held to a
# few tenths of a millimetre, so a wrong row is not mistaken for a match
# just because nobody typed a tolerance column into the spreadsheet.
_DEFAULT_CATALOG_TOLERANCE_MM = 0.30


def _catalog_key(header: str) -> str | None:
    h = (header or "").strip().lower().replace("_", " ")
    h = re.sub(r"\s+", " ", h).strip(" .:")
    for key, aliases in _CATALOG_ALIASES.items():
        if h in aliases:
            return key
    return None


def _catalog_rows_from_csv(path: str) -> list[list[str]]:
    with open(path, "r", encoding="utf-8-sig", errors="replace",
             newline="") as f:
        sample = f.read(8192)
        f.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        return [[(c or "").strip() for c in row]
               for row in csv.reader(f, dialect)]


def _catalog_rows_from_xlsx(path: str) -> list[list[str]]:
    if not HAVE_XLSX:
        raise CatalogError(
            "Prism can't open Excel files in this build. In Excel choose "
            "File → Save As → CSV, and attach that instead -- the Sr Nos "
            "are identical.")
    book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = book[book.sheetnames[0]]
        return [["" if c is None else str(c).strip() for c in row]
               for row in sheet.iter_rows(values_only=True)]
    finally:
        book.close()


def _catalog_header_row(rows: list[list[str]]) -> tuple[int | None, dict]:
    """The first row naming both ID and OD columns -- scanned a reasonable
    way down so a letterhead or a title row above the table doesn't hide
    it, same approach as core.quoting's rate-list header finder."""
    for index, row in enumerate(rows[:40]):
        mapping = {}
        for position, cell in enumerate(row):
            key = _catalog_key(cell)
            if key and key not in mapping:
                mapping[key] = position
        if "product_id_mm" in mapping and "product_od_mm" in mapping:
            return index, mapping
    return None, {}


def _catalog_num(row: list[str], mapping: dict, key: str) -> float | None:
    pos = mapping.get(key)
    if pos is None or pos >= len(row):
        return None
    text = (row[pos] or "").strip().replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _catalog_text(row: list[str], mapping: dict, key: str) -> str:
    pos = mapping.get(key)
    if pos is None or pos >= len(row):
        return ""
    return (row[pos] or "").strip()


@dataclass
class CatalogRow:
    """One size in the customer's material/mould sheet -- the numbers used
    to match it, the two Sr Nos the shop actually wants, and every original
    column (header -> cell text) so the result can show the full row, not
    just the two Sr Nos, without this module having to know every heading
    a customer's spreadsheet might use."""
    id_mm: float
    od_mm: float
    id_tolerance_mm: float
    od_tolerance_mm: float
    material_sr_no: str
    mould_sr_no: str
    raw: dict = field(default_factory=dict)


def load_catalog(path: str) -> list[CatalogRow]:
    """Read a material/mould reference sheet (CSV or XLSX) into
    CatalogRows. Raises CatalogError, with a fix in the message, when the
    file can't be understood -- same contract as core.quoting.load_rates,
    which this mirrors."""
    if not path or not os.path.exists(path):
        raise CatalogError(f"No catalog file at {path or '(none)'}.")
    extension = os.path.splitext(path)[1].lower()
    if extension in (".xlsx", ".xlsm"):
        rows = _catalog_rows_from_xlsx(path)
    elif extension == ".xls":
        raise CatalogError(
            "That is the old .xls format, which Prism can't read. Open it "
            "in Excel and use File → Save As → CSV.")
    else:
        rows = _catalog_rows_from_csv(path)

    header_index, mapping = _catalog_header_row(rows)
    if header_index is None:
        raise CatalogError(
            "Prism couldn't find the ID/OD columns in that file. It needs "
            "a row of headings including something like \"Product ID mm\" "
            "and \"Product OD mm\", plus \"Material Sr No\" and "
            "\"Mould Sr No\".")

    header_cells = [c.strip() for c in rows[header_index]]
    out: list[CatalogRow] = []
    for raw_row in rows[header_index + 1:]:
        if not any((c or "").strip() for c in raw_row):
            continue
        id_mm = _catalog_num(raw_row, mapping, "product_id_mm")
        od_mm = _catalog_num(raw_row, mapping, "product_od_mm")
        if id_mm is None or od_mm is None:
            continue
        id_tol = _catalog_num(raw_row, mapping, "id_tolerance_mm")
        od_tol = _catalog_num(raw_row, mapping, "od_tolerance_mm")
        raw = {header_cells[i]: (raw_row[i] if i < len(raw_row) else "")
              for i in range(len(header_cells)) if header_cells[i]}
        out.append(CatalogRow(
            id_mm=id_mm, od_mm=od_mm,
            id_tolerance_mm=(id_tol if id_tol is not None
                            else _DEFAULT_CATALOG_TOLERANCE_MM),
            od_tolerance_mm=(od_tol if od_tol is not None
                            else _DEFAULT_CATALOG_TOLERANCE_MM),
            material_sr_no=_catalog_text(raw_row, mapping, "material_sr_no"),
            mould_sr_no=_catalog_text(raw_row, mapping, "mould_sr_no"),
            raw=raw))
    if not out:
        raise CatalogError(
            "That file has the right headings but no usable rows under "
            "them -- check that the ID and OD columns have numbers in "
            "them.")
    return out


def match_catalog(rows: list[CatalogRow], id_mm: float, od_mm: float
                  ) -> tuple[CatalogRow | None, CatalogRow | None]:
    """(match, nearest). `match` is the closest row whose ID and OD both
    sit within THAT ROW's own tolerance of the inquiry's figures -- never
    the nearest row regardless of how far off it really is, because a
    confident-looking wrong Sr No is worse than no match at all. `nearest`
    is always the closest row by plain distance (shown even on a miss, so
    the person can see how far off the catalog's closest size is) and is
    None only when the catalog itself is empty."""
    if not rows:
        return None, None
    scored = sorted(
        ((abs(r.id_mm - id_mm) + abs(r.od_mm - od_mm),
         abs(r.id_mm - id_mm), abs(r.od_mm - od_mm), r) for r in rows),
        key=lambda t: t[0])
    nearest = scored[0][3]
    match = next((r for _, d_id, d_od, r in scored
                 if d_id <= r.id_tolerance_mm and d_od <= r.od_tolerance_mm),
                None)
    return match, nearest


def catalog_match_text(id_mm: float, od_mm: float,
                       match: CatalogRow | None,
                       nearest: CatalogRow | None) -> str:
    """One plain-English block for the report/chat -- never translated
    here (see report_text() above: this module's own sentences are the
    engine's output, not UI chrome; the dialog wraps UI labels, not this)."""
    head = f"Material/mould lookup for ID {id_mm:.2f} x OD {od_mm:.2f} mm:"
    if match is not None:
        size = match.raw.get("Seal Size (IDxODxW)") or match.raw.get("Size") or ""
        compound = match.raw.get("Compound") or ""
        tail = " — " + ", ".join(p for p in (size, compound) if p) if (size or compound) else ""
        return (f"{head} MATCH -- Material Sr No {match.material_sr_no or '?'}, "
               f"Mould Sr No {match.mould_sr_no or '?'}{tail}.")
    if nearest is None:
        return f"{head} the catalog has no rows to compare against."
    d_id = abs(nearest.id_mm - id_mm)
    d_od = abs(nearest.od_mm - od_mm)
    return (f"{head} no catalog row within tolerance. Nearest is "
           f"Material Sr No {nearest.material_sr_no or '?'} / Mould Sr No "
           f"{nearest.mould_sr_no or '?'} at ID {nearest.id_mm:.2f} x OD "
           f"{nearest.od_mm:.2f} mm (off by {d_id:.2f}/{d_od:.2f} mm) -- "
           "check this one by hand before using it.")


def catalog_explain_prompt(id_mm: float, od_mm: float,
                          nearest: CatalogRow) -> str:
    """A second opinion for the one case the deterministic match is
    genuinely ambiguous about: a miss. Numbers only -- the inquiry's own
    ID/OD and the nearest row's figures and Sr Nos -- never the catalog
    file, never the STEP file. On a confident match no AI is called at
    all (see dialog.py): there is nothing to explain, only this case is.
    """
    d_id = abs(nearest.id_mm - id_mm)
    d_od = abs(nearest.od_mm - od_mm)
    size = (nearest.raw.get("Seal Size (IDxODxW)")
           or nearest.raw.get("Size") or "")
    compound = nearest.raw.get("Compound") or ""
    tail = f" ({size}, {compound})" if (size or compound) else ""
    return (
        "A small fabrication shop's oil-seal/O-ring inquiry did not match "
        "any row in their own material/mould catalog within tolerance. "
        "In ONE or TWO short, plain sentences: say why this is likely not "
        "the same size, and give one practical next step (check the "
        "drawing's tolerance class, ask the customer to confirm ID/OD, or "
        "use the nearest size only if the shop's own practice allows it). "
        "No preamble, no headings, no bullet points -- a shop-floor "
        "answer, not a report.\n\n"
        f"Inquiry: ID {id_mm:.2f} mm, OD {od_mm:.2f} mm.\n"
        f"Nearest catalog size: ID {nearest.id_mm:.2f} mm, OD "
        f"{nearest.od_mm:.2f} mm{tail}. Off by {d_id:.2f} mm on ID and "
        f"{d_od:.2f} mm on OD; tolerance was "
        f"{nearest.id_tolerance_mm:.2f}/{nearest.od_tolerance_mm:.2f} mm.\n"
        f"Material Sr No {nearest.material_sr_no or '?'}, Mould Sr No "
        f"{nearest.mould_sr_no or '?'} (nearest size only -- not a "
        "confirmed match).")
