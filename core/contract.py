"""What a step must PRODUCE — and what Prism does when it doesn't.

The problem this exists to solve
────────────────────────────────
Prism used to describe a step only in prose. The planner wrote "Your ONLY
task is: act as a senior technical writer … Deliverable Spec: … Non-Goals:
do NOT generate an actual .docx file", the engine appended its own rules,
and whatever came back was recorded as that step's result. Nothing ever
asked the one question a person actually cares about:

    the person asked for a document — is there a document?

So a run could end with every step green and no file, no picture and no
video anywhere on the disk. It did, repeatedly: a "make DOCX document"
run that produced 9,521 characters of Word-ready text in a chat window; a
reel run whose image step replied "I can't complete the requested PNG
generation" and was recorded as completed; a Claude step that DID build the
DOCX, which Prism then failed to collect and never mentioned again.

The fix is to stop treating the deliverable as something described in prose
and start treating it as a CONTRACT the step is checked against:

    kind      what has to exist when the step ends
    ────      ───────────────────────────────────────────────────────────
    text      a reply in the chat
    file      a document/deck/sheet/archive, downloaded and saved
    image     at least one generated picture, downloaded and saved
    video     a rendered file on disk
    data      a reply that the renderer's parser accepts
    links     rows/contacts (Apollo and friends)

Three things follow from a step having a kind, and all three are the point:

1. ONE line in the prompt says what to produce, written for that kind and
   that tool (`deliverable_line`) — replacing the paragraph of "DELIVERABLE
   SPEC / QUALITY BAR / NON-GOALS" the planner used to write for every step
   whether it fitted or not.
2. When the step ends, Prism checks (`missing`). A file step that came back
   as chat text is not "done" — it is asked once for the file
   (`reask`), and if the tool still answers in prose the text itself is
   written out as a real document (`document_from_text`) so the deliverable
   is never lost.
3. The run can say, at the end, which of the things the person asked for
   actually exist — instead of a row of green ticks over an empty folder.

Kinds are deliberately few. Six is enough to cover every stage Prism has,
and a list short enough that a chat model asked to pick one gets it right.
"""
from __future__ import annotations

import os
import re

#: Every kind a step can declare. Anything else is treated as unset.
KINDS = ("text", "file", "image", "video", "data", "links")

#: What a stage produces when nobody said otherwise. The planner may
#: override it per run (a research step asked for a spreadsheet is a `file`
#: step), but a plan that says nothing still knows what each stage is for —
#: which is what makes the contract safe to rely on for old plans, retries
#: and the add-ons that build their own stage lists.
_BY_STAGE = {
    "research": "text",
    "brains": "text",
    "content": "text",
    "summary": "text",
    "analysis": "text",
    "development": "text",
    "leads": "links",
    "visual": "image",
    "artwork": "image",
    "media": "video",
    "audio": "file",
    "presentation": "file",
    "format": "file",      # /boq's own label for its document step
    "write": "file",       # Gerber's
    "script": "text",
    "design": "data",      # read by the renderer, not by a person
    "motion_plan": "data",
}

#: A format named as the thing to RECEIVE. Unambiguous format words match on
#: their own; "excel" and "word" only when a file noun follows (or, for
#: "excel"/"word" after in/as/into, see _FILE_REQUEST), because both are
#: ordinary English ("make them excel at sales", "in a word"). "deck",
#: "slides" and "presentation" are ordinary English too, so they only count
#: after a verb that asks for one (pattern 3) and never after for/during/at.
#: Matched on word edges, never as substrings: the first version matched
#: "excel" inside "excellent" and "pdf" inside "summarise the attached PDF",
#: which turned ordinary writing steps into file steps.
_OFFICE_NOUN = (r"(?:files?|documents?|docs?|sheets?|spreadsheets?|workbooks?"
                r"|formats?|tables?|quotations?|quotes?|invoices?|reports?"
                r"|templates?|trackers?|budgets?|estimates?|lists?|summar(?:y|ies)"
                r"|letters?|proposals?|contracts?|agreements?|data|charts?"
                r"|schedules?|plans?|registers?|logs?|statements?|checklists?"
                r"|forms?|datasheets?|resumes?|cvs?|bills?|orders?|offers?)")
_WORD_NOUN = (r"(?:files?|documents?|docs?|formats?|quotations?|quotes?"
              r"|invoices?|reports?|templates?|letters?|proposals?|contracts?"
              r"|agreements?|resumes?|cvs?|datasheets?)")
_DECK = (r"(?:(?:slide\s*)?decks?|pitch\s+decks?|presentations?|slide\s*shows?"
         r"|slides?)(?!\s+(?:skills?|tips?|software|tools?|style|training"
         r"|coach\w*|anxiety|room|template|theme))")
_FMT = (r"(?<![A-Za-z0-9])(?P<fmt>\.?(?:docx|doc|pdf|xlsx|xls|csv|pptx|ppt)\b"
        r"|powerpoint\b|spreadsheet\b|" + _DECK + r"\b"
        r"|(?:ms\s+|microsoft\s+)?excel\s+" + _OFFICE_NOUN + r"\b"
        r"|(?:ms\s+|microsoft\s+)?word\s+" + _WORD_NOUN + r"\b)")

#: Request shapes:
#:   "in .docx", "as a PDF", "into a word document", "in Excel", "in MS Word"
#:   "DOCX document", "pdf report", "csv export"
#:   "make a pdf", "create an excel sheet of the leads", "send me a docx",
#:   "make an Excel quotation", "build a 5-slide deck", "make me a PPT"
_FILE_REQUEST = [re.compile(p, re.I) for p in (
    r"\b(?:in|as|into)\s+(?:an?\s+)?" + _FMT,
    # "in Excel", "as Excel", "in MS Word": no article, so "in a word" and
    # "to excel at" stay ordinary English.
    r"\b(?:in|as|into)\s+(?P<fmt>(?:(?:ms|microsoft)\s+)?(?:excel|word)\b"
    r"(?![\w'’-])(?!\s+(?:at|in|on|with|to|from|for|of|by)\b))",
    _FMT + r"\s+(?:file|document|doc|sheet|version|format|copy|report"
           r"|export)\b",
    r"\b(?:make|create|generate|produce|build|prepare|export|give|send"
    r"|convert|draft|design|put together|write|need|want)\b[^.?!\n]{0,30}?"
    + _FMT,
)]

#: A deck word is a request only when something asks for one; these words
#: before it mean it is the occasion, not the file ("slides for the meeting"
#: is still a request, "prepare for a presentation" is not).
_NOT_OUTPUT_BEFORE = {"for", "during", "after", "before", "at", "about", "of",
                      "on"}
_DECK_KEYS = {"deck", "decks", "slide", "slides", "slideshow", "slideshows",
              "presentation", "presentations", "pitch"}

#: Asking for a download without naming a format.
_DOWNLOAD_REQUEST = re.compile(
    r"\b(?:downloadable|download link|as a file|send me the file"
    r"|give me the file|(?:give me|send me|make|create|generate|provide)\s+(?:an?\s+)?(?:document|doc|file|report)"
    r"|as\s+a\s+(?:document|doc|file|report))\b", re.I)

#: The word right before a format that makes it the INPUT, not the output:
#: "the attached PDF", "this spreadsheet", "your deck".
_INPUT_BEFORE = {"the", "this", "that", "these", "those", "attached",
                 "uploaded", "given", "provided", "your", "my", "our", "his",
                 "her", "their", "its", "existing", "above", "same",
                 "इस", "यह", "ये", "उस", "અટૅચ", "આ", "એ", "इन"}

_EXT_OF = {"docx": ".docx", "doc": ".docx", "word": ".docx", "pdf": ".pdf",
           "xlsx": ".xlsx", "xls": ".xlsx", "excel": ".xlsx",
           "spreadsheet": ".xlsx", "csv": ".csv", "pptx": ".pptx",
           "ppt": ".pptx", "powerpoint": ".pptx", "deck": ".pptx",
           "decks": ".pptx", "slide": ".pptx", "slides": ".pptx",
           "slideshow": ".pptx", "presentation": ".pptx",
           "presentations": ".pptx", "pitch": ".pptx"}

# Hindi, Gujarati and Hinglish. People type the format word (in either script)
# and a make/give verb in the same sentence, in any order, so a request is: a
# format word and a verb in one sentence, and the format not being the thing
# being summarised ("PDF का सारांश बनाओ", "pdf se excel banao").
_INDIC_FMT = {
    ".xlsx": r"एक्सेल|एक्सल|એક્સેલ|એક્સલ|exel",
    ".pptx": r"पीपीटी|पावरपॉइंट|पावर\s?पॉइन्ट|प्रेज़?ें?टेशन|प्रेजेंटेशन|स्लाइड|"
             r"પીપીટી|પાવર\s?પોઇન્ટ|પાવર\s?પોઈન્ટ|પ્રેઝન્ટેશન|પ્રેઝેન્ટેશન|સ્લાઇડ",
    ".docx": r"वर्ड|વર્ડ",
    ".pdf": r"पीडीएफ|પીડીએફ",
    ".csv": r"सीएसवी|સીએસવી",
}
_INDIC_VERB = re.compile(
    r"बना|तैयार|भेज|चाहिए|चाहिये|दीजिए|दीजिये|दो(?![ऀ-ॿ])|दें(?![ऀ-ॿ])|"
    r"બનાવ|તૈયાર|મોકલ|જોઈએ|આપો|આપ(?![઀-૿])|"
    r"\b(?:bana\w*|tayyar|taiyar|bhej\w*|chahiye|chahie)\b", re.I)
_INDIC_OF = re.compile(r"^(?:का|की|के|से|ka|ki|ke|se|નો|ની|નું|ના|થી)$", re.I)
_SENTENCE = re.compile(r"[.?!।\n]+")


def _indic_formats(text: str) -> list[tuple[int, str]]:
    found = []
    pos = 0
    for sentence in _SENTENCE.split(text):
        start = text.find(sentence, pos) if sentence else pos
        pos = start + len(sentence)
        if not sentence.strip() or not _INDIC_VERB.search(sentence):
            continue
        hits = []
        for ext, pat in _INDIC_FMT.items():
            hits += [(m.start(), m.end(), ext)
                     for m in re.finditer(pat, sentence)]
        for kw, ext in (("excel", ".xlsx"), ("ppt", ".pptx"), ("pptx", ".pptx"),
                        ("powerpoint", ".pptx"), ("presentation", ".pptx"),
                        ("slides", ".pptx"), ("pdf", ".pdf"), ("docx", ".docx"),
                        ("word", ".docx"), ("csv", ".csv")):
            hits += [(m.start(), m.end(), ext) for m in
                     re.finditer(r"(?<![A-Za-z0-9])" + kw + r"(?![A-Za-z0-9])",
                                 sentence, re.I)]
        for a, b, ext in hits:
            before = sentence[:a].split()
            after = sentence[b:].split()
            if before and before[-1].strip(",:;") in _INPUT_BEFORE:
                continue
            if after and _INDIC_OF.match(after[0].strip(",:;")):
                continue        # "PDF का सारांश", "pdf se ...": that is the input
            found.append((start + a, ext))
    return sorted(found)


def _requested_formats(query: str) -> list[str]:
    """Every format the person asked to RECEIVE, in the order they said it,
    as the key into _EXT_OF."""
    text = query or ""
    found: list[tuple[int, str]] = []
    for pattern in _FILE_REQUEST:
        for m in pattern.finditer(text):
            before = text[:m.start("fmt")].split()
            after = text[m.end("fmt"):].split()
            # "give me in THIS pdf FORM" asks for the pdf; "summarise this pdf" gives one.
            says_output = bool(after) and after[0].lower().strip(".,:;") in (
                "form", "format", "version")
            if (before and before[-1].lower().strip(".,:;") in _INPUT_BEFORE
                    and not says_output):
                continue            # "the attached PDF" is what they gave you
            words = re.sub(r"^\.", "", re.sub(r"(?i)^(?:ms|microsoft)\s+", "",
                                              m.group("fmt").lower())).split()
            key = re.sub(r"s$", "", words[0]) if words[0] in (
                "slides", "decks") else words[0]
            if key in _DECK_KEYS or key == "slide":
                if {w.lower().strip(".,:;") for w in before[-4:]} & _NOT_OUTPUT_BEFORE:
                    continue        # "prepare for a presentation", "tips for a better deck"
                key = "deck"
            found.append((m.start("fmt"), key))
    found += [(pos, ext.lstrip(".")) for pos, ext in _indic_formats(text)]
    # The same format word can be seen by two patterns; keep each place once.
    seen: dict[int, str] = {}
    for pos, key in found:
        seen.setdefault(pos, key)
    return [key for _pos, key in sorted(seen.items())]


def clean(kind: str) -> str:
    """A kind we recognise, or "" — so a planner typo can never make a step
    unverifiable in a way nothing notices."""
    k = str(kind or "").strip().lower()
    return k if k in KINDS else ""


def wants_file(query: str) -> bool:
    """Did the person ask, in their own words, for something to download?"""
    return bool(_requested_formats(query)
                or _DOWNLOAD_REQUEST.search(query or ""))


def for_stage(stage: str, planner_kind: str = "",
              agent_cfg: dict | None = None) -> str:
    """The kind this step is held to, before the run looks at the request.

    1. the stage's own default — what this kind of step is usually for;
    2. the planner's choice for this run — except that it may not turn a
       picture, video or contacts step into a text step. The planner is
       shown an example with a kind on every line, and a model that copies
       "text" onto "Make the images" would otherwise switch off the image
       line in the prompt, the image check and the end-of-run check at once;
    3. what the tool can physically do (_within_reach).

    The person's own words are applied by file_step_index(), to ONE step —
    not here, where they made every writing step in the run a file step and
    asked a step in the middle for a file and a hand-off at the same time.
    """
    default = _BY_STAGE.get(stage, "text")
    kind = default
    chosen = clean(planner_kind)
    if chosen and not (default in ("image", "video", "links")
                       and chosen == "text"):
        kind = chosen
    return _within_reach(kind, agent_cfg or {})


#: Steps that WRITE, and so can be the one that hands back a requested file.
# "recheck" and "followup" are /boq's own labels for its verify-and-remake
# and plain follow-up stages (not in _BY_STAGE, so they default to "text")
# — added so a follow-up that asks for ".docx"/"as a file" in its own words,
# or through /boq's format picker, can be promoted to a `file` step the same
# way a fresh write-up already can, instead of only ever landing as chat
# text no matter what the person asked for.
_WRITING_STAGES = ("content", "brains", "summary", "development", "research",
                   "write", "format", "recheck", "followup")


def file_step_index(entries, query: str) -> int:
    """Which step hands back the file the person asked for, or -1.

    `entries` is [(stage, kind, agent_cfg)] in run order, kinds already
    resolved by for_stage(). One step: the LAST that writes and whose tool
    can return a file — the one whose answer is the finished piece. If the
    plan already has a file step, that step is the answer and nothing is
    promoted. A caller that knows a step is read by a program (a script
    feeding a renderer) passes its kind as "data", which rules it out.
    """
    if not wants_file(query):
        return -1
    if any(kind == "file" for _stage, kind, _cfg in entries):
        return -1
    for i in range(len(entries) - 1, -1, -1):
        stage, kind, cfg = entries[i]
        cfg = cfg or {}
        if kind != "text" or stage not in _WRITING_STAGES or cfg.get("local"):
            continue
        can = cfg.get("produces")
        if can and "file" not in can:
            continue
        return i
    return -1


def _within_reach(kind: str, agent_cfg: dict) -> str:
    """Downgrade a kind the assigned tool cannot deliver.

    `produces` comes from the tool's profile (agents.py). A tool held to
    something it cannot make fails every run with no way for the customer to
    fix it, so it is held to what it CAN make: text when it writes, else the
    first thing it produces — Apollo returns contacts, whatever the plan said.
    """
    can = agent_cfg.get("produces")
    if not can or kind in can:
        return kind
    return "text" if "text" in can else can[0]


# ── what the prompt says ─────────────────────────────────────────────────
#
# ONE line, appended once, in Prism's own voice. Not a section, not a rule
# sheet, and never two of them in the same message: the message that taught
# us this lesson carried the planner's "Deliverable Spec", the engine's
# "HOW THIS FITS IN" and a third block opening "THIS OVERRIDES EVERY OTHER
# FORMATTING INSTRUCTION", and the tool obeyed two of the three at once.

def deliverable_line(kind: str, agent_name: str = "",
                     agent_cfg: dict | None = None, ext: str = "") -> str:
    """The single sentence that says what to hand back.

    `ext` is named only when the person named a format. A deck tool asked
    for "a file" builds a deck; telling it ".docx" — which the first version
    did by default — asks Gamma for a Word document.
    """
    cfg = agent_cfg or {}
    if kind == "file":
        how = (cfg.get("file_hint") or "").strip()
        want = f" ({ext})" if ext else ""
        return ("Give me the finished result as a file I can download"
                f"{want} — build it here in {agent_name or 'this tool'}"
                " rather than pasting it into the chat."
                + (f" {how}" if how else ""))
    if kind == "image":
        return ("Reply with the picture itself, generated here. Not a "
                "description of it, not a prompt for another tool.")
    if kind == "video":
        return ("Reply with the finished video, made here in "
                f"{agent_name or 'this tool'}.")
    if kind == "data":
        return ("Reply in this chat with the JSON object and nothing else — "
                "no preamble, no explanation, and not in a side panel, "
                "canvas or artifact.")
    return ""              # text and links: the brief is the instruction


def label(kind: str) -> str:
    """How the plan screen names this step's deliverable, in plain words."""
    return {
        "file": "a file to download",
        "image": "pictures",
        "video": "a video file",
        "data": "a spec for the renderer",
        "links": "companies and contacts",
        "text": "a written answer",
    }.get(kind, "a written answer")


# ── what Prism checks afterwards ─────────────────────────────────────────

def missing(kind: str, *, texts=None, files: int = 0, images: int = 0) -> str:
    """Why this step did not meet its contract, or "" when it did.

    Deliberately blunt: the string is shown to the person, so it names the
    thing that is not there rather than the mechanism that failed.
    """
    has_text = any((t or "").strip() for t in (texts or []))
    if kind == "file":
        return "" if files else "no file came back — only chat text"
    if kind == "image":
        return "" if images else "no picture was generated"
    if kind == "video":
        return ""              # the renderer reports for itself
    if kind in ("text", "data", "links"):
        return "" if has_text else "nothing came back"
    return ""


def reask(kind: str, ext: str = "", query: str = "", task: str = "") -> str:
    """The one short follow-up sent in the same chat when a step missed its
    contract. Short on purpose — the tool still has everything it wrote a
    moment ago, so this is a correction, not a re-brief.

    A browser can nevertheless land on a fresh chat after a site reload or a
    recovered tab. Include the write step's original task (or the person's
    request when no stage prompt is available) in that case: a bare "give me
    that as a file" has no referent there and leads to the agent's unhelpful
    "I don't see anything earlier" reply.
    """
    if kind == "file":
        line = ("Please give me the finished result as a downloadable "
                f"{ext + ' ' if ext else ''}file, built here — the text in "
                "the chat is not what I need to keep.")
        original = " ".join((task or query or "").split())
        if original:
            # A stage prompt has already been trimmed by the planner; this
            # ceiling only protects the recovery path from a pasted report.
            line += f" Original task: {original[:1200]}"
        return line
    if kind == "image":
        return ("Please generate the image itself now and show it here — "
                "one picture, no description.")
    if kind == "data":
        return ("Please send that again as the JSON object only, written "
                "in this chat rather than in a side panel.")
    return ""


def wanted_ext(query: str) -> str:
    """The file the person asked for, from their own words. "" when they
    named no format — callers must then not invent one."""
    formats = _requested_formats(query)
    return _EXT_OF.get(formats[0], "") if formats else ""


#: What Prism can write itself from a step's text, if the tool will not.
#: A spreadsheet or a deck built by guessing at the structure of prose would
#: be a worse deliverable than an honest "not produced".
_WRITABLE = ("", ".docx", ".pdf", ".xlsx", ".md", ".csv", ".txt", ".pptx")


def can_write(ext: str) -> bool:
    return (ext or "") in _WRITABLE


def wants_structured(ext: str, text: str = "") -> bool:
    """Is this a file Prism asks the model to describe as JSON (core/filespec)
    rather than write as Markdown? Spreadsheets and CSV always; a Word or PDF
    document when the text it would be made from holds a table. Plain prose
    stays on the Markdown path."""
    from . import filespec                                  # noqa: PLC0415
    if ext in (".xlsx", ".csv", ".pptx"):
        return True
    return ext in (".docx", ".pdf") and filespec.has_markdown_table(text)


# ── the last resort: write the document ourselves ────────────────────────

_HEADING = re.compile(r"^(#{1,4})\s+(.*)$")
_BULLET = re.compile(r"^\s*[-*•]\s+(.*)$")


def document_from_text(text: str, out_dir: str, stem: str,
                       ext: str = ".docx",
                       design: dict | None = None) -> tuple[str, str]:
    """Write a step's chat answer out as a real document.

    The honest fallback for the case this module was written for: the person
    asked for a document, the tool wrote it in the chat instead, and asking
    once did not change that. The words exist; only the file was missing.
    Writing it here means the run still ends with something in Prism
    Artifacts to open, and the customer is told plainly that Prism made the
    file from the tool's text rather than the tool making it.

    Returns (path, note). ("", "") when there is nothing to write, or the
    format is one Prism cannot build from prose — never an exception, since
    the text itself is already saved in the run.
    """
    text = (text or "").strip()
    if not text or not can_write(ext) or ext == ".pptx":
        return "", ""           # a deck guessed from prose would be a worse file than none
    if ext == ".csv":
        # CSV is data: only a real table in the text, made through the spec so
        # it gets the BOM and the formula guard (core/filespec.py).
        from . import filespec                              # noqa: PLC0415
        data = filespec.spec_from_markdown_table(text, stem, "csv")
        if not data:
            return "", ""
        try:
            made = filespec.render(data, out_dir)
        except filespec.FileSpecError:
            return "", ""
        return made[0]["path"], "Prism made this CSV from the table in the AI's answer"
    # A spreadsheet is only made when the answer holds a real table; building
    # one from prose would be a worse deliverable than an honest "not produced".
    if ext == ".xlsx" and not re.search(r"^\s*\|.+\|\s*$", text, re.M):
        return "", ""
    os.makedirs(out_dir, exist_ok=True)
    # A real PDF is drawn by Qt's own text engine (no extra library, works in
    # the frozen app). Only when that is unavailable (the terminal CLI without
    # PySide6) is the Word file written instead, and the difference said.
    if ext == ".pdf":
        try:
            path = _write_pdf(text, os.path.join(out_dir, stem + ".pdf"))
            return path, "Prism made this PDF from the AI's answer"
        except Exception:                                    # noqa: BLE001
            pass
    if ext == ".xlsx":
        try:
            path = _write_xlsx(text, os.path.join(out_dir, stem + ".xlsx"))
            return path, "Prism made this Excel file from the AI's answer"
        except Exception:                                    # noqa: BLE001
            ext = ".docx"
    if ext in ("", ".docx", ".pdf"):
        try:
            path = os.path.join(out_dir, stem + ".docx")
            used = ""
            if ext != ".pdf" and design and design.get("kind_wanted") == "docx":
                try:
                    from . import docx_template             # noqa: PLC0415
                    if design["mode"] == "template":
                        docx_template.build(_blocks_of_text(text), stem, path, design)
                    else:
                        _write_docx(text, path, design["profile"])
                    used = f" using {design['name']}"
                except Exception:                            # noqa: BLE001
                    pass                # the plain document below still lands
            if not used:
                _write_docx(text, path)
            note = "Prism saved the step's own text as a Word document" + used
            if ext == ".pdf":
                note += " (a PDF can't be made on this computer)"
            return path, note
        except Exception:                                    # noqa: BLE001
            ext = ".md"        # python-docx missing or unhappy — fall through

    try:
        path = os.path.join(out_dir, stem + ext)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        return path, "Prism saved the step's own text as a file"
    except OSError:
        return "", ""


def _write_pdf(text: str, path: str) -> str:
    """Markdown into a real PDF with Qt's text engine (headings, lists, bold,
    tables, code). Needs PySide6; raises if it is not there."""
    from PySide6.QtCore import QMarginsF                       # noqa: PLC0415
    from PySide6.QtGui import (QGuiApplication, QPageLayout,   # noqa: PLC0415
                               QPageSize, QPdfWriter, QTextDocument)
    if QGuiApplication.instance() is None:
        import os as _os                                       # noqa: PLC0415
        _os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        global _QAPP
        _QAPP = QGuiApplication(["prism"])
    doc = QTextDocument()
    doc.setDefaultStyleSheet(
        "body{font-family:'Helvetica','Arial',sans-serif;font-size:11pt}"
        "h1{font-size:20pt}h2{font-size:16pt}h3{font-size:13pt}"
        "pre,code{font-family:'Courier New',monospace;background:#eee}"
        "td,th{padding:4px;border:1px solid #999}")
    doc.setMarkdown(text)
    writer = QPdfWriter(path)
    writer.setPageSize(QPageSize(QPageSize.A4))
    writer.setPageMargins(QMarginsF(18, 18, 18, 18), QPageLayout.Millimeter)
    doc.print_(writer)
    return path


_QAPP = None


def _write_xlsx(text: str, path: str) -> str:
    """The Markdown tables in `text` become sheets; prose with no table goes in
    one column. Raises if openpyxl is missing."""
    from openpyxl import Workbook                              # noqa: PLC0415
    wb = Workbook()
    ws = wb.active
    n = 0
    rows = []
    for line in text.splitlines():
        if line.strip().startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if all(set(c) <= set("-: ") for c in cells):
                continue
            rows.append(cells)
        elif rows:
            n += 1
            for r in rows:
                ws.append(r)
            ws = wb.create_sheet(f"Table {n + 1}")
            rows = []
    for r in rows:
        ws.append(r)
    if ws.max_row == 1 and ws.max_column == 1 and ws["A1"].value is None:
        for line in text.splitlines():
            if line.strip():
                ws.append([line.strip()])
    wb.save(path)
    return path


def _blocks_of_text(text: str) -> list:
    """The three shapes _write_docx reads, as filespec blocks."""
    out: list = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        head, bullet = _HEADING.match(line), _BULLET.match(line)
        if head:
            out.append({"type": "heading", "level": len(head.group(1)),
                        "text": head.group(2).strip()})
        elif bullet:
            out.append({"type": "bullets", "items": [bullet.group(1).strip()]})
        else:
            out.append({"type": "paragraph", "text": line})
    return out


def _write_docx(text: str, path: str, reference: dict | None = None) -> str:
    """Markdown-ish chat text into a Word file with real headings.

    Not a Markdown renderer — deliberately. What arrives is what a chat tool
    writes: '## Section', '- bullet', blank lines between paragraphs. Those
    three shapes carry the structure a reader needs; anything cleverer would
    be guessing at the rest.
    """
    from docx import Document                       # noqa: PLC0415
    doc = Document()
    if reference:
        from . import docx_template                 # noqa: PLC0415
        docx_template.apply_reference(doc, reference)
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        head = _HEADING.match(line)
        if head:
            doc.add_heading(head.group(2).strip(), level=min(len(head.group(1)), 4))
            continue
        bullet = _BULLET.match(line)
        if bullet:
            doc.add_paragraph(bullet.group(1).strip(), style="List Bullet")
            continue
        doc.add_paragraph(line.strip())
    doc.save(path)
    return path


# ── what the whole run owed the person ───────────────────────────────────

def promised(stages) -> list[str]:
    """The kinds this run is expected to end with, from its resolved steps.

    `stages` is [(stage, kind)] AFTER file_step_index() has been applied, so
    a requested file is already carried by the step that owes it. Kept here
    rather than in the run loop so the CLI, the GUI and the tests all answer
    the question the same way.
    """
    want: list[str] = []
    for _stage, kind in stages:
        if kind in ("file", "image", "video") and kind not in want:
            want.append(kind)
    return want


def shortfall(want: list[str], got: dict) -> list[str]:
    """Which promised deliverables are not on disk. `got` maps kind -> count."""
    return [k for k in want if not got.get(k)]
