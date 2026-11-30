"""
Customer templates, step two: the library, the choice, and what the AI is told
──────────────────────────────────────────────────────────────────────────────
A customer registers a PowerPoint or Word template ONCE (a copy and its profile
go to ~/.prism/templates/) and can also attach one to a single request. Prism
works out, from the wording and the file, whether an attached .pptx/.docx is a
TEMPLATE ("use this template", "in this format", a .potx/.dotx), a STYLE EXAMPLE
("make it look like this") or SOURCE MATERIAL (everything else, as before).

The AI never receives a template file or its sample text: `system_addendum`
is the whole of what is added to the request, and it holds only the profile
built by core/template_profile.py. The customer's own file is never modified.

    register(path, name, mode)   list_templates()   remove(id)   set_default(id)
    mark_roles(attachments, request)      sets att["role"] on every attachment
    choose(ext, request, attachments)  -> (Chosen | None, [notes])
    system_addendum(chosen)               the text sent to the AI about it
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid

from . import template_profile as TP
from .template_profile import TemplateError

MAX_LIBRARY = 30
MAX_NAME = 60
MAX_PROFILE_JSON = 7000     # characters of profile the AI is given

# ── the library ──────────────────────────────────────────────────────────────


def root() -> str:
    """Next to config.json, so a sandboxed config path sandboxes the library."""
    from . import config                                  # noqa: PLC0415
    return os.path.join(os.path.dirname(config.CONFIG_PATH), "templates")


def _index_path() -> str:
    return os.path.join(root(), "index.json")


def _load() -> list:
    try:
        with open(_index_path(), encoding="utf-8") as f:
            data = json.load(f)
        return [e for e in data.get("templates", []) if isinstance(e, dict) and e.get("id")]
    except (OSError, ValueError):
        return []


def _save(entries: list) -> None:
    os.makedirs(root(), exist_ok=True)
    tmp = _index_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "templates": entries}, f, ensure_ascii=False, indent=1)
    os.replace(tmp, _index_path())


def _clean_name(name: str, fallback: str) -> str:
    n = " ".join(str(name or "").split())[:MAX_NAME]
    return n or fallback


def list_templates() -> list[dict]:
    """Registered templates, newest first: id, name, kind (pptx/docx), mode
    (template/reference), default, added, layouts (pptx), logo."""
    out = []
    for e in sorted(_load(), key=lambda e: -float(e.get("added", 0))):
        prof = profile_of(e)
        out.append({**e, "layouts": [l["name"] for l in prof.get("layouts", [])],
                    "logo": bool(prof.get("logo"))})
    return out


def file_of(entry: dict) -> str:
    return os.path.join(root(), entry["file"]) if entry.get("file") else ""


def profile_of(entry: dict) -> dict:
    try:
        with open(os.path.join(root(), entry["id"] + ".profile.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, KeyError):
        return {}


def register(path: str, name: str = "", mode: str = "template",
             make_default: bool | None = None) -> dict:
    """Read the file, store a clean copy and its profile. A Word/PowerPoint
    template is kept as a file (the writer builds from it); a style example
    (mode "reference", also any PDF) is kept as its profile only. Raises
    TemplateError. The original is only read."""
    mode = "reference" if mode == "reference" else "template"
    if str(path).lower().endswith(".pdf"):
        mode = "reference"
    entries = _load()
    if len(entries) >= MAX_LIBRARY:
        raise TemplateError(f"The library holds {MAX_LIBRARY} templates already; "
                            "remove one first.")
    base = os.path.splitext(os.path.basename(str(path)))[0]
    if mode == "reference":
        prof = TP.reference_profile(path)
        kind, data = prof.get("kind", ""), b""
    else:
        prof = TP.extract_profile(path)
        data, kind = TP.normalised_bytes(path)
    eid = uuid.uuid4().hex[:10]
    name = _clean_name(name, base)
    if any(e["name"].lower() == name.lower() for e in entries):
        raise TemplateError(f"You already have a template called \"{name}\". "
                            "Pick another name or remove the old one.")
    os.makedirs(root(), exist_ok=True)
    fname = ""
    if data:
        fname = f"{eid}.{kind}"
        with open(os.path.join(root(), fname), "wb") as f:
            f.write(data)
    with open(os.path.join(root(), eid + ".profile.json"), "w", encoding="utf-8") as f:
        json.dump(prof, f, ensure_ascii=False, indent=1)
    first_of_kind = not any(e["kind"] == kind and e.get("default") for e in entries)
    entry = {"id": eid, "name": name, "kind": kind, "mode": mode, "file": fname,
             "sha256": hashlib.sha256(data).hexdigest() if data else "",
             "added": time.time(),
             "default": bool(first_of_kind if make_default is None else make_default)}
    if entry["default"]:
        for e in entries:
            if e["kind"] == kind:
                e["default"] = False
    entries.append(entry)
    _save(entries)
    return entry


def find(key: str) -> dict | None:
    k = str(key or "").strip().lower()
    for e in _load():
        if k in (e["id"].lower(), e["name"].lower()):
            return e
    return None


def remove(key: str) -> bool:
    e = find(key)
    if not e:
        return False
    for fn in (e.get("file"), e["id"] + ".profile.json"):
        if fn:
            try:
                os.remove(os.path.join(root(), fn))
            except OSError:
                pass
    left = [x for x in _load() if x["id"] != e["id"]]
    if e.get("default"):
        for x in sorted(left, key=lambda x: -float(x.get("added", 0))):
            if x["kind"] == e["kind"]:
                x["default"] = True
                break
    _save(left)
    return True


def set_default(key: str) -> bool:
    e = find(key)
    if not e:
        return False
    entries = _load()
    for x in entries:
        if x["kind"] == e["kind"]:
            x["default"] = (x["id"] == e["id"])
    _save(entries)
    return True


# ── is an attached file a template, an example, or material? ─────────────────

_TEMPLATE_WORDS = re.compile(
    r"\btemplate\b|\bletter ?head\b|\bin (this|the same|our|my|the attached) "
    r"(format|style|layout|design|look)\b|\b(this|our|my|the same|company|attached) "
    r"(format|layout)\b|\bsame (format|layout|style|design|look)\b|\bas (the |a |our |my )?"
    r"(format|template|layout)\b|\bfollow (this|the|our|my)\b.{0,25}\b(format|style|layout|template|design)\b"
    r"|\bas per (this|the|our)\b.{0,15}\b(format|template)\b|\bmaster slide\b"
    r"|टेम्प?लेट|फ़?ॉर्मेट|ટેમ્પ?લેટ|ફોર્મેટ", re.I)
_REFERENCE_WORDS = re.compile(
    r"\b(look|looks|looking|feel|feels) like (this|it|the attached|that)\b|\bsimilar (to|style|look)\b"
    r"|\bstyle of (this|the attached|that)\b|\b(same|alike) as (this|the attached)\b"
    r"|\binspired by\b|\bmodel(l?ed)? (it )?(on|after)\b|\bin the style of\b|\bsame vibe\b"
    r"|\breference (deck|document|file|pdf|design)\b", re.I)
_NO_TEMPLATE = re.compile(r"\b(no|without|ignore|skip|don'?t use)\b.{0,12}\btemplates?\b", re.I)

OFFICE_EXTS = (".pptx", ".potx", ".docx", ".dotx")
# words that name the thing itself (stronger than "same format")
_NAMED = re.compile(r"\btemplate\b|\bletter ?head\b|\bmaster slide\b|टेम्प?लेट|ટેમ્પ?લેટ", re.I)
# jobs done TO the attached file: "same format" then means keep its contents
_ON_THE_FILE = re.compile(r"\b(translat\w+|summari[sz]\w+|proof ?read\w*|review|extract|convert|"
                          r"correct|analy[sz]e|check)\b", re.I)
_NAME_HINT = re.compile(r"template|letter[ _-]?head|brand|master", re.I)


def classify_all(paths: list, request: str) -> list:
    """For each attached path: "template", "reference" or "material".

    Deliberately conservative, because calling a source file a template would
    hide its contents from the AI: a template is only ever a Word/PowerPoint
    file (or .potx/.dotx), never for a request for a spreadsheet, and with
    several candidates only the one the file name or format points at. A PDF is
    only an example when the words ask for its look."""
    from . import contract                                # noqa: PLC0415
    text = request or ""
    wanted = contract.wanted_ext(text)
    exts = [os.path.splitext(str(p))[1].lower() for p in paths]
    names = [os.path.basename(str(p)) for p in paths]
    roles = ["template" if e in (".potx", ".dotx") else "material" for e in exts]
    if _NO_TEMPLATE.search(text) or wanted in (".xlsx", ".csv"):
        return roles
    asked_template = bool(_NAMED.search(text) or (_TEMPLATE_WORDS.search(text)
                                                  and not _ON_THE_FILE.search(text)))
    asked_look = bool(_REFERENCE_WORDS.search(text))
    office = [i for i, e in enumerate(exts) if e in (".pptx", ".docx")]
    if asked_template or asked_look:
        picks = office
        if len(picks) > 1:
            hinted = [i for i in picks if _NAME_HINT.search(names[i])]
            same = [i for i in picks if exts[i] == wanted]
            picks = hinted if len(hinted) == 1 else same if len(same) == 1 else []
        for i in picks:
            roles[i] = "template" if asked_template else "reference"
        pdfs = [i for i, e in enumerate(exts) if e == ".pdf"]
        if not office and len(pdfs) == 1 and "template" not in roles:
            if asked_look or (wanted in (".pptx", ".docx") and len(paths) == 1):
                roles[pdfs[0]] = "reference"
    else:
        # no wording at all: a file called "...template..." for that same format
        for i in office:
            if _NAME_HINT.search(names[i]) and wanted == exts[i]:
                roles[i] = "template"
    return roles


def mark_roles(attachments, request: str) -> None:
    """Give every attachment a "role" ("template", "reference", "material";
    "template_error" when it was meant as one but cannot be read). A template
    or example loses its extracted text (so no consumer can paste it into a
    prompt) and carries its profile in att["_profile"] instead. Safe to call
    again: a file already marked a template stays one (a follow-up request never
    turns it back into content); a "material" file can be promoted."""
    # a file this task itself made (a follow-up) is always material
    items = [a for a in (attachments or []) if isinstance(a, dict) and not a.get("_deliverable")]
    roles = classify_all([a.get("path", "") for a in items], request)
    for att, role in zip(items, roles):
        if att.get("role") not in (None, "", "material"):
            continue
        if role == "material":
            att["role"] = "material"
            continue
        try:
            att["_profile"] = (TP.reference_profile(att["path"]) if role == "reference"
                               else TP.extract_profile(att["path"]))
            att["role"] = role
        except TemplateError as e:
            att["role"], att["role_error"] = "template_error", str(e)
        att["text"] = ""
        att["truncated"] = False
        att["profile"] = ""


def attachment_note(att: dict) -> str:
    """What a prompt says about a template/example attachment instead of its text."""
    name = att.get("name", "file")
    if att.get("role") == "template_error":
        return (f"── {name}: meant as a template or example but it could not be read "
                f"({att.get('role_error', '')}). Its contents are NOT available.\n")
    what = ("a TEMPLATE the finished file will be built on" if att.get("role") == "template"
            else "a STYLE EXAMPLE the finished file should resemble")
    prof = att.get("_profile") or {}
    bits = []
    if prof.get("layouts"):
        bits.append("layouts: " + ", ".join(l["name"] for l in prof["layouts"][:12]))
    if prof.get("kind") == "docx":
        bits.append("styles: " + ", ".join(list((prof.get("styles") or {}))[:8]))
    return (f"── {name} is {what}. It is NOT source material: do not copy, quote or "
            "summarise anything it contains; only its look is used, and Prism applies "
            "that itself after you write the content."
            + (f" ({'; '.join(bits)})" if bits else "") + "\n")


# ── choosing the template for one request ────────────────────────────────────

def _chosen(source: str, name: str, mode: str, kind: str, path: str, prof: dict) -> dict:
    # kind_wanted: the file type being made (a reference may be of another kind)
    return {"source": source, "name": name, "mode": mode, "kind_wanted": kind,
            "kind": kind, "path": path, "profile": prof}


def is_design(att) -> bool:
    """An attachment that is a template or style example, never content."""
    return isinstance(att, dict) and att.get("role") in ("template", "reference", "template_error")


def split(attachments) -> tuple[list, list]:
    """(material, designs). Call mark_roles() first."""
    items = list(attachments or [])
    return ([a for a in items if not is_design(a)], [a for a in items if is_design(a)])


def wanted_kind(designs: list) -> str:
    """".pptx" / ".docx" for an attached template when no format was named."""
    for a in designs or []:
        if a.get("role") == "template" and (a.get("_profile") or {}).get("kind") in ("pptx", "docx"):
            return "." + a["_profile"]["kind"]
    return ""


def choose(ext: str, request: str, attachments=None) -> tuple[dict | None, list]:
    """(the template/example to use, notes for the person). `ext` is the
    wanted file type (".pptx" or ".docx"); nothing is chosen for others."""
    kind = ext.lstrip(".").lower()
    notes: list = []
    if _NO_TEMPLATE.search(request or ""):
        return None, notes
    if kind not in ("pptx", "docx"):
        notes += [f"{a.get('name')} was not applied: Prism applies templates to "
                  "PowerPoint and Word files only." for a in attachments or [] if is_design(a)]
        return None, notes
    for att in attachments or []:
        role = att.get("role")
        if role == "template_error":
            notes.append(f"{att.get('name')}: {att.get('role_error')}")
        if role not in ("template", "reference") or not att.get("_profile"):
            continue
        prof = att["_profile"]
        if role == "template" and prof.get("kind") == kind:
            return _chosen("attached", att["name"], "template", kind, att["path"], prof), notes
        if role == "reference":
            return _chosen("attached", att["name"], "reference", kind, "", prof), notes
        if role == "template":
            notes.append(f"{att['name']} is a {prof.get('kind')} template, but the file "
                         f"asked for is {kind}, so it was not used.")
    everything = _load()
    entries = [e for e in everything if e["kind"] == kind]
    low = (request or "").lower()
    # named in the request: its own kind, or a style example of any kind
    pick = next((e for e in everything
                 if (e["kind"] == kind or e["mode"] == "reference")
                 and re.search(r"(?<!\w)" + re.escape(e["name"].lower()) + r"(?!\w)", low)), None)
    if pick is None:
        pick = next((e for e in entries if e.get("default")), None)
    if pick is None and len(entries) == 1:
        pick = entries[0]
    if pick is None:
        return None, notes
    prof = profile_of(pick)
    if not prof:
        return None, notes
    path = file_of(pick)
    if pick["mode"] == "template":
        if not (path and os.path.isfile(path)):
            notes.append(f"Your template \"{pick['name']}\" is missing from the library.")
            return None, notes
        if hashlib.sha256(open(path, "rb").read()).hexdigest() != pick.get("sha256"):
            notes.append(f"Your template \"{pick['name']}\" changed on disk, so it was not used.")
            return None, notes
    return _chosen("library", pick["name"], pick["mode"], kind,
                   path if pick["mode"] == "template" else "", prof), notes


# ── what the AI is told ──────────────────────────────────────────────────────

def _shrink(prof: dict) -> dict:
    """A profile that fits MAX_PROFILE_JSON: drop the per-placeholder sizes,
    then the extra layouts."""
    p = json.loads(json.dumps(prof))
    p.pop("observed", None)
    if len(json.dumps(p)) > MAX_PROFILE_JSON and p.get("layouts"):
        for l in p["layouts"]:
            l["placeholders"] = [x["role"] for x in l["placeholders"]]
    if len(json.dumps(p)) > MAX_PROFILE_JSON and p.get("layouts"):
        p["layouts"] = p["layouts"][:20]
    if len(json.dumps(p)) > MAX_PROFILE_JSON and p.get("paragraph_styles"):
        p["paragraph_styles"] = p["paragraph_styles"][:25]
    return p


def profile_for_ai(chosen: dict) -> dict:
    """Exactly the profile that leaves the computer for this template."""
    return _shrink(chosen["profile"])


def system_addendum(chosen: dict | None) -> str:
    """The text added to the file tool's system prompt. The only thing the AI
    learns about the template. "" when there is none."""
    if not chosen:
        return ""
    prof = profile_for_ai(chosen)
    blob = json.dumps(prof, ensure_ascii=False, separators=(",", ":"))
    if chosen["mode"] == "reference":
        return ("\n\nSTYLE EXAMPLE (best effort): the person wants the file to look like an "
                "example they gave. You are NOT shown it; only this summary of its look. "
                "Prism applies the font and colours itself. Write the content as usual; do "
                "not mention colours or fonts.\nSTYLE: " + blob)
    if chosen["kind"] == "pptx":
        return ("\n\nCUSTOMER TEMPLATE: the deck is built on the person's own PowerPoint "
                "template; its masters, colours, fonts, logo and footer come with it. You are "
                "NOT shown the template or its sample slides, only this profile of its real "
                "layouts. Use the same slide format as above. On each slide you MAY add "
                "\"template_layout\": the EXACT name of the layout below that suits it (a layout's "
                "\"fits\" says what it is for: title, bullets, two_column, title_only; its "
                "placeholders and sizes say how much text it holds). Leave it out and Prism "
                "chooses. Do not add a footer, logo or slide numbers; the template has them "
                "(footer_text shows what it prints). Do not mention colours or fonts.\n"
                "TEMPLATE PROFILE: " + blob)
    return ("\n\nCUSTOMER TEMPLATE: the document is built on the person's own Word template; "
            "its styles, header, footer, logo and page setup come with it. You are NOT shown "
            "the template or its sample text, only this profile. Use the same blocks as above "
            "(headings use the template's Heading styles, bullets and tables get its styles). "
            "Do not write a letterhead, company name, address or page numbers if header_text or "
            "footer_text already shows them. Do not mention fonts or colours.\n"
            "TEMPLATE PROFILE: " + blob)


def summary_line(chosen: dict) -> str:
    """One plain sentence about what was sent to the AI."""
    what = ("its layout names and sizes, colours, fonts and footer text"
            if chosen["profile"].get("kind") == "pptx"
            else "its style names, fonts, page setup and header and footer text")
    if chosen["mode"] == "reference":
        what = "a short summary of its fonts and colours"
    return (f"Using {'style example' if chosen['mode'] == 'reference' else 'template'}: "
            f"{chosen['name']}. Only {what} go to the AI; the file and its text stay "
            "on this computer.")
