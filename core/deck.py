"""
Slide decks -- the model returns JSON, Prism builds the .pptx
─────────────────────────────────────────────────────────────
The PowerPoint half of core/filespec.py. `validate_slides` is the strict check
of one deck's "slides" list (its text is what goes back to the model for a
repair turn); `write_pptx` builds the file with python-pptx. No network, no
template file is read: the look comes from a `Theme`, and the one place a
customer's own template will plug in later is `_new_presentation`.

A customer's own .pptx is built by core/deck_template.py instead (it reuses
this schema, plus an optional "template_layout" per slide).

THE DECK CONTRACT (inside a filespec file of type "pptx")

    {"name": "Q3 results", "type": "pptx", "footer": "Acme Ltd",      (footer optional)
     "slides": [
       {"layout": "title", "title": "Q3 results", "subtitle": "Finance review",
        "notes": "speaker notes (optional on every slide)"},
       {"layout": "bullets", "title": "Highlights",
        "bullets": ["Revenue up 12%", "Two new plants"]},
       {"layout": "two_column", "title": "Plan vs actual",
        "left":  {"heading": "Plan",   "bullets": ["..."]},
        "right": {"heading": "Actual", "bullets": ["..."]}},
       {"layout": "table", "title": "Orders", "columns": ["Item", "Qty"],
        "rows": [["Tray", "10"], ["Clamp", "40"]]},
       {"layout": "chart", "title": "Revenue",
        "chart": {"kind": "bar", "categories": ["Q1", "Q2"],
                  "series": [{"name": "Revenue", "values": [10, 12.5]}]}},
       {"layout": "image", "title": "Site", "caption": "Photo of the new plant",
        "bullets": ["optional, at most 5"]}]}

  layout: title | bullets | two_column | table | chart | image
  chart kind: bar | line | pie (a pie has exactly one series).
  An "image" slide holds a labelled empty frame: Prism never fetches a picture.

Text is cleaned (control characters removed, one line for titles/bullets) and
every list is capped, so what the model sends always fits the slide; a deck
that breaks a cap is rejected with the exact reason, not silently cut.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace

LAYOUTS = ("title", "bullets", "two_column", "table", "chart", "image")
CHART_KINDS = ("bar", "line", "pie")

MAX_SLIDES = 40
MAX_TITLE = 90
MAX_SUBTITLE = 140
MAX_BULLETS = 8            # per slide (per column on a two-column slide: 6)
MAX_COLUMN_BULLETS = 6
MAX_IMAGE_BULLETS = 5
MAX_BULLET = 200
MAX_COLUMN_BULLET = 140
MAX_HEADING = 40
MAX_NOTES = 2000
MAX_FOOTER = 80
MAX_TABLE_COLS = 6
MAX_TABLE_ROWS = 10
MAX_CELL = 60
MAX_CATEGORIES = 12
MAX_SERIES = 4

# Control characters, DEL, the C1 block, lone surrogates and the two
# non-characters lxml refuses. Tab and newline are handled separately.
_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff￾￿]")
_LEAD_MARK = re.compile(r"^\s*(?:[-*•▪◦‣–]|\d{1,2}[.)])\s+")


def clean(text, *, multiline: bool = False) -> str:
    """Text safe to put in a slide: no control characters; one line unless
    `multiline`."""
    s = _BAD.sub("", str(text))
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    if multiline:
        return "\n".join(line.rstrip() for line in s.split("\n")).strip()
    return " ".join(s.replace("\t", " ").split())


# ── validation ───────────────────────────────────────────────────────────────

def _text(v, where: str, limit: int, bad: list, *, required: bool = True,
          multiline: bool = False, bullet: bool = False) -> str:
    if v is None or v == "":
        if required:
            bad.append(f"{where} must be a non-empty string")
        return ""
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        bad.append(f"{where} must be a string")
        return ""
    s = clean(v, multiline=multiline)
    if bullet:
        s = _LEAD_MARK.sub("", s)       # the slide draws the bullet itself
    if not s:
        if required:
            bad.append(f"{where} must be a non-empty string")
        return ""
    if len(s) > limit:
        bad.append(f"{where} is {len(s)} characters; the limit is {limit}. "
                    "Shorten it or split it over more slides")
        return ""
    return s


def _bullets(v, where: str, cap: int, limit: int, bad: list,
             required: bool = True) -> list:
    if v is None and not required:
        return []
    if not isinstance(v, list) or (required and not v):
        bad.append(f"{where} must be a non-empty list of short strings")
        return []
    if len(v) > cap:
        bad.append(f"{where} has {len(v)} items; at most {cap} fit on one "
                   "slide. Split it over two slides")
        return []
    out = [_text(x, f"{where}[{i}]", limit, bad, bullet=True)
           for i, x in enumerate(v)]
    return [x for x in out if x]


def _validate_chart(c, w: str, bad: list):
    if not isinstance(c, dict):
        bad.append(f"{w}.chart must be an object with kind, categories, series")
        return None
    kind = c.get("kind")
    if kind not in CHART_KINDS:
        bad.append(f"{w}.chart.kind must be one of " + ", ".join(CHART_KINDS))
        return None
    cats = c.get("categories")
    if (not isinstance(cats, list) or not 1 <= len(cats) <= MAX_CATEGORIES):
        bad.append(f"{w}.chart.categories must be a list of 1 to "
                   f"{MAX_CATEGORIES} labels")
        return None
    cats = [_text(x, f"{w}.chart.categories[{i}]", 40, bad)
            for i, x in enumerate(cats)]
    series = c.get("series")
    if (not isinstance(series, list) or not 1 <= len(series) <= MAX_SERIES):
        bad.append(f"{w}.chart.series must be a list of 1 to {MAX_SERIES} series")
        return None
    if kind == "pie" and len(series) != 1:
        bad.append(f"{w}.chart: a pie chart has exactly one series")
        return None
    out = []
    for j, s in enumerate(series):
        sw = f"{w}.chart.series[{j}]"
        if not isinstance(s, dict):
            bad.append(f"{sw} must be an object with name and values")
            continue
        name = _text(s.get("name"), f"{sw}.name", 40, bad)
        vals = s.get("values")
        if (not isinstance(vals, list) or len(vals) != len(cats)
                or not all(isinstance(x, (int, float)) and not isinstance(x, bool)
                           and math.isfinite(x) for x in vals)):
            bad.append(f"{sw}.values must be {len(cats)} JSON numbers, one per "
                       "category (no quotes, no commas, no % sign)")
            continue
        if kind == "pie" and any(x < 0 for x in vals):
            bad.append(f"{sw}.values: a pie chart cannot show negative numbers")
            continue
        out.append({"name": name, "values": list(vals)})
    return {"kind": kind, "categories": cats, "series": out}


def _validate_slide(s, i: int, bad: list):
    w = f"slides[{i}]"
    if not isinstance(s, dict) or s.get("layout") not in LAYOUTS:
        bad.append(f"{w}.layout must be one of " + ", ".join(LAYOUTS))
        return None
    lay = s["layout"]
    out: dict = {"layout": lay,
                 "title": _text(s.get("title"), f"{w}.title", MAX_TITLE, bad)}
    notes = _text(s.get("notes"), f"{w}.notes", MAX_NOTES, bad,
                  required=False, multiline=True)
    if notes:
        out["notes"] = notes
    wanted = _text(s.get("template_layout"), f"{w}.template_layout", 80, bad,
                   required=False)
    if wanted:                       # only read when a customer template is used
        out["template_layout"] = wanted
    if lay == "title":
        out["subtitle"] = _text(s.get("subtitle"), f"{w}.subtitle",
                                MAX_SUBTITLE, bad, required=False)
    elif lay == "bullets":
        out["bullets"] = _bullets(s.get("bullets"), f"{w}.bullets",
                                  MAX_BULLETS, MAX_BULLET, bad)
    elif lay == "two_column":
        for side in ("left", "right"):
            col = s.get(side)
            if not isinstance(col, dict):
                bad.append(f"{w}.{side} must be an object with heading and bullets")
                continue
            out[side] = {
                "heading": _text(col.get("heading"), f"{w}.{side}.heading",
                                 MAX_HEADING, bad, required=False),
                "bullets": _bullets(col.get("bullets"), f"{w}.{side}.bullets",
                                    MAX_COLUMN_BULLETS, MAX_COLUMN_BULLET, bad)}
    elif lay == "table":
        cols, rows = s.get("columns"), s.get("rows")
        if (not isinstance(cols, list) or not 1 <= len(cols) <= MAX_TABLE_COLS):
            bad.append(f"{w}.columns must be a list of 1 to {MAX_TABLE_COLS} titles")
        elif (not isinstance(rows, list) or not 1 <= len(rows) <= MAX_TABLE_ROWS):
            bad.append(f"{w}.rows must be a list of 1 to {MAX_TABLE_ROWS} rows "
                       "(split a longer table over two slides)")
        else:
            out["columns"] = [_text(c, f"{w}.columns[{k}]", MAX_CELL, bad)
                              for k, c in enumerate(cols)]
            out["rows"] = []
            for r, row in enumerate(rows):
                if not isinstance(row, list) or len(row) > len(cols):
                    bad.append(f"{w}.rows[{r}] must be a list of at most "
                               f"{len(cols)} cells")
                    continue
                cells = [_text(v, f"{w}.rows[{r}][{k}]", MAX_CELL, bad,
                               required=False) for k, v in enumerate(row)]
                out["rows"].append(cells + [""] * (len(cols) - len(cells)))
            if len(out["rows"]) == len(rows) and len(out["columns"]) == len(cols):
                _, _, bw, bh = _body(DEFAULT_THEME)
                if sum(_table_heights(out["columns"], out["rows"], bw, bh)[1]) > bh:
                    bad.append(f"{w}: the table is too tall to fit one slide; "
                               "use fewer rows, fewer columns or shorter cells "
                               "(or split it over two slides)")
    elif lay == "chart":
        out["chart"] = _validate_chart(s.get("chart"), w, bad)
    elif lay == "image":
        out["caption"] = _text(s.get("caption"), f"{w}.caption", 120, bad)
        out["bullets"] = _bullets(s.get("bullets"), f"{w}.bullets",
                                  MAX_IMAGE_BULLETS, MAX_BULLET, bad,
                                  required=False)
    return out


def validate_slides(slides, bad: list) -> list:
    """The deck's slides, checked and cleaned. Problems are appended to `bad`
    in words meant for the model."""
    if not isinstance(slides, list) or not slides:
        bad.append('a pptx file needs "slides": a non-empty list')
        return []
    if len(slides) > MAX_SLIDES:
        bad.append(f"slides has {len(slides)}; the limit is {MAX_SLIDES}")
        return []
    out = [_validate_slide(s, i, bad) for i, s in enumerate(slides)]
    return [s for s in out if s]


def validate_footer(v, bad: list) -> str:
    return _text(v, "footer", MAX_FOOTER, bad, required=False)


# ── the look ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Theme:
    """Everything visual in one place. A customer's template (step 2) will
    supply one of these (fonts, colours, size) read from their own file; the
    builder below never hard-codes a colour or a font."""
    width_in: float = 13.333
    height_in: float = 7.5
    font: str = "Calibri"
    ink: str = "1F2933"            # titles and body text
    muted: str = "52606D"          # footer, captions, notes
    accent: str = "3B6E8F"         # rule under titles, table header, chart
    panel: str = "F1F3F5"          # image frame, table banding
    background: str = "FFFFFF"
    cover_background: str = "1F2933"
    cover_ink: str = "FFFFFF"
    series: tuple = ("3B6E8F", "9AA5B1", "C07A3A", "5B8C5A", "7B6D8D",
                     "B8B2A7", "4A5568", "8A9BA8", "D0A85C", "6E8CA0",
                     "A0522D", "708090")
    margin_in: float = 0.6


DEFAULT_THEME = Theme()


def _rgb(hex6: str):
    from pptx.dml.color import RGBColor                  # noqa: PLC0415
    return RGBColor.from_string(hex6)


# ── fitting text to a box ────────────────────────────────────────────────────

def _wide(text: str) -> bool:
    return any(ord(c) > 0x2FF for c in text)


def _lines(text: str, size_pt: float, width_pt: float) -> int:
    """Estimated wrapped line count. Deliberately a little pessimistic (wide
    glyph estimate; Indic and CJK scripts wider still), because the size picked
    from it is what keeps text inside the box on every viewer."""
    per_char = size_pt * (0.62 if _wide(text) else 0.54)
    chars = max(1, int(width_pt / per_char))
    return max(1, math.ceil(len(text) / chars))


def fit_size(texts, width_in: float, height_in: float, sizes, *,
             indent_in: float = 0.0, gap_pt: float = 0.0) -> int:
    """The largest of `sizes` at which every paragraph fits the box; the
    smallest when none does (validation caps make that case unreachable)."""
    width_pt = max(10.0, (width_in - indent_in) * 72)
    for size in sizes:
        lh = size * (1.4 if any(_wide(t) for t in texts) else 1.22)
        total = sum(_lines(t, size, width_pt) * lh + gap_pt for t in texts)
        if total <= height_in * 72:
            return size
    return sizes[-1]


# ── building ─────────────────────────────────────────────────────────────────

def _new_presentation(theme: Theme):
    """The blank deck the slides are added to. The only place a customer's
    template file will be opened (Presentation(path)) in the template step."""
    from pptx import Presentation                        # noqa: PLC0415
    from pptx.util import Inches                         # noqa: PLC0415
    prs = Presentation()
    ratio = Inches(theme.width_in) / prs.slide_width
    prs.slide_width, prs.slide_height = Inches(theme.width_in), Inches(theme.height_in)
    # The stock layouts are 4:3; widen them so a slide the person adds later in
    # PowerPoint is not squeezed into the left three quarters.
    for holder in [prs.slide_master, *prs.slide_layouts]:
        for sh in holder.shapes:
            if sh.left is not None and sh.width is not None:
                sh.left, sh.width = int(sh.left * ratio), int(sh.width * ratio)
    return prs


def _style_run(run, theme: Theme, size, *, color=None, bold=False):
    from pptx.util import Pt                             # noqa: PLC0415
    run.font.name = theme.font
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.color.rgb = _rgb(color or theme.ink)


def _put(tf, theme: Theme, paras, size, *, color=None, bold=False, gap=0,
         align=None, anchor=None):
    """Fill a text frame with one paragraph per string."""
    from pptx.enum.text import MSO_AUTO_SIZE             # noqa: PLC0415
    from pptx.util import Pt                             # noqa: PLC0415
    tf.word_wrap = True
    tf.auto_size = MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE
    if anchor is not None:
        tf.vertical_anchor = anchor
    for i, text in enumerate(paras):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        if align is not None:
            p.alignment = align
        if gap:
            p.space_after = Pt(gap)
        _style_run(p.add_run(), theme, size, color=color, bold=bold)
        p.runs[0].text = text


def _box(slide, x, y, w, h):
    from pptx.util import Inches                         # noqa: PLC0415
    return slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))


def _place(shape, x, y, w, h):
    from pptx.util import Inches                         # noqa: PLC0415
    shape.left, shape.top = Inches(x), Inches(y)
    shape.width, shape.height = Inches(w), Inches(h)


def _rect(slide, theme: Theme, x, y, w, h, fill, line=None):
    from pptx.enum.shapes import MSO_SHAPE               # noqa: PLC0415
    from pptx.util import Inches                         # noqa: PLC0415
    r = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(x), Inches(y),
                               Inches(w), Inches(h))
    r.fill.solid()
    r.fill.fore_color.rgb = _rgb(fill)
    if line:
        r.line.color.rgb = _rgb(line)
    else:
        r.line.fill.background()
    r.shadow.inherit = False
    return r


def _slide_number(slide, theme: Theme, n: int):
    """A real slide-number field (PowerPoint renumbers it on reorder)."""
    from lxml import etree                               # noqa: PLC0415
    from pptx.oxml.ns import qn                          # noqa: PLC0415
    from pptx.enum.text import PP_ALIGN                  # noqa: PLC0415
    w = theme.width_in
    tb = _box(slide, w - theme.margin_in - 1.0, theme.height_in - 0.5, 1.0, 0.3)
    p = tb.text_frame.paragraphs[0]
    p.alignment = PP_ALIGN.RIGHT
    fld = etree.SubElement(p._p, qn("a:fld"),
                           id="{B6F15528-21DE-4FAA-801E-634DDDAF4B2B}",
                           type="slidenum")
    rpr = etree.SubElement(fld, qn("a:rPr"), lang="en-US", sz="1100")
    fill = etree.SubElement(rpr, qn("a:solidFill"))
    etree.SubElement(fill, qn("a:srgbClr"), val=theme.muted)
    etree.SubElement(rpr, qn("a:latin"), typeface=theme.font)
    etree.SubElement(fld, qn("a:t")).text = str(n)


def _footer(slide, theme: Theme, text: str):
    if not text:
        return
    tb = _box(slide, theme.margin_in, theme.height_in - 0.5, 8.0, 0.3)
    _put(tb.text_frame, theme, [text], 11, color=theme.muted)


def _content_title(slide, theme: Theme, title: str):
    """The slide's real title placeholder (so PowerPoint's outline view and
    screen readers see it), styled and followed by a short accent rule."""
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN      # noqa: PLC0415
    m, w = theme.margin_in, theme.width_in - 2 * theme.margin_in
    t = slide.shapes.title
    _place(t, m, 0.4, w, 1.05)
    size = fit_size([title], w, 1.05, (32, 28, 26, 24, 22))
    t.text_frame.clear()
    _put(t.text_frame, theme, [title], size, bold=True,
         align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.BOTTOM)
    _rect(slide, theme, m, 1.55, 0.9, 0.06, theme.accent)


# The body area every content layout shares.
def _body(theme: Theme):
    m = theme.margin_in
    return m, 1.85, theme.width_in - 2 * m, theme.height_in - 1.85 - 0.75


def _bullet_frame(shape, theme: Theme, bullets, x, y, w, h, sizes):
    _place(shape, x, y, w, h)
    size = fit_size(bullets, w, h, sizes, indent_in=0.4, gap_pt=8)
    shape.text_frame.clear()
    _put(shape.text_frame, theme, bullets, size, gap=8)


def _layout(prs, name: str):
    return {"title": prs.slide_layouts[0], "bullets": prs.slide_layouts[1],
            "two_column": prs.slide_layouts[3],
            "plain": prs.slide_layouts[5]}[name]


def _slide_title(prs, theme, s, footer, n):
    from pptx.enum.text import PP_ALIGN, MSO_ANCHOR      # noqa: PLC0415
    slide = prs.slides.add_slide(_layout(prs, "title"))
    slide.background.fill.solid()
    slide.background.fill.fore_color.rgb = _rgb(theme.cover_background)
    m, w = 0.9, theme.width_in - 1.8
    t, sub = slide.shapes.title, slide.placeholders[1]
    _place(t, m, 2.0, w, 1.9)
    size = fit_size([s["title"]], w, 1.9, (48, 44, 40, 36, 32, 28))
    t.text_frame.clear()
    _put(t.text_frame, theme, [s["title"]], size, color=theme.cover_ink,
         bold=True, align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.BOTTOM)
    _rect(slide, theme, m, 4.1, 1.2, 0.08, theme.series[2])
    _place(sub, m, 4.4, w, 1.3)
    sub.text_frame.clear()
    if s.get("subtitle"):
        size = fit_size([s["subtitle"]], w, 1.3, (24, 22, 20, 18, 16))
        _put(sub.text_frame, theme, [s["subtitle"]], size, color="C9D1D9",
             align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.TOP)
    else:
        sub._element.getparent().remove(sub._element)   # no empty placeholder
    return slide


def _slide_bullets(prs, theme, s, footer, n):
    slide = prs.slides.add_slide(_layout(prs, "bullets"))
    _content_title(slide, theme, s["title"])
    x, y, w, h = _body(theme)
    _bullet_frame(slide.placeholders[1], theme, s["bullets"], x, y, w, h,
                  (26, 24, 22, 20, 18, 16, 14, 12))
    return slide


def _slide_two_column(prs, theme, s, footer, n):
    from pptx.enum.text import MSO_ANCHOR                # noqa: PLC0415
    slide = prs.slides.add_slide(_layout(prs, "two_column"))
    _content_title(slide, theme, s["title"])
    x, y, w, h = _body(theme)
    gap = 0.5
    cw = (w - gap) / 2
    heads = any(s[k]["heading"] for k in ("left", "right"))
    top = y + (0.6 if heads else 0)
    for i, side in enumerate(("left", "right")):
        cx = x + i * (cw + gap)
        col = s[side]
        if heads:
            tb = _box(slide, cx, y, cw, 0.5)
            _put(tb.text_frame, theme, [col["heading"]], 20,
                 color=theme.accent, bold=True, anchor=MSO_ANCHOR.MIDDLE)
        _bullet_frame(slide.placeholders[1 + i], theme, col["bullets"], cx, top,
                      cw, h - (top - y), (22, 20, 18, 16, 14, 12))
    return slide


def _table_heights(cols, rows, w, h):
    """(font size, [row height in inches]) as the table really draws: from the
    longest cell in each row, so nothing runs past the footer."""
    colw = w / len(cols)
    flat = cols + [c for r in rows for c in r]
    size = fit_size([max(flat, key=len)], colw, h / (len(rows) + 1),
                    (18, 16, 14, 12, 11), indent_in=0.3)

    def row_h(cells):
        lines = max(_lines(c, size, (colw - 0.3) * 72) for c in cells)
        return lines * size * (1.4 if any(_wide(c) for c in cells) else 1.22) / 72 + 0.22
    return size, [row_h(cols)] + [row_h(r) for r in rows]


def _slide_table(prs, theme, s, footer, n):
    from pptx.enum.text import MSO_ANCHOR                # noqa: PLC0415
    from pptx.util import Inches, Pt                     # noqa: PLC0415
    slide = prs.slides.add_slide(_layout(prs, "plain"))
    _content_title(slide, theme, s["title"])
    x, y, w, h = _body(theme)
    cols, rows = s["columns"], s["rows"]
    colw = w / len(cols)
    size, heights = _table_heights(cols, rows, w, h)
    shape = slide.shapes.add_table(len(rows) + 1, len(cols), Inches(x),
                                   Inches(y), Inches(w), Inches(sum(heights)))
    tbl = shape.table
    for j in range(len(cols)):
        tbl.columns[j].width = Inches(colw)
    for i, cells in enumerate([cols] + rows):
        tbl.rows[i].height = Inches(heights[i])
        for j, text in enumerate(cells):
            cell = tbl.cell(i, j)
            cell.fill.solid()
            cell.fill.fore_color.rgb = _rgb(
                theme.accent if i == 0 else (theme.panel if i % 2 == 0 else theme.background))
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
            cell.margin_left = cell.margin_right = Inches(0.12)
            tf = cell.text_frame
            tf.word_wrap = True
            _style_run(tf.paragraphs[0].add_run(), theme, size,
                       color="FFFFFF" if i == 0 else theme.ink, bold=(i == 0))
            tf.paragraphs[0].runs[0].text = text
    return slide


def _slide_chart(prs, theme, s, footer, n):
    from pptx.chart.data import CategoryChartData        # noqa: PLC0415
    from pptx.enum.chart import (XL_CHART_TYPE, XL_LABEL_POSITION,   # noqa: PLC0415
                                 XL_LEGEND_POSITION)
    from pptx.util import Inches, Pt                     # noqa: PLC0415
    slide = prs.slides.add_slide(_layout(prs, "plain"))
    _content_title(slide, theme, s["title"])
    x, y, w, h = _body(theme)
    c = s["chart"]
    data = CategoryChartData()
    data.categories = c["categories"]
    for ser in c["series"]:
        data.add_series(ser["name"], ser["values"])
    kind = {"bar": XL_CHART_TYPE.COLUMN_CLUSTERED, "line": XL_CHART_TYPE.LINE_MARKERS,
            "pie": XL_CHART_TYPE.PIE}[c["kind"]]
    chart = slide.shapes.add_chart(kind, Inches(x), Inches(y), Inches(w),
                                   Inches(h), data).chart
    chart.has_title = False
    chart.font.size = Pt(14)
    chart.font.name = theme.font
    chart.font.color.rgb = _rgb(theme.ink)
    chart.has_legend = len(c["series"]) > 1 or c["kind"] == "pie"
    if chart.has_legend:
        chart.legend.position = XL_LEGEND_POSITION.BOTTOM
        chart.legend.include_in_layout = False
    plot = chart.plots[0]
    if c["kind"] == "pie":
        for i in range(len(c["categories"])):
            pt = plot.series[0].points[i]
            pt.format.fill.solid()
            pt.format.fill.fore_color.rgb = _rgb(theme.series[i % len(theme.series)])
        plot.has_data_labels = True
        plot.data_labels.number_format = "General"
        plot.data_labels.font.size = Pt(14)
        plot.data_labels.position = XL_LABEL_POSITION.OUTSIDE_END
    else:
        for i, ser in enumerate(plot.series):
            color = _rgb(theme.series[i % len(theme.series)])
            if c["kind"] == "bar":
                ser.format.fill.solid()
                ser.format.fill.fore_color.rgb = color
            else:
                ser.format.line.color.rgb = color
                ser.format.line.width = Pt(2.5)
                ser.marker.format.fill.solid()
                ser.marker.format.fill.fore_color.rgb = color
        chart.value_axis.has_major_gridlines = True
        chart.value_axis.major_gridlines.format.line.color.rgb = _rgb("D9DEE3")
    return slide


def _slide_image(prs, theme, s, footer, n):
    from pptx.enum.shapes import MSO_SHAPE               # noqa: PLC0415
    from pptx.enum.text import PP_ALIGN, MSO_ANCHOR      # noqa: PLC0415
    from pptx.util import Inches, Pt                     # noqa: PLC0415
    slide = prs.slides.add_slide(_layout(prs, "plain"))
    _content_title(slide, theme, s["title"])
    x, y, w, h = _body(theme)
    bullets = s["bullets"]
    iw = w * (0.55 if bullets else 1.0)
    frame = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(x + w - iw),
                                   Inches(y), Inches(iw), Inches(h))
    frame.fill.solid()
    frame.fill.fore_color.rgb = _rgb(theme.panel)
    frame.line.color.rgb = _rgb("9AA5B1")
    frame.line.dash_style = 4                            # MSO_LINE.DASH
    frame.shadow.inherit = False
    size = fit_size([s["caption"]], iw - 0.6, h - 0.6, (20, 18, 16, 14))
    tf = frame.text_frame
    tf.margin_left = tf.margin_right = Inches(0.3)
    _put(tf, theme, [s["caption"]], size, color=theme.muted,
         align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE)
    if bullets:
        gap = 0.4
        tb = _box(slide, x, y, w - iw - gap, h)
        size = fit_size(bullets, w - iw - gap, h, (22, 20, 18, 16, 14, 12),
                        indent_in=0.3, gap_pt=8)
        _put(tb.text_frame, theme, ["•  " + b for b in bullets], size, gap=8)
    return slide


_BUILDERS = {"title": _slide_title, "bullets": _slide_bullets,
             "two_column": _slide_two_column, "table": _slide_table,
             "chart": _slide_chart, "image": _slide_image}


def theme_from_profile(prof: dict) -> Theme:
    """A Theme from a style example's profile (templates "reference" mode):
    the example's font and colours on Prism's own layout. Best effort: anything
    the example did not show keeps the neutral default."""
    st = (prof or {}).get("style") or {}
    changes: dict = {}
    if st.get("font"):
        changes["font"] = st["font"]
    accent = st.get("accent")
    if accent:
        changes["accent"] = accent
        extra = [c for c in st.get("accents", []) if c != accent]
        changes["series"] = tuple([accent] + extra + list(DEFAULT_THEME.series))[:12]
    ink = st.get("ink")
    if ink and ink != "000000":
        changes["ink"] = changes["cover_background"] = ink
    return replace(DEFAULT_THEME, **changes)


def write_pptx(entry: dict, path: str, theme: Theme = DEFAULT_THEME) -> None:
    """Build the validated deck `entry` ({"name","footer","slides"}) at `path`.
    `path` is written once and never opened for reading; the caller has
    already picked a name that does not exist."""
    prs = _new_presentation(theme)
    footer = entry.get("footer", "")
    for n, s in enumerate(entry["slides"], start=1):
        slide = _BUILDERS[s["layout"]](prs, theme, s, footer, n)
        if s["layout"] != "title":
            _footer(slide, theme, footer)
            _slide_number(slide, theme, n)
        if s.get("notes"):
            slide.notes_slide.notes_text_frame.text = s["notes"]
    prs.core_properties.title = entry["name"]
    prs.core_properties.author = "Prism"
    prs.save(path)
