"""
Customer templates, step three (decks): build the .pptx FROM the customer's file
────────────────────────────────────────────────────────────────────────────────
`build(entry, path, template)` opens the customer's template (a clean copy from
the library, or the attached file; it is only read), removes its sample slides,
and adds the deck's slides on the template's OWN layouts, filling the real
placeholders. Master background, logo, fonts, theme colours and footer come from
the file, because nothing here sets a font name or a colour: only theme colours
(accent 1, text 1 ...) are referenced, so a re-themed deck follows the template.

Our six schema layouts map to the best matching template layouts
(title -> a title layout, bullets -> title and one content placeholder,
two_column -> two content placeholders, table/chart/image -> a "title only"
layout whose body area they fill). Where a template lacks a match the slide
still uses a real layout of the template and plain text boxes in the body
area. A layout the AI names (`template_layout`) wins when the template has it.
Text is sized to the placeholder: the inherited size is kept when it fits and
reduced only when it would not.
"""
from __future__ import annotations

import copy
import io

from . import deck as D
from . import template_profile as TP

_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_NS = {"a": _A, "p": _P}
_TEXT_KINDS = ("TITLE", "CENTER_TITLE", "VERTICAL_TITLE")
_BODY_KINDS = ("BODY", "OBJECT", "VERTICAL_BODY", "VERTICAL_OBJECT")
_FOOT_KINDS = ("DATE", "FOOTER", "SLIDE_NUMBER", "HEADER")


def _ptype(ph) -> str:
    try:
        return ph.placeholder_format.type.name
    except Exception:                                    # noqa: BLE001
        return ""


def _fit_of(layout) -> str:
    phs = []
    for ph in layout.placeholders:
        r = TP._role(ph)
        if r not in ("date", "footer", "slide_number"):
            phs.append({"role": r})
    return TP._fits(phs, layout.name or "")


def _clear_slides(prs):
    lst = prs.slides._sldIdLst
    for sid in list(lst):
        prs.part.drop_rel(sid.rId)
        lst.remove(sid)
    root = prs.part._element
    for ext in root.xpath("./p:extLst/p:ext[@uri='{521415D9-36F7-43E2-AB2F-B90AF26B5E84}']"):
        ext.getparent().remove(ext)                      # the section list names old slides
    for tag in ("custShowLst",):
        for el in root.findall(f"{{{_P}}}{tag}"):
            root.remove(el)


def _pick_layout(prs, fits: list, schema: str, wanted: str):
    """The template layout for one slide. `fits` is _fit_of() per layout."""
    if wanted:
        for lay in prs.slide_layouts:
            if (lay.name or "").strip().lower() == wanted.strip().lower():
                return lay
    by_fit = lambda f: [l for l, v in zip(prs.slide_layouts, fits) if v == f]  # noqa: E731
    order = {"title": ("title",), "bullets": ("bullets",),
             "two_column": ("two_column", "bullets"),
             "table": ("title_only", "bullets"), "chart": ("title_only", "bullets"),
             "image": ("title_only", "bullets")}[schema]
    for fit in order:
        cands = by_fit(fit)
        if cands:
            if schema == "bullets":
                cands.sort(key=lambda l: 0 if "content" in (l.name or "").lower() else 1)
            if schema == "title":
                cands.sort(key=lambda l: 0 if "title slide" in (l.name or "").lower() else 1)
            return cands[0]
    for lay in prs.slide_layouts:                        # any layout that has a title
        if any(_ptype(p) in _TEXT_KINDS for p in lay.placeholders):
            return lay
    return prs.slide_layouts[0]


# ── text sizing ──────────────────────────────────────────────────────────────

def _base_pt(prs, shape, is_title: bool) -> float:
    """The size the template gives this placeholder's first level."""
    cur, hops = shape, 0
    while cur is not None and hops < 4:
        v = cur._element.xpath("./p:txBody/a:lstStyle/a:lvl1pPr/a:defRPr/@sz")
        if v:
            return int(v[0]) / 100
        cur = getattr(cur, "_base_placeholder", None)
        hops += 1
    style = "titleStyle" if is_title else "bodyStyle"
    v = prs.slide_master._element.xpath(f"./p:txStyles/p:{style}/a:lvl1pPr/a:defRPr/@sz")
    return int(v[0]) / 100 if v else (32.0 if is_title else 20.0)


def _sizes(base: float):
    out, s = [], int(round(base))
    while s >= max(9, int(base * 0.45)):
        out.append(s)
        s -= 2 if s > 14 else 1
    return tuple(out) or (int(base),)


def _fill(prs, shape, paras, *, is_title=False, bullets=False, bold_first=False):
    """Put `paras` in a placeholder/text box: the template's own formatting, only
    shrunk when the text would not fit the box."""
    from pptx.enum.text import MSO_AUTO_SIZE             # noqa: PLC0415
    from pptx.util import Pt                             # noqa: PLC0415
    tf = shape.text_frame
    tf.clear()
    tf.word_wrap = True
    for i, text in enumerate(paras):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        r = p.add_run()
        r.text = text
        if bold_first and i == 0:
            r.font.bold = True
            ppr = p._p.get_or_add_pPr()
            for ch in list(ppr):
                if ch.tag in (f"{{{_A}}}buNone", f"{{{_A}}}buChar", f"{{{_A}}}buAutoNum"):
                    ppr.remove(ch)
            ppr.set("marL", "0")
            ppr.set("indent", "0")
            from lxml import etree                       # noqa: PLC0415
            etree.SubElement(ppr, f"{{{_A}}}buNone")
    w, h = (shape.width or 0) / 914400, (shape.height or 0) / 914400
    if w <= 0.3 or h <= 0.2:
        return
    own = shape.is_placeholder
    # a plain text box has no template size: start from a readable one and always set it
    base = _base_pt(prs, shape, is_title) if own else 22.0
    size = D.fit_size(paras, w - 0.2, h - 0.1, _sizes(base),
                      indent_in=0.4 if bullets else 0.0, gap_pt=6 if bullets else 0)
    if not own or size < round(base):
        for p in tf.paragraphs:
            for r in p.runs:
                r.font.size = Pt(size)
    tf.auto_size = MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE


# ── slide parts ──────────────────────────────────────────────────────────────

def _slots(slide):
    title, sub, body, other = None, None, [], []
    for ph in slide.placeholders:
        t = _ptype(ph)
        if t in _TEXT_KINDS:
            title = title or ph
        elif t == "SUBTITLE":
            sub = ph
        elif t in _BODY_KINDS:
            body.append(ph)
        elif t not in _FOOT_KINDS:
            other.append(ph)
    body.sort(key=lambda p: (round((p.left or 0) / 91440), p.placeholder_format.idx))
    return title, sub, body, other


def _drop(shape):
    shape._element.getparent().remove(shape._element)


def _area(prs, slide, title, body):
    """(x, y, w, h) in inches where a table, chart, picture frame or text boxes go."""
    sw, sh = prs.slide_width / 914400, prs.slide_height / 914400
    if body:
        b = body[0]
        if (b.width or 0) > 0 and (b.height or 0) > 0:
            return (b.left / 914400, b.top / 914400, b.width / 914400, b.height / 914400)
    x = (title.left / 914400) if title is not None and title.width else 0.8
    w = (title.width / 914400) if title is not None and title.width else sw - 1.6
    top = ((title.top + title.height) / 914400 + 0.25) if title is not None and title.height else 1.6
    bottom = sh - 0.9
    for ph in slide.slide_layout.placeholders:           # keep clear of the footer row
        if _ptype(ph) in _FOOT_KINDS and ph.top and ph.top / 914400 > sh * 0.6:
            bottom = min(bottom, ph.top / 914400 - 0.1)
    return (x, top, w, max(1.5, bottom - top))


def _textbox(slide, x, y, w, h):
    from pptx.util import Inches                         # noqa: PLC0415
    return slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))


def _title(prs, slide, title_shape, text: str):
    if title_shape is not None:
        _fill(prs, title_shape, [text], is_title=True)
        return
    # a layout with no title placeholder: a plain, theme-coloured heading
    from pptx.dml.color import RGBColor                  # noqa: PLC0415,F401
    from pptx.enum.dml import MSO_THEME_COLOR            # noqa: PLC0415
    from pptx.util import Pt                             # noqa: PLC0415
    sw = prs.slide_width / 914400
    tb = _textbox(slide, 0.8, 0.5, sw - 1.6, 1.0)
    tb.text_frame.word_wrap = True
    r = tb.text_frame.paragraphs[0].add_run()
    r.text = text
    r.font.size = Pt(D.fit_size([text], sw - 1.6, 1.0, (32, 28, 24, 20)))
    r.font.bold = True
    r.font.color.theme_color = MSO_THEME_COLOR.TEXT_2


def _bullets_into(prs, slide, shape, items, area, *, bold_first=False):
    """Fill a placeholder with the items, or a text box over `area` when the
    layout has no placeholder for them."""
    if shape is None:
        shape = _textbox(slide, *area)
    _fill(prs, shape, items, bullets=True, bold_first=bold_first)
    if shape.element.tag.endswith("}sp") and not shape.is_placeholder:
        for p in shape.text_frame.paragraphs:            # a text box has no bullet of its own
            for r in p.runs:
                r.text = ("•  " if not (bold_first and p is shape.text_frame.paragraphs[0]) else "") + r.text


def _theme(color_name):
    from pptx.enum.dml import MSO_THEME_COLOR            # noqa: PLC0415
    return getattr(MSO_THEME_COLOR, color_name)


def _clone_footers(prs, slide, layout, footer_text: str, number: int):
    """Footer text and slide number placeholders, copied from the layout (python-pptx
    does not add them itself)."""
    from lxml import etree                               # noqa: PLC0415
    for ph in layout.placeholders:
        t = _ptype(ph)
        if t not in ("FOOTER", "SLIDE_NUMBER"):
            continue
        if t == "FOOTER" and not footer_text:
            continue
        slide.shapes.clone_placeholder(ph)
        new = [s for s in slide.placeholders if s.placeholder_format.idx == ph.placeholder_format.idx
               and _ptype(s) == t]
        if not new:
            continue
        sp = new[-1]
        if t == "FOOTER":
            sp.text_frame.text = footer_text
        else:
            p = sp.text_frame.paragraphs[0]
            for r in list(p._p):
                if r.tag in (f"{{{_A}}}r", f"{{{_A}}}fld"):
                    p._p.remove(r)
            fld = etree.SubElement(p._p, f"{{{_A}}}fld",
                                   id="{B6F15528-21DE-4FAA-801E-634DDDAF4B2B}", type="slidenum")
            etree.SubElement(fld, f"{{{_A}}}rPr", lang="en-US")
            etree.SubElement(fld, f"{{{_A}}}t").text = str(number)
            end = p._p.find(f"{{{_A}}}endParaRPr")
            if end is not None:                          # endParaRPr must stay last
                p._p.remove(end)
                p._p.append(end)


def _footer_text_of(layout, profile: dict) -> str:
    for ph in layout.placeholders:
        if _ptype(ph) == "FOOTER" and ph.has_text_frame and ph.text_frame.text.strip():
            return ph.text_frame.text.strip()
    return profile.get("footer_text", "")


# ── the layouts ──────────────────────────────────────────────────────────────

def _s_title(prs, slide, s):
    title, sub, body, other = _slots(slide)
    _title(prs, slide, title, s["title"])
    target = sub or (body[0] if body else None)
    if target is not None:
        if s.get("subtitle"):
            _fill(prs, target, [s["subtitle"]])
        else:
            _drop(target)
    for x in other + [b for b in body if b is not target]:
        _drop(x)


def _s_bullets(prs, slide, s):
    title, sub, body, other = _slots(slide)
    _title(prs, slide, title, s["title"])
    area = _area(prs, slide, title, body)
    _bullets_into(prs, slide, body[0] if body else None, s["bullets"], area)
    for x in body[1:] + other + ([sub] if sub is not None else []):
        _drop(x)


def _s_two(prs, slide, s):
    title, sub, body, other = _slots(slide)
    _title(prs, slide, title, s["title"])
    texts = [(s[k]["heading"], s[k]["bullets"]) for k in ("left", "right")]
    if len(body) >= 2:
        for ph, (head, items) in zip(body[:2], texts):
            _fill(prs, ph, ([head] if head else []) + items, bullets=True,
                  bold_first=bool(head))
        for x in body[2:] + other + ([sub] if sub is not None else []):
            _drop(x)
        return
    x, y, w, h = _area(prs, slide, title, body)
    for ph in body + other + ([sub] if sub is not None else []):
        _drop(ph)
    gap = 0.4
    cw = (w - gap) / 2
    for i, (head, items) in enumerate(texts):
        tb = _textbox(slide, x + i * (cw + gap), y, cw, h)
        paras = ([head] if head else []) + items
        _fill(prs, tb, paras, bullets=True, bold_first=bool(head))
        for j, p in enumerate(tb.text_frame.paragraphs):
            if not (head and j == 0):
                for r in p.runs:
                    r.text = "•  " + r.text


def _free_area(prs, slide):
    title, sub, body, other = _slots(slide)
    area = _area(prs, slide, title, body)
    for ph in body + other + ([sub] if sub is not None else []):
        _drop(ph)
    return title, area


def _s_table(prs, slide, s):
    from pptx.enum.text import MSO_ANCHOR                # noqa: PLC0415
    from pptx.util import Inches, Pt                     # noqa: PLC0415
    title, (x, y, w, h) = _free_area(prs, slide)
    _title(prs, slide, title, s["title"])
    cols, rows = s["columns"], s["rows"]
    size, heights = D._table_heights(cols, rows, w, h)
    if sum(heights) > h:                                 # a smaller body area than ours
        k = h / sum(heights)
        heights = [v * k for v in heights]
        size = max(9, int(size * k))
    shape = slide.shapes.add_table(len(rows) + 1, len(cols), Inches(x), Inches(y),
                                   Inches(w), Inches(sum(heights)))
    tbl = shape.table
    for j in range(len(cols)):
        tbl.columns[j].width = Inches(w / len(cols))
    for i, cells in enumerate([cols] + rows):
        tbl.rows[i].height = Inches(heights[i])
        for j, text in enumerate(cells):
            cell = tbl.cell(i, j)
            cell.fill.solid()
            if i == 0:
                cell.fill.fore_color.theme_color = _theme("ACCENT_1")
            else:
                cell.fill.fore_color.theme_color = _theme("ACCENT_1" if i % 2 == 0 else "BACKGROUND_1")
                if i % 2 == 0:
                    cell.fill.fore_color.brightness = 0.85
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
            cell.margin_left = cell.margin_right = Inches(0.12)
            tf = cell.text_frame
            tf.word_wrap = True
            r = tf.paragraphs[0].add_run()
            r.text = text
            r.font.size = Pt(size)
            r.font.bold = (i == 0)
            r.font.color.theme_color = _theme("BACKGROUND_1" if i == 0 else "TEXT_1")


def _s_chart(prs, slide, s):
    from pptx.chart.data import CategoryChartData        # noqa: PLC0415
    from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION, XL_LEGEND_POSITION  # noqa: PLC0415
    from pptx.util import Inches, Pt                     # noqa: PLC0415
    title, (x, y, w, h) = _free_area(prs, slide)
    _title(prs, slide, title, s["title"])
    c = s["chart"]
    data = CategoryChartData()
    data.categories = c["categories"]
    for ser in c["series"]:
        data.add_series(ser["name"], ser["values"])
    kind = {"bar": XL_CHART_TYPE.COLUMN_CLUSTERED, "line": XL_CHART_TYPE.LINE_MARKERS,
            "pie": XL_CHART_TYPE.PIE}[c["kind"]]
    chart = slide.shapes.add_chart(kind, Inches(x), Inches(y), Inches(w), Inches(h), data).chart
    chart.has_title = False
    chart.font.size = Pt(14)
    chart.has_legend = len(c["series"]) > 1 or c["kind"] == "pie"
    if chart.has_legend:
        chart.legend.position = XL_LEGEND_POSITION.BOTTOM
        chart.legend.include_in_layout = False
    plot = chart.plots[0]
    accent = lambda i: _theme(f"ACCENT_{i % 6 + 1}")     # noqa: E731
    if c["kind"] == "pie":
        for i in range(len(c["categories"])):
            pt = plot.series[0].points[i]
            pt.format.fill.solid()
            pt.format.fill.fore_color.theme_color = accent(i)
        plot.has_data_labels = True
        plot.data_labels.number_format = "General"
        plot.data_labels.font.size = Pt(14)
        plot.data_labels.position = XL_LABEL_POSITION.OUTSIDE_END
    else:
        for i, ser in enumerate(plot.series):
            if c["kind"] == "bar":
                ser.format.fill.solid()
                ser.format.fill.fore_color.theme_color = accent(i)
            else:
                ser.format.line.color.theme_color = accent(i)
                ser.format.line.width = Pt(2.5)
                ser.marker.format.fill.solid()
                ser.marker.format.fill.fore_color.theme_color = accent(i)


def _s_image(prs, slide, s):
    from pptx.enum.shapes import MSO_SHAPE               # noqa: PLC0415
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN      # noqa: PLC0415
    from pptx.util import Inches                         # noqa: PLC0415
    title, (x, y, w, h) = _free_area(prs, slide)
    _title(prs, slide, title, s["title"])
    bullets = s["bullets"]
    iw = w * (0.55 if bullets else 1.0)
    frame = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(x + w - iw), Inches(y),
                                   Inches(iw), Inches(h))
    frame.fill.solid()
    frame.fill.fore_color.theme_color = _theme("BACKGROUND_2")
    frame.line.color.theme_color = _theme("TEXT_2")
    frame.line.dash_style = 4
    frame.shadow.inherit = False
    tf = frame.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    tf.margin_left = tf.margin_right = Inches(0.3)
    p = tf.paragraphs[0]
    p.alignment = PP_ALIGN.CENTER
    r = p.add_run()
    r.text = s["caption"]
    from pptx.util import Pt                             # noqa: PLC0415
    r.font.size = Pt(D.fit_size([s["caption"]], iw - 0.6, h - 0.6, (20, 18, 16, 14)))
    r.font.color.theme_color = _theme("TEXT_2")
    if bullets:
        gap = 0.4
        tb = _textbox(slide, x, y, w - iw - gap, h)
        _fill(prs, tb, bullets, bullets=True)
        for q in tb.text_frame.paragraphs:
            for rr in q.runs:
                rr.text = "•  " + rr.text


_BUILDERS = {"title": _s_title, "bullets": _s_bullets, "two_column": _s_two,
             "table": _s_table, "chart": _s_chart, "image": _s_image}


def build(entry: dict, path: str, template: dict) -> list:
    """Write the deck at `path` on the customer's template. Returns the layout
    names used, one per slide (for the report and the tests)."""
    from pptx import Presentation                        # noqa: PLC0415
    data, kind = TP.normalised_bytes(template["path"])
    prs = Presentation(io.BytesIO(data))
    _clear_slides(prs)
    fits = [_fit_of(l) for l in prs.slide_layouts]
    profile = template.get("profile") or {}
    footer = entry.get("footer", "")
    used = []
    for n, s in enumerate(entry["slides"], start=1):
        lay = _pick_layout(prs, fits, s["layout"], s.get("template_layout", ""))
        slide = prs.slides.add_slide(lay)
        _BUILDERS[s["layout"]](prs, slide, s)
        if _fit_of(lay) != "title" and s["layout"] != "title":
            _clone_footers(prs, slide, lay, footer or _footer_text_of(lay, profile), n)
        if s.get("notes"):
            slide.notes_slide.notes_text_frame.text = s["notes"]
        used.append(lay.name)
    prs.core_properties.title = entry["name"]
    prs.core_properties.author = "Prism"
    prs.save(path)
    return used
