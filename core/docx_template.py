"""
Customer templates (Word): build the .docx FROM the customer's file
──────────────────────────────────────────────────────────────────
`build(entry, path, template)` opens a clean copy of the customer's .docx/.dotx
(only read), removes its sample body, and writes the document's blocks using
the template's own styles. Header, footer, logo, fonts, margins and page size
stay exactly as they are. A style the template does not have is replaced by a
close one (never an error). `apply_reference` is the best-effort "look like this
example": its font and colours on Prism's own blank document.
"""
from __future__ import annotations

import copy
import io

from . import template_profile as TP

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _q(tag):
    return f"{{{_W}}}{tag}"


def clear_body(doc) -> None:
    """Empty the body, keep one section (the first: the letterhead page setup)
    with its headers and footers, and keep a picture-only paragraph at the very
    top (a logo placed in the body)."""
    body = doc.element.body
    sections = [s for s in body.iter(_q("sectPr"))
                if s.getparent().tag in (_q("body"), _q("pPr"))]
    keep_sect = None
    if sections:
        keep_sect = copy.deepcopy(sections[0])
    keep = []
    for child in list(body):
        if child.tag != _q("p"):
            break
        has_pic = child.find(f".//{_q('drawing')}") is not None or child.find(f".//{_q('pict')}") is not None
        text = "".join(t.text or "" for t in child.iter(_q("t"))).strip()
        if has_pic and not text:
            for s in child.findall(f"{_q('pPr')}/{_q('sectPr')}"):
                s.getparent().remove(s)
            keep.append(child)
            continue
        if text:
            break
    for child in list(body):
        if child not in keep:
            body.remove(child)
    if keep_sect is not None:
        body.append(keep_sect)
    # Pictures, links, charts, comments and footnote text that only the sample
    # body used must not travel into the new file.
    used = set()
    for el in doc.element.iter():
        for k, v in el.attrib.items():
            if k.startswith("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"):
                used.add(v)
    for rid, rel in list(doc.part.rels.items()):
        kind = rel.reltype.rsplit("/", 1)[-1]
        if (kind in ("image", "hyperlink", "chart", "oleObject", "package") and rid not in used) \
                or kind in ("comments", "commentsExtended", "commentsIds", "commentsExtensible",
                            "glossaryDocument", "people"):
            del doc.part.rels[rid]


def _style(doc, *names):
    for n in names:
        try:
            return doc.styles[n]
        except KeyError:
            continue
    return None


def _para(doc, text, style=None, prefix=""):
    p = doc.add_paragraph()
    if style is not None:
        p.style = style
    p.add_run(prefix + text)
    return p


def write_blocks(doc, blocks: list) -> None:
    """The filespec blocks, in the styles `doc` actually has."""
    from docx.enum.style import WD_STYLE_TYPE            # noqa: PLC0415
    from docx.shared import Pt                           # noqa: PLC0415
    tables = [s for s in doc.styles if s.type == WD_STYLE_TYPE.TABLE]
    own = [s for s in tables if not TP._STOCK_TABLE.match(s.name) and s.name != "Table Grid"]
    table_style = own[0] if own else _style(doc, "Table Grid")
    number = 0
    for b in blocks:
        t = b["type"]
        if t != "numbered":
            number = 0
        if t == "heading":
            level = min(max(int(b["level"]), 1), 9)
            st = _style(doc, *[f"Heading {n}" for n in range(level, 0, -1)], "Title")
            p = _para(doc, b["text"], st)
            if st is None:
                p.runs[0].bold = True
                p.runs[0].font.size = Pt(max(12, 18 - 2 * level))
        elif t == "paragraph":
            _para(doc, b["text"])
        elif t in ("bullets", "numbered"):
            st = _style(doc, "List Bullet" if t == "bullets" else "List Number")
            fallback = None if st is not None else _style(doc, "List Paragraph")
            for x in b["items"]:
                if t == "numbered":
                    number += 1
                prefix = "" if st is not None else ("•  " if t == "bullets" else f"{number}. ")
                _para(doc, x, st or fallback, prefix)
        elif t == "code":
            run = doc.add_paragraph().add_run(b["text"])
            run.font.name = "Courier New"
            run.font.size = Pt(9)
        else:
            table = doc.add_table(rows=1, cols=len(b["columns"]))
            if table_style is not None:
                table.style = table_style
            else:
                _borders(table)
            for i, c in enumerate(b["columns"]):
                cell = table.rows[0].cells[i]
                cell.text = c
                for r in cell.paragraphs[0].runs:
                    r.bold = True
            for row in b["rows"]:
                cells = table.add_row().cells
                for i, c in enumerate(row):
                    cells[i].text = c


def _borders(table):
    from docx.oxml import OxmlElement                    # noqa: PLC0415
    from docx.oxml.ns import qn                          # noqa: PLC0415
    box = OxmlElement("w:tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        e = OxmlElement(f"w:{side}")
        e.set(qn("w:val"), "single")
        e.set(qn("w:sz"), "4")
        e.set(qn("w:color"), "999999")
        box.append(e)
    table._tbl.tblPr.append(box)


def open_template(template: dict):
    import docx                                          # noqa: PLC0415
    data, _ = TP.normalised_bytes(template["path"])
    doc = docx.Document(io.BytesIO(data))
    clear_body(doc)
    return doc


def build(blocks: list, name: str, path: str, template: dict) -> None:
    doc = open_template(template)
    write_blocks(doc, blocks)
    doc.core_properties.title = name
    doc.core_properties.author = "Prism"
    doc.save(path)


def apply_reference(doc, profile: dict) -> None:
    """The example's font and colours on `doc`'s Normal and Heading styles."""
    from docx.oxml.ns import qn                          # noqa: PLC0415
    from docx.shared import RGBColor                     # noqa: PLC0415
    st = (profile or {}).get("style") or {}
    font, accent = st.get("font"), st.get("accent") or st.get("ink")
    for name in ("Normal", "Title", "Heading 1", "Heading 2", "Heading 3"):
        s = _style(doc, name)
        if s is None:
            continue
        if font:
            s.font.name = font
            rf = s.element.get_or_add_rPr().find(qn("w:rFonts"))
            if rf is not None:
                for a in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
                    rf.attrib.pop(qn(a), None)
        if accent and name != "Normal":
            s.font.color.rgb = RGBColor.from_string(accent)
