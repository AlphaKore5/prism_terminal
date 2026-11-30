"""
Customer templates, step one: READ the file locally and boil it down to a profile
─────────────────────────────────────────────────────────────────────────────────
`extract_profile(path)` opens a customer's .pptx/.potx or .docx/.dotx on THIS
computer (no network, no AI, no macros: the file is only parsed as XML) and
returns a small JSON-able dict: layout names and what each can hold, theme
colours and fonts, slide or page size, header/footer text, whether a logo
exists. That profile is the ONLY thing about the template that is ever sent to
the AI. The sample text on the template's slides and in its body is never
copied into it.

`reference_profile(path)` does the same, best effort, for an example the person
wants Prism to look like (a finished deck or document, or a PDF): colours,
fonts, size. It is labelled "best effort" because a PDF carries no layouts.

Every failure is a `TemplateError` whose text is meant for the customer.

THE PROFILE (pptx)
    {"kind": "pptx", "mode": "template",
     "slide": {"width_in": 13.33, "height_in": 7.5},
     "theme": {"colors": {"dark1": "1F2933", "accent1": "..", ...},
               "heading_font": "Calibri Light", "body_font": "Calibri"},
     "layouts": [{"name": "Title Slide", "fits": "title",
                  "placeholders": [{"role": "title", "idx": 0, "w_in": 9, "h_in": 1.5}, ...],
                  "logo": true, "background": "dark"}, ...],
     "footer_text": "Acme Ltd", "slide_numbers": true, "logo": true,
     "sample_slides": {"count": 3, "layouts_used": ["Title Slide", ...]}}

THE PROFILE (docx)
    {"kind": "docx", "mode": "template",
     "page": {"width_in": 8.27, "height_in": 11.69, "margins_in": [1, 1, 1, 1]},
     "fonts": {"body": "Calibri", "heading": "Calibri Light"},
     "styles": {"Normal": {"font": "Calibri", "size_pt": 11, "color": null}, "Heading 1": {...}},
     "paragraph_styles": ["Normal", "Heading 1", "List Bullet", ...],
     "table_styles": ["Table Grid", "Acme Table"],
     "header_text": "ACME LTD", "footer_text": "...", "logo": true, "page_numbers": true,
     "sample_paragraphs": 12}
"""
from __future__ import annotations

import io
import os
import re
import zipfile

MAX_FILE_BYTES = 80 * 1024 * 1024          # a template is a few MB; 80 is generous
MAX_UNPACKED_BYTES = 400 * 1024 * 1024     # zip-bomb guard: total after unzipping
MAX_ENTRIES = 5000
MAX_RATIO = 250                            # per entry, ignored for tiny entries
MAX_LAYOUTS = 60
MAX_TEXT = 120

PPTX_EXTS = (".pptx", ".potx")
DOCX_EXTS = (".docx", ".dotx")
MACRO_EXTS = (".pptm", ".potm", ".ppsm", ".docm", ".dotm")


class TemplateError(ValueError):
    """The template could not be used; the message is for the customer."""


# ── safe opening ─────────────────────────────────────────────────────────────

_CT_FIXES = {
    "application/vnd.openxmlformats-officedocument.presentationml.template.main+xml":
        "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml":
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
}


def kind_of(path: str) -> str:
    """"pptx", "docx" or "" from the extension (.potx is a pptx, .dotx a docx)."""
    ext = os.path.splitext(str(path))[1].lower()
    return "pptx" if ext in PPTX_EXTS else "docx" if ext in DOCX_EXTS else ""


def normalised_bytes(path: str) -> tuple[bytes, str]:
    """(the file as an ordinary .pptx/.docx, its kind), after every safety check.
    The customer's file is only read. A template's content type is rewritten to
    the normal one so python-pptx / python-docx will open it."""
    p = os.path.expanduser(str(path))
    ext = os.path.splitext(p)[1].lower()
    name = os.path.basename(p)
    if ext in MACRO_EXTS:
        raise TemplateError(f"{name} is a macro-enabled file. Prism does not run macros "
                            "and cannot use it as a template; in Office choose "
                            "Save As and pick the plain .pptx or .docx type.")
    kind = kind_of(p)
    if not kind:
        raise TemplateError(f"{name}: Prism can use a PowerPoint (.pptx, .potx) or Word "
                            "(.docx, .dotx) file as a template.")
    if not os.path.isfile(p):
        raise TemplateError(f"{name} was not found.")
    size = os.path.getsize(p)
    if size > MAX_FILE_BYTES:
        raise TemplateError(f"{name} is {size // (1024 * 1024)} MB; a template over "
                            f"{MAX_FILE_BYTES // (1024 * 1024)} MB is not accepted. "
                            "Remove big pictures or sample slides and try again.")
    if size == 0:
        raise TemplateError(f"{name} is empty.")
    with open(p, "rb") as f:
        raw = f.read()
    if raw[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise TemplateError(f"{name} is an old-format or password-protected Office file. "
                            "Open it in Office, remove the password if there is one, "
                            "and Save As a .pptx or .docx.")
    try:
        zin = zipfile.ZipFile(io.BytesIO(raw))
        infos = zin.infolist()
    except zipfile.BadZipFile:
        raise TemplateError(f"{name} is damaged or is not really a {kind} file "
                            "(it cannot be opened as one). Re-save it from Office.") from None
    if len(infos) > MAX_ENTRIES:
        raise TemplateError(f"{name} has too many internal parts ({len(infos)}); "
                            "it is not accepted as a template.")
    total = 0
    for i in infos:
        total += i.file_size
        if i.flag_bits & 1:
            raise TemplateError(f"{name} is encrypted. Remove the password and try again.")
        if i.file_size > 1_000_000 and i.compress_size and i.file_size / i.compress_size > MAX_RATIO:
            raise TemplateError(f"{name} looks like a decompression bomb and was not opened.")
    if total > MAX_UNPACKED_BYTES:
        raise TemplateError(f"{name} unpacks to more than {MAX_UNPACKED_BYTES // (1024 * 1024)} "
                            "MB; it is not accepted as a template.")
    names = {i.filename for i in infos}
    if "[Content_Types].xml" not in names:
        raise TemplateError(f"{name} is not an Office file ([Content_Types].xml is missing).")
    main = "ppt/presentation.xml" if kind == "pptx" else "word/document.xml"
    if main not in names:
        raise TemplateError(f"{name} is not a {'PowerPoint' if kind == 'pptx' else 'Word'} file "
                            f"({main} is missing).")
    out = io.BytesIO()
    try:
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
            for i in infos:
                if re.search(r"(^|/)vbaProject", i.filename):
                    continue                         # a macro payload is never carried over
                data = zin.read(i.filename)
                if i.filename == "[Content_Types].xml":
                    s = data.decode("utf-8", "replace")
                    for a, b in _CT_FIXES.items():
                        s = s.replace(a, b)
                    data = s.encode("utf-8")
                zout.writestr(i.filename, data)
    except (zipfile.BadZipFile, OSError, RuntimeError, zipfile.LargeZipFile) as e:
        raise TemplateError(f"{name} could not be read ({type(e).__name__}).") from None
    return out.getvalue(), kind


def _open_pptx(data: bytes, name: str):
    from pptx import Presentation                        # noqa: PLC0415
    try:
        return Presentation(io.BytesIO(data))
    except Exception as e:                               # noqa: BLE001
        raise TemplateError(f"{name} could not be read as a PowerPoint file "
                            f"({type(e).__name__}).") from None


def _open_docx(data: bytes, name: str):
    import docx                                          # noqa: PLC0415
    try:
        return docx.Document(io.BytesIO(data))
    except Exception as e:                               # noqa: BLE001
        raise TemplateError(f"{name} could not be read as a Word file "
                            f"({type(e).__name__}).") from None


# ── small helpers ────────────────────────────────────────────────────────────

_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_NS = {"a": _A, "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
       "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
       "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}
_CLR_NAMES = ("dk1", "lt1", "dk2", "lt2", "accent1", "accent2", "accent3",
              "accent4", "accent5", "accent6", "hlink", "folHlink")
_CLR_LABEL = {"dk1": "dark1", "lt1": "light1", "dk2": "dark2", "lt2": "light2"}


def _theme_of(blob: bytes) -> dict:
    from lxml import etree                               # noqa: PLC0415
    try:
        root = etree.fromstring(blob, etree.XMLParser(resolve_entities=False,
                                                       no_network=True))
    except Exception:                                    # noqa: BLE001
        return {}
    colors = {}
    scheme = root.find(".//a:clrScheme", _NS)
    if scheme is not None:
        for n in _CLR_NAMES:
            el = scheme.find(f"a:{n}", _NS)
            if el is None or not len(el):
                continue
            c = el[0]
            v = c.get("val") if c.tag.endswith("srgbClr") else c.get("lastClr")
            if v and re.fullmatch(r"[0-9A-Fa-f]{6}", v):
                colors[_CLR_LABEL.get(n, n)] = v.upper()

    def font(tag):
        el = root.find(f".//a:fontScheme/a:{tag}/a:latin", _NS)
        return (el.get("typeface") or "") if el is not None else ""
    return {"colors": colors, "heading_font": font("majorFont"),
            "body_font": font("minorFont")}


def _lum(hex6: str) -> float:
    r, g, b = (int(hex6[i:i + 2], 16) / 255 for i in (0, 2, 4))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _short(text, n=MAX_TEXT) -> str:
    return " ".join(str(text or "").split())[:n]


def _in(emu) -> float:
    return round((emu or 0) / 914400, 2)


# ── PowerPoint ───────────────────────────────────────────────────────────────

_ROLE = {"TITLE": "title", "CENTER_TITLE": "title", "VERTICAL_TITLE": "title",
         "SUBTITLE": "subtitle", "BODY": "body", "VERTICAL_BODY": "body",
         "OBJECT": "content", "VERTICAL_OBJECT": "content", "PICTURE": "picture",
         "CHART": "chart", "TABLE": "table", "MEDIA_CLIP": "media",
         "ORG_CHART": "diagram", "DATE": "date", "FOOTER": "footer",
         "SLIDE_NUMBER": "slide_number", "HEADER": "header"}


def _role(ph) -> str:
    try:
        return _ROLE.get(ph.placeholder_format.type.name, "other")
    except Exception:                                    # noqa: BLE001
        return "other"


def _has_picture(shapes, depth=0) -> bool:
    from pptx.enum.shapes import MSO_SHAPE_TYPE          # noqa: PLC0415
    for sh in shapes:
        try:
            if sh.shape_type == MSO_SHAPE_TYPE.PICTURE:
                return True
            if depth < 3 and sh.shape_type == MSO_SHAPE_TYPE.GROUP and _has_picture(sh.shapes, depth + 1):
                return True
        except Exception:                                # noqa: BLE001
            continue
    return False


def _bg_dark(element, colors: dict):
    """True/False when the element sets a solid background, None when it does not."""
    bg = element.find(".//p:cSld/p:bg", _NS)
    if bg is None:
        return None
    clr = bg.find(".//a:srgbClr", _NS)
    if clr is not None:
        return _lum(clr.get("val", "FFFFFF")) < 0.4
    sch = bg.find(".//a:schemeClr", _NS)
    if sch is not None:
        key = {"bg1": "light1", "tx1": "dark1", "bg2": "light2", "tx2": "dark2",
               "dk1": "dark1", "lt1": "light1", "dk2": "dark2", "lt2": "light2"}.get(
                   sch.get("val"), sch.get("val"))
        if colors.get(key):
            return _lum(colors[key]) < 0.4
    return None


def _fits(phs: list, name: str) -> str:
    roles = [p["role"] for p in phs]
    body = sum(r in ("body", "content") for r in roles)
    low = name.lower()
    if "title" in roles and "subtitle" in roles and body == 0:
        return "title"
    if "title slide" in low or "cover" in low:
        return "title"
    if "title" in roles and body == 1:
        return "bullets"
    if "title" in roles and body == 2:
        return "two_column"
    if "title" in roles and body == 0 and not {"picture", "chart", "table"} & set(roles):
        return "title_only"
    if "title" not in roles and body == 0:
        return "blank"
    return "other"


def _pptx_profile(prs, name: str) -> dict:
    layouts_all = list(prs.slide_layouts)
    if not layouts_all:
        raise TemplateError(f"{name} has no slide layouts, so there is nothing to follow.")
    theme = {}
    try:
        from pptx.opc.constants import RELATIONSHIP_TYPE as RT   # noqa: PLC0415
        theme = _theme_of(prs.slide_master.part.part_related_by(RT.THEME).blob)
    except Exception:                                    # noqa: BLE001
        pass
    colors = theme.get("colors", {})
    master = prs.slide_master
    master_logo = _has_picture(master.shapes)
    master_dark = _bg_dark(master._element, colors)
    footer_text, numbers = "", False
    out_layouts = []
    for lay in layouts_all[:MAX_LAYOUTS]:
        phs = []
        for ph in lay.placeholders:
            role = _role(ph)
            if role in ("date", "footer", "slide_number"):
                if role == "slide_number":
                    numbers = True
                if role == "footer" and not footer_text:
                    footer_text = _short(ph.text_frame.text) if ph.has_text_frame else ""
                continue
            phs.append({"role": role, "idx": ph.placeholder_format.idx,
                        "w_in": _in(ph.width), "h_in": _in(ph.height)})
        shows_master = lay._element.get("showMasterSp") != "0"
        dark = _bg_dark(lay._element, colors)
        if dark is None:
            dark = master_dark
        out_layouts.append({
            "name": _short(lay.name, 60), "fits": _fits(phs, lay.name or ""),
            "placeholders": phs,
            "logo": _has_picture(lay.shapes) or (master_logo and shows_master),
            "background": "dark" if dark else "light"})
    for ph in master.placeholders:
        if _role(ph) == "footer" and not footer_text and ph.has_text_frame:
            footer_text = _short(ph.text_frame.text)
        if _role(ph) == "slide_number":
            numbers = True
    used, seen = [], set()
    fonts_used: dict = {}
    colors_used: dict = {}
    for k, sl in enumerate(prs.slides):
        if k < 40:
            lname = _short(sl.slide_layout.name, 60)
            if lname not in seen and len(used) < 20:
                seen.add(lname)
                used.append(lname)
            for el in sl._element.iter(f"{{{_A}}}latin"):
                t = el.get("typeface")
                if t and not t.startswith("+"):
                    fonts_used[t] = fonts_used.get(t, 0) + 1
            for el in sl._element.iter(f"{{{_A}}}srgbClr"):
                c = (el.get("val") or "").upper()
                if len(c) == 6:
                    colors_used[c] = colors_used.get(c, 0) + 1
            if not footer_text:
                for ph in sl.placeholders:
                    if _role(ph) == "footer" and ph.has_text_frame:
                        footer_text = _short(ph.text_frame.text)
    top = lambda d, n: [k for k, _ in sorted(d.items(), key=lambda kv: -kv[1])[:n]]  # noqa: E731
    prof = {
        "kind": "pptx", "mode": "template",
        "slide": {"width_in": _in(prs.slide_width), "height_in": _in(prs.slide_height)},
        "theme": theme, "layouts": out_layouts,
        "footer_text": footer_text, "slide_numbers": numbers,
        "logo": master_logo or any(l["logo"] for l in out_layouts),
        "sample_slides": {"count": len(prs.slides), "layouts_used": used},
    }
    if len(prs.slides):
        prof["observed"] = {"fonts": top(fonts_used, 3), "colors": top(colors_used, 4)}
    return prof


# ── Word ─────────────────────────────────────────────────────────────────────

def _docx_theme(doc) -> dict:
    try:
        for part in doc.part.package.iter_parts():
            if str(part.partname).startswith("/word/theme/"):
                return _theme_of(part.blob)
    except Exception:                                    # noqa: BLE001
        pass
    return {}


def _style_font(style, theme: dict, defaults: dict) -> dict:
    """font / size / colour of a style, walking up its base styles."""
    font, size, color, bold = None, None, None, None
    st, hops = style, 0
    while st is not None and hops < 12:
        f = st.font
        if font is None and f.name:
            font = f.name
        if size is None and f.size:
            size = round(f.size.pt, 1)
        if color is None:
            try:
                if f.color is not None and f.color.rgb is not None:
                    color = str(f.color.rgb)
            except Exception:                            # noqa: BLE001
                pass
        if bold is None and f.bold is not None:
            bold = bool(f.bold)
        # a theme font (asciiTheme) is stored on rFonts, not in .name
        if font is None:
            rf = st.element.find(".//w:rPr/w:rFonts", _NS)
            if rf is not None:
                t = rf.get(f"{{{_NS['w']}}}asciiTheme") or ""
                font = (theme.get("heading_font") if "major" in t else
                        theme.get("body_font") if "minor" in t else None)
        st, hops = st.base_style, hops + 1
    return {"font": font or defaults.get("font"), "size_pt": size or defaults.get("size"),
            "color": color, "bold": bool(bold)}


def _docx_defaults(doc, theme: dict) -> dict:
    d = {"font": theme.get("body_font") or None, "size": None}
    try:
        rpr = doc.styles.element.find(".//w:docDefaults/w:rPrDefault/w:rPr", _NS)
        if rpr is not None:
            rf = rpr.find("w:rFonts", _NS)
            if rf is not None:
                w = _NS["w"]
                d["font"] = (rf.get(f"{{{w}}}ascii")
                             or (theme.get("body_font") if "minor" in (rf.get(f"{{{w}}}asciiTheme") or "")
                                 else theme.get("heading_font") if "major" in (rf.get(f"{{{w}}}asciiTheme") or "")
                                 else None) or d["font"])
            sz = rpr.find("w:sz", _NS)
            if sz is not None:
                d["size"] = int(sz.get(f"{{{_NS['w']}}}val")) / 2
    except Exception:                                    # noqa: BLE001
        pass
    return d


def _hf_info(hf) -> tuple[str, bool, bool]:
    """(text, has_image, has_page_field) of a header or footer."""
    texts = [p.text for p in hf.paragraphs if p.text.strip()]
    for t in hf.tables:
        for row in t.rows:
            for c in row.cells:
                texts += [p.text for p in c.paragraphs if p.text.strip()]
    xml = hf._element.xml if hasattr(hf._element, "xml") else ""
    image = "<w:drawing" in xml or "<w:pict" in xml or "<w:object" in xml
    page = bool(re.search(r"PAGE\b", xml)) and ("instrText" in xml or "fldSimple" in xml)
    return _short(" | ".join(dict.fromkeys(texts)), 200), image, page


_STOCK_TABLE = re.compile(r"^(Normal Table|(Light|Medium|Dark|Colorful) (Shading|List|Grid)\b.*)$")


def _docx_profile(doc, name: str) -> dict:
    from docx.enum.style import WD_STYLE_TYPE            # noqa: PLC0415
    theme = _docx_theme(doc)
    defaults = _docx_defaults(doc, theme)
    para, tables, used_names = [], [], set()
    for s in doc.styles:
        if s.type == WD_STYLE_TYPE.PARAGRAPH:
            para.append(s.name)
        elif s.type == WD_STYLE_TYPE.TABLE:
            if not _STOCK_TABLE.match(s.name):
                tables.append(s.name)
    for p in doc.paragraphs:
        used_names.add(p.style.name)
    key = ["Normal", "Title", "Heading 1", "Heading 2", "Heading 3",
           "List Bullet", "List Number"]
    styles = {}
    for n in key:
        try:
            styles[n] = _style_font(doc.styles[n], theme, defaults)
        except KeyError:
            continue
    sec = doc.sections[0]
    htext, himg, _ = _hf_info(sec.header)
    ftext, fimg, fpage = _hf_info(sec.footer)
    if sec.different_first_page_header_footer:
        t2, i2, _ = _hf_info(sec.first_page_header)
        htext = htext or t2
        himg = himg or i2
        t3, i3, p3 = _hf_info(sec.first_page_footer)
        ftext, fimg, fpage = ftext or t3, fimg or i3, fpage or p3
    return {
        "kind": "docx", "mode": "template",
        "page": {"width_in": _in(sec.page_width), "height_in": _in(sec.page_height),
                 "margins_in": [_in(sec.top_margin), _in(sec.right_margin),
                                _in(sec.bottom_margin), _in(sec.left_margin)]},
        "fonts": {"body": (styles.get("Normal") or {}).get("font") or theme.get("body_font") or "",
                  "heading": (styles.get("Heading 1") or {}).get("font") or theme.get("heading_font") or ""},
        "theme": theme, "styles": styles,
        "paragraph_styles": [n for n in para if not n.startswith(("TOC", "toc"))][:60],
        "table_styles": tables[:20],
        "header_text": htext, "footer_text": ftext,
        "logo": bool(himg or fimg), "page_numbers": fpage,
        "sample_paragraphs": sum(1 for p in doc.paragraphs if p.text.strip()),
    }


# ── public ───────────────────────────────────────────────────────────────────

def extract_profile(path: str) -> dict:
    """The profile of a customer's template. Raises TemplateError."""
    name = os.path.basename(str(path))
    data, kind = normalised_bytes(path)
    try:
        if kind == "pptx":
            return _pptx_profile(_open_pptx(data, name), name)
        return _docx_profile(_open_docx(data, name), name)
    except TemplateError:
        raise
    except Exception as e:                               # noqa: BLE001
        raise TemplateError(f"{name} could not be analysed ({type(e).__name__}); "
                            "it may be damaged. Re-save it from Office and try again.") from None


# Reference by example (best effort) --------------------------------------------------

_CORE_FONTS = {"helvetica": "Arial", "arial": "Arial", "times": "Times New Roman",
               "timesnewroman": "Times New Roman", "courier": "Courier New",
               "calibri": "Calibri", "cambria": "Cambria", "verdana": "Verdana",
               "georgia": "Georgia", "tahoma": "Tahoma"}
_STYLE_WORDS = re.compile(r"(?i)[-,]?(bold|italic|oblique|regular|roman|medium|light|"
                          r"semibold|black|mt|ps|psmt|narrow|condensed)+$")


def _family(base: str) -> str:
    n = str(base or "").lstrip("/")
    n = re.sub(r"^[A-Z]{6}\+", "", n)
    n = n.replace("#20", " ")
    for _ in range(3):
        n = _STYLE_WORDS.sub("", n)
    key = re.sub(r"[^a-z]", "", n.lower())
    for k, v in _CORE_FONTS.items():
        if key.startswith(k):
            return v
    return n.strip() or ""


def _pdf_reference(path: str, name: str) -> dict:
    try:
        from pypdf import PdfReader                      # noqa: PLC0415
    except Exception:                                    # noqa: BLE001
        raise TemplateError("Reading a PDF example needs the PDF reader, which is not "
                            "available on this computer.") from None
    if os.path.getsize(path) > MAX_FILE_BYTES:
        raise TemplateError(f"{name} is too large to use as an example.")
    try:
        reader = PdfReader(path)
        if reader.is_encrypted:
            raise TemplateError(f"{name} is password protected; Prism cannot read it.")
        pages = list(reader.pages[:6])
    except TemplateError:
        raise
    except Exception as e:                               # noqa: BLE001
        raise TemplateError(f"{name} could not be read as a PDF ({type(e).__name__}).") from None
    if not pages:
        raise TemplateError(f"{name} has no pages.")
    fonts: dict = {}
    colors: dict = {}
    images = 0
    rgb = re.compile(rb"(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(?:rg|RG)\b")
    for k, pg in enumerate(pages):
        try:
            res = pg.get("/Resources") or {}
            res = res.get_object() if hasattr(res, "get_object") else res
            for _, f in (res.get("/Font") or {}).items():
                fam = _family(f.get_object().get("/BaseFont", ""))
                if fam:
                    fonts[fam] = fonts.get(fam, 0) + 1
            if k == 0:
                for _, x in (res.get("/XObject") or {}).items():
                    if x.get_object().get("/Subtype") == "/Image":
                        images += 1
            data = pg.get_contents().get_data()[:2_000_000]
            for m in rgb.finditer(data):
                try:
                    v = [max(0.0, min(1.0, float(g))) for g in m.groups()]
                except ValueError:
                    continue
                h = "".join(f"{round(c * 255):02X}" for c in v)
                colors[h] = colors.get(h, 0) + 1
        except Exception:                                # noqa: BLE001
            continue
    mb = pages[0].mediabox
    return _reference_from(fonts, colors, {
        "kind": "pdf", "page": {"width_in": round(float(mb.width) / 72, 2),
                                "height_in": round(float(mb.height) / 72, 2)},
        "images_on_first_page": images})


def _sat(h: str) -> float:
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    mx, mn = max(r, g, b), min(r, g, b)
    return 0.0 if mx == 0 else (mx - mn) / mx


def _reference_from(fonts: dict, colors: dict, base: dict) -> dict:
    ranked = sorted(colors.items(), key=lambda kv: -kv[1])
    colourful = [c for c, _ in ranked if _sat(c) > 0.25 and 0.08 < _lum(c) < 0.9]
    # text colour: dark and not itself the accent
    darks = [c for c, _ in ranked if _lum(c) < 0.3 and c not in colourful]
    darks = darks or [c for c, _ in ranked if _lum(c) < 0.2]
    font = max(fonts, key=fonts.get) if fonts else ""
    prof = dict(base)
    prof.update({"mode": "reference", "confidence": "best effort",
                 "style": {"font": font, "accent": colourful[0] if colourful else "",
                           "accents": colourful[:4],
                           "ink": darks[0] if darks else ""}})
    return prof


def reference_profile(path: str) -> dict:
    """A best-effort STYLE profile (fonts, colours, size) of an example the
    person wants Prism to look like. For .pptx/.docx it comes from the real
    theme and what the file actually uses; for a PDF from its fonts and fills."""
    name = os.path.basename(str(path))
    ext = os.path.splitext(name)[1].lower()
    if ext == ".pdf":
        return _pdf_reference(os.path.expanduser(str(path)), name)
    full = extract_profile(path)
    fonts: dict = {}
    colors: dict = {}
    if full["kind"] == "pptx":
        obs = full.get("observed", {})
        for f in obs.get("fonts", []):
            fonts[f] = fonts.get(f, 0) + 5
        for c in obs.get("colors", []):
            colors[c] = colors.get(c, 0) + 5
        th = full["theme"]
        fonts[th.get("body_font", "")] = fonts.get(th.get("body_font", ""), 0) + 1
        for k, c in th.get("colors", {}).items():
            if k.startswith("accent"):
                colors[c] = colors.get(c, 0) + 2
        base = {"kind": "pptx", "slide": full["slide"]}
    else:
        th = full["theme"]
        for st in full["styles"].values():
            if st.get("font"):
                fonts[st["font"]] = fonts.get(st["font"], 0) + 1
            if st.get("color"):
                colors[st["color"].upper()] = colors.get(st["color"].upper(), 0) + 3
        for k, c in th.get("colors", {}).items():
            if k.startswith("accent"):
                colors[c] = colors.get(c, 0) + 1
        base = {"kind": "docx", "page": full["page"]}
    fonts.pop("", None)
    return _reference_from(fonts, colors, base)
