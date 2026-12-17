"""Customer addresses off a tax invoice, as a Word sheet of address labels.

Two halves, both independent of the database:

* `read_address()` finds the Bill To / Ship To block on page one of an invoice
  and turns the Ship To party into the lines of one label:

      M/S SAMPLE TRADERS LLP
      No.21, 4th A Main Road, 2nd Stage
      Bengaluru Urban-560038-Karnataka
      Ph: 9000000001

* `build_docx()` lays labels out the way the office's hand-made sheets do —
  "To" over each address, bold, two across and six down an A4 page, each in a
  light box to cut along — as an ordinary, editable .docx written with the
  standard library (no python-docx, the same way the reports page writes its
  own .xlsx). Spaces left on the last sheet take Acme Exports's own "From"
  label, as on the office's From sheet.

Nothing is stored. A label is printed, stuck on a box and thrown away with it,
so — like the box stickers — there is no record here for anyone to look up.

Reading the address
-------------------

Words are taken from their positions, not from `extract_text()`, because Bill
To and Ship To sit side by side and the flattened text interleaves them. The
"Ship" of the "Ship To" heading splits the page into the two columns.

    Bill To :                         Ship To :
    Name    :  MR  Arun Kumar          Name  :  MR  Arun Kumar
    Address :  4-12/7 Lake View Manzil Address : 4-12/7 Lake View Manzil 2nd
               2nd Cross Near Old                Cross Near Old ChurchGandhi...
               Church,Gandhi Bazaar ...
               Mysuru-570001-Karnataka           Mysuru-570001-Karnataka
               9000000002                        9000000002
    GSTIN/PAN :                       GSTIN/PAN :

Three things about the real invoices decide how this works:

* **The Ship To copy loses the breaks the address was typed with.** Where the
  Bill To prints "Old Church,Gandhi Bazaar" the Ship To prints
  "Old ChurchGandhi Bazaar" — the line break the customer's address was typed
  with is dropped outright, gluing two words together. So when the two
  addresses are the same once punctuation is ignored, the Bill To's wording is
  used. When they really differ, glued words are split again where the join is
  visible (a lower-case letter running into a capital) or where one half is a
  word the Bill To address uses.
* **The PDF's own line breaks mean nothing.** They are where the column ran out
  of width. The address is read as one run of text and broken again for the
  label — at commas where possible, into lines of even length — which is what
  someone typing the sheet by hand does.
* **Squeezed lines overlap.** A long address is printed in a smaller size to
  fit, and its last line can sit 3pt under the city line. Words are read in
  the PDF's own text order (`use_text_flow`) and lines are grouped tightly, or
  "Colony, Worli" and "Mumbai-400018" come out as one line of single letters.

Both invoice designs are read: the billing software's ("Bill To :", "Name :",
"Address :" labels down the left) and the redesigned one ("BILL TO" over the
name, "Ph:" before the number, "BANGALORE – 560029, Karnataka").
"""

import io
import re
import zipfile
from datetime import datetime
from xml.sax.saxutils import escape

import pdfplumber
from pdfminer.fontmetrics import FONT_METRICS

SCAN_NOTE = ("this PDF has no text in it — it is a scan or photo, so the address "
             "cannot be read. Type it in below.")
NO_PARTIES_NOTE = "no Bill To / Ship To block was found on the first page — type the address in below."

# Words whose tops are within this distance are one line. Tighter than the gate
# pass parser's 3pt on purpose: a squeezed last line can sit 3.1pt under the
# line above it and must not be merged into it.
LINE_TOLERANCE = 2.0
# Bill To and Ship To are about 300pt apart. Anything much closer is not the
# two-column party block — "Bill To / Ship To" written as a phrase in a design
# note, say.
MIN_COLUMN_GAP = 150.0

PIN_RE = re.compile(r"(?<!\d)\d{3}\s?\d{3}(?!\d)")
# "Mangalore-575017-Karnataka", "BANGALORE – 560029, Karnataka".
CITY_LINE_RE = re.compile(r"^(.*?)\s*[-–—]\s*(\d{3}\s?\d{3})\s*(?:[-–—,]\s*(.*?))?\s*$")
PHONE_RE = re.compile(r"\+?\d[\d -]{4,}\d")
PHONE_ROW_RE = re.compile(r"(?:ph(?:one)?\.?\s*:?\s*)?[\d\s/+,.–—-]*", re.IGNORECASE)
INVOICE_NO_RE = re.compile(r"Invoice\s*No\.?\s*[:：]?\s*([A-Z]{1,4}\s?\d{5,})", re.IGNORECASE)

# Words that stand on their own in an Indian address. Used only to split a
# word the Ship To glued together ("TOWERMAIN"), and only when BOTH halves are
# known words or one half is a word the same invoice's Bill To uses. Suffixes
# that form place names — NAGAR, HALLI, PURAM, PET — are deliberately absent:
# "KRISHNANAGAR" is one word, not two.
ADDRESS_WORDS = frozenset("""
    ROAD MAIN CROSS LAYOUT STREET FLOOR NEAR OPP OPPOSITE BLOCK SECTOR COLONY
    TOWER BUILDING HOUSE POST VILLAGE TALUK DISTRICT PHASE STAGE LANE MARKET
    COMPLEX PLAZA MALL APARTMENT APARTMENTS RESIDENCY ENCLAVE GARDEN GARDENS
    PARK BEHIND BESIDE SHOP UNIT PLOT DOOR GROUND FIRST SECOND THIRD CIRCLE BUS
    STOP STATION TEMPLE CHURCH MOSQUE SCHOOL COLLEGE HOSPITAL INDUSTRIAL AREA
    ESTATE OFFICE WING
""".split())

# ---------------------------------------------------------------------------
# The sheet. A4, as the office's own label document is; two labels across and
# six down, as it is. The margins are half an inch rather than its inch so a
# long address has room — the count per sheet is the same.
# ---------------------------------------------------------------------------

TWIPS_PER_PT = 20
PAGE_W, PAGE_H = 11906, 16838          # A4, twips — the template's own w:pgSz
MARGIN = 720                           # 0.5 inch
COLUMNS, ROWS = 2, 6
LABELS_PER_SHEET = COLUMNS * ROWS
COL_W = (PAGE_W - 2 * MARGIN) // COLUMNS
CELL_PAD = 144                         # 0.1 inch between the cut line and the text
CELL_PAD_V = 40                        # 2pt above and below, inside the box
# Six rows must fit the page with room left for the paragraph Word insists
# follows every table. A row exactly a sixth of the page pushes that paragraph
# onto a blank second sheet.
ROW_H = (PAGE_H - 2 * MARGIN - 80) // ROWS
TEXT_WIDTH_PT = (COL_W - 2 * CELL_PAD) / TWIPS_PER_PT
ROW_HEIGHT_PT = ROW_H / TWIPS_PER_PT
# The box round each label: a half-point light grey line to cut along. One
# line between neighbours, so one cut separates two labels, and light enough
# not to read as a printed frame once the label is on the box.
BORDER_COLOUR = "A6A6A6"

# Acme Exports's own address, as the office's "From" sheet prints it: bold
# 12pt under "From". It fills whatever spaces the customer labels leave on the
# last sheet, so a short run still prints a whole sheet with nothing wasted.
SENDER_LINES = (
    "M/S Acme Exports",
    "Theme House",
    "15 Krishna Nagar",
    "Industrial Area",
    "Off Hosur Main Road",
    "Bangalore – 560029",
)
SENDER_SIZES = (12, 11, 10, 9)

FONT = "Aptos"                         # the template's theme font
FONT_SIZES = (13, 12, 11, 10, 9)       # 13pt bold is the template; smaller only to fit
# Aptos has no metrics here. Helvetica Bold's, scaled up a little, never
# under-estimate it — a line judged to fit that does not would wrap in Word
# and push the row taller, so the estimate errs wide.
_WIDTHS = FONT_METRICS["Helvetica-Bold"][1]
WIDTH_FACTOR = 1.05
LINE_FACTOR = 1.25                     # single line spacing, as a multiple of the size

MAX_COPIES = 120                       # ten sheets of one address
MAX_LABELS = 600                       # fifty sheets in one file


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def read_address(source):
    """The label for one invoice PDF (a path or a binary file object).

    Returns {"invoice_no", "source", "lines", "alternative", "notes"}:
    `lines` is the label without its "To" heading; `alternative` is the other
    party's label ({"source", "lines"}) when Bill To and Ship To are genuinely
    different addresses, else None. Never raises for a bad PDF — the notes say
    what went wrong and the lines are left empty for typing in.
    """
    result = {"invoice_no": "", "source": "", "lines": [], "alternative": None, "notes": []}
    try:
        with pdfplumber.open(source) as pdf:
            if not pdf.pages:
                result["notes"].append("the PDF has no pages")
                return result
            page = pdf.pages[0]
            text = page.extract_text() or ""
            words = page.extract_words(use_text_flow=True) if text.strip() else []
    except Exception as exc:  # noqa: BLE001 — any unreadable file is one note, not a 500
        result["notes"].append(f"could not read PDF: {exc}")
        return result

    if not words:
        result["notes"].append(SCAN_NOTE)
        return result

    match = INVOICE_NO_RE.search(text)
    if match:
        result["invoice_no"] = re.sub(r"\s+", " ", match.group(1)).upper()

    parties = read_parties(words)
    if parties is None:
        result["notes"].append(NO_PARTIES_NOTE)
        return result

    bill, ship = parties
    chosen, other = _choose(bill, ship)
    if chosen is None:
        result["notes"].append("the Bill To / Ship To block is empty — type the address in below.")
        return result
    result["source"] = chosen["source"]
    result["lines"] = label_lines(chosen["name"], chosen["address"], chosen["city"], chosen["phone"])
    if other is not None:
        result["alternative"] = {
            "source": other["source"],
            "lines": label_lines(other["name"], other["address"], other["city"], other["phone"]),
        }
    if not chosen["city"]:
        result["notes"].append("no city and PIN code line was found — check the address.")
    return result


def read_parties(words):
    """(bill, ship) party dicts read off one page's words, or None if the page
    has no two-column Bill To / Ship To block."""
    lines = _group_lines(words)
    heading = _find_heading(lines)
    if heading is None:
        return None
    index, bill_word, ship_word = heading
    split_x = ship_word["x0"] - 4

    below = lines[index + 1:]
    end = len(below)
    for i, line in enumerate(below):
        if any(_is_end_word(w) for w in line):
            end = i
            break

    columns = []
    for left, right in ((bill_word["x0"] - 6, split_x), (split_x, float("inf"))):
        rows = [[w for w in line if left <= w["x0"] < right] for line in below[:end]]
        rows = [row for row in rows if row]
        # The redesigned invoice prints "Ph: 9000000003  GSTIN/PAN: —" on one
        # line. The number is the phone; the rest of that line is not ours.
        if end < len(below):
            tail = [w for w in below[end] if left <= w["x0"] < right]
            cut = next((i for i, w in enumerate(tail) if _is_end_word(w)), len(tail))
            if tail[:cut] and re.match(r"ph", tail[0]["text"], re.IGNORECASE):
                rows.append(tail[:cut])
        columns.append(rows)

    bill = _party(columns[0], "Bill To")
    ship = _party(columns[1], "Ship To")
    return bill, ship


def _group_lines(words):
    lines = []
    for word in sorted(words, key=lambda w: (w["top"], w["x0"])):
        if lines and abs(word["top"] - lines[-1][0]["top"]) <= LINE_TOLERANCE:
            lines[-1].append(word)
        else:
            lines.append([word])
    return [sorted(line, key=lambda w: w["x0"]) for line in lines]


def _find_heading(lines):
    for index, line in enumerate(lines):
        texts = [w["text"].lower().rstrip(":,") for w in line]
        bill = ship = None
        for i in range(len(line) - 1):
            if texts[i + 1] != "to":
                continue
            if texts[i] == "bill" and bill is None:
                bill = line[i]
            elif texts[i] == "ship" and ship is None:
                ship = line[i]
        if bill and ship and ship["x0"] - bill["x0"] >= MIN_COLUMN_GAP:
            return index, bill, ship
    return None


def _is_end_word(word):
    """Where the party block stops: the GSTIN/PAN line, or the item table's
    heading on an invoice that prints no GSTIN line at all."""
    text = word["text"].lower()
    return text.startswith("gstin") or text in ("s.no", "s.no.", "sl.no", "sl.no.")


def _party(rows, source):
    """One column's rows of words, as {"source", "name", "address", "city", "phone"}."""
    if not rows:
        return None
    rows = _drop_labels(rows)
    texts = [" ".join(w["text"] for w in row).strip() for row in rows]
    texts = [t for t in texts if t]
    if not texts:
        return None

    name = _clean_name(texts[0])
    rest = texts[1:]
    phones, body = [], []
    for text in rest:
        (phones if _is_phone_row(text) else body).append(text)

    city, address_parts = "", list(body)
    pin_rows = [i for i, text in enumerate(body) if PIN_RE.search(text)]
    if pin_rows:
        i = pin_rows[-1]
        before, city = _split_city(body[i])
        address_parts = body[:i] + ([before] if before else [])
        # Anything after the city that is not a phone number is not part of
        # the address on either design — a stray mark, a second GSTIN line.
    address = normalise_address(" ".join(address_parts))

    return {"source": source, "name": name, "address": address, "city": city,
            "phone": " / ".join(dict.fromkeys(_phone_numbers(" ".join(phones))))}


def _phone_numbers(text):
    """Every phone number in the text after the city: "9000000004 9000000005",
    "9000000006 /24457044", "98450 08333". A run of digits with single spaces
    in it is one number written in groups — unless it is too long to be one,
    in which case it is two numbers side by side."""
    numbers = []
    for found in PHONE_RE.findall(text):
        digits = re.sub(r"[ -]", "", found)
        parts = [digits] if len(digits.lstrip("+")) <= 13 else re.findall(r"\+?\d+", found)
        numbers.extend(p for p in parts if len(p.lstrip("+")) >= 6 and p.strip("0+"))
    return numbers


def _drop_labels(rows):
    """Take off the "Name :" and "Address :" captions down the left edge.

    The value starts at the first word after the colon that follows "Name";
    anything that ends left of that is a caption. The redesigned invoice has
    no captions, and nothing is dropped from it.
    """
    first = rows[0]
    if not first or first[0]["text"].lower().rstrip(":") != "name":
        return rows
    value_x = None
    for i, word in enumerate(first):
        if word["text"].endswith(":") or word["text"] == "：":
            if i + 1 < len(first):
                value_x = first[i + 1]["x0"]
            break
    if value_x is None:
        value_x = first[1]["x0"] if len(first) > 1 else first[0]["x1"] + 1
    return [[w for w in row if w["x1"] > value_x - 0.5] for row in rows]


def _clean_name(text):
    text = re.sub(r"\s+", " ", text).strip(" ,.;:")
    # "M/S" is how the office writes it on the sheet; scans and older invoices
    # spell it "M/s" or "M/S." — one spelling on the label.
    return re.sub(r"^M\s*/\s*S\.?(?=\s)", "M/S", text, flags=re.IGNORECASE)


def _is_phone_row(text):
    """A row of nothing but a phone number, or of the marks an invoice prints
    where it has none ("0 /", "Ph: —"). "3577,3578," is digits too, but an
    address: a phone row has a run of six or more, or no real digit at all."""
    if not PHONE_ROW_RE.fullmatch(text) or PIN_RE.fullmatch(text.strip()):
        return False
    return bool(re.search(r"\d{6,}", re.sub(r"[ -]", "", text))) or not re.search(r"[1-9]", text)


def _split_city(text):
    """("rest of the address", "City-PIN-State") out of the line carrying the PIN.

    On the billing software's invoice the line is the city and nothing else.
    On the redesigned one it is wherever the address wrapped: "POST, BANGALORE
    – 560029, Karnataka" — the piece holding the PIN, and what follows it, is
    the city line; what comes before still belongs to the address.
    """
    pieces = [p.strip() for p in text.split(",")]
    at = next(i for i, p in enumerate(pieces) if PIN_RE.search(p))
    before = ", ".join(p for p in pieces[:at] if p)
    city_text = ", ".join(p for p in pieces[at:] if p)
    match = CITY_LINE_RE.match(city_text)
    if match and match.group(1):
        city, pin, state = match.group(1).strip(), match.group(2).replace(" ", ""), (match.group(3) or "").strip()
        city_text = f"{city}-{pin}-{state}" if state else f"{city}-{pin}"
    return before, re.sub(r"\s+", " ", city_text)


def normalise_address(text):
    """One run of address text, tidied: stray marks gone, one comma and one
    space between parts, no comma at either end."""
    text = text.replace("`", " ").replace(" ", " ")
    text = re.sub(r"\s*,[\s,]*", ", ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip(" ,")


def _alnum(text):
    return re.sub(r"[^0-9a-z]", "", (text or "").lower())


def _choose(bill, ship):
    """(the party the label is for, the other one if it is a different address).

    Ship To is where the goods go, so it is the label. When it is the same
    address as the Bill To once punctuation is ignored, the Bill To's wording
    is taken — it kept the breaks the Ship To lost.
    """
    if ship is None or not (ship["address"] or ship["city"]):
        return bill, None
    if bill is None:
        return ship, None
    if _alnum(ship["address"]) == _alnum(bill["address"]):
        same = dict(ship, address=bill["address"])
        return same, None
    vocabulary = {w for w in re.split(r"[^0-9A-Z]+", bill["address"].upper()) if len(w) >= 3}
    ship = dict(ship, address=unglue(ship["address"], vocabulary))
    return ship, bill


def unglue(address, vocabulary=frozenset()):
    """Split words the Ship To joined where a line break was typed.

    "ChurchGandhi" -> "Church, Gandhi": a lower-case letter running
    straight into a capital, three letters either side. In capitals there is
    no such seam, so "HOUSEINDIRANAGAR" is split only because INDIRANAGAR is a
    word this customer's Bill To uses, and "TOWERMAIN" only because both
    halves are words an address uses on their own.
    """
    known = ADDRESS_WORDS | set(vocabulary)

    def split_word(word):
        bare = word.rstrip(",.")
        tail = word[len(bare):]
        if len(bare) < 7 or bare.upper() in known:
            return word
        seam = re.sub(r"(?<=[a-z]{3})(?=[A-Z][a-z]{2})", ", ", bare)
        if seam != bare:
            return seam + tail
        if not bare.isupper() or not bare.isalpha():
            return word
        best = None
        for i in range(3, len(bare) - 2):
            head, rest = bare[:i], bare[i:]
            if (head in known and rest in known) or rest in vocabulary or head in vocabulary:
                if best is None or max(len(head), len(rest)) > max(len(best[0]), len(best[1])):
                    best = (head, rest)
        return f"{best[0]}, {best[1]}{tail}" if best else word

    return normalise_address(" ".join(split_word(w) for w in address.split(" ")))


# ---------------------------------------------------------------------------
# Laying out one label
# ---------------------------------------------------------------------------

def text_width_pt(text, size):
    """Estimated printed width of bold text at `size` points."""
    units = sum(_WIDTHS.get(ch, 600) for ch in text)
    return units / 1000 * size * WIDTH_FACTOR


def line_capacity(size):
    """How many lines of this size fit inside one label's box."""
    return int((ROW_HEIGHT_PT - 2 * CELL_PAD_V / TWIPS_PER_PT) // (size * LINE_FACTOR))


def wrapped_line_count(lines, size):
    """How many lines `lines` take in the label's width — a line too long for
    it is wrapped by Word and counts as two or more."""
    total = 0
    for line in lines:
        total += len(_break_words(line.split(" "), size, prefer_commas=False)) if line else 1
    return total


def fit_size(lines, sizes=FONT_SIZES):
    """The largest type size at which a heading plus these lines fits one label."""
    for size in sizes:
        if 1 + wrapped_line_count(lines, size) <= line_capacity(size):
            return size
    return sizes[-1]


def label_lines(name, address, city, phone):
    """The lines of one label, the address broken where a person would.

    Tried at 13pt first, as the template is; a smaller size only when the
    address will not fit a label at 13pt — and broken again for that size's
    wider line, rather than squeezing 13pt lines.
    """
    lines = []
    for size in FONT_SIZES:
        broken = _break_words(address.split(" "), size) if address else []
        lines = [line for line in [name] + broken + [city] + ([f"Ph: {phone}"] if phone else []) if line]
        if 1 + wrapped_line_count(lines, size) <= line_capacity(size):
            break
    return lines


def _break_words(words, size, prefer_commas=True):
    """Break words into the fewest lines that fit, as even in length as they
    can be, ending lines after a comma where that costs no extra line.

    A small Knuth-Plass: every possible break is costed and the cheapest set
    kept. An address is a few dozen words, so trying them all is instant.
    """
    words = [w for w in words if w]
    if not words:
        return []
    limit = TEXT_WIDTH_PT
    space = text_width_pt(" ", size)
    widths = [text_width_pt(w, size) for w in words]
    n = len(words)
    best = [0.0] + [float("inf")] * n
    back = [0] * (n + 1)
    for end in range(1, n + 1):
        width = -space
        for start in range(end - 1, -1, -1):
            width += widths[start] + space
            if width > limit and end - start > 1:
                break
            slack = max(limit - width, 0) / size
            # The last line may be short, but not a lone "Road" under a full
            # line when the comma before it was a better place to break.
            cost = 1000 + (slack ** 2 if end < n else (slack ** 2) * 0.5)
            if prefer_commas and end < n and not words[end - 1].endswith(","):
                cost += 60
            if best[start] + cost < best[end]:
                best[end] = best[start] + cost
                back[end] = start
    lines, end = [], n
    while end > 0:
        start = back[end]
        lines.append(" ".join(words[start:end]))
        end = start
    lines.reverse()
    # A comma at the end of a line is what the break already says.
    return [line.rstrip(",") for line in lines]


# ---------------------------------------------------------------------------
# The Word file
# ---------------------------------------------------------------------------

def expand(labels, sender=None):
    """[{"lines": [...], "copies": n}, ...] -> one {"heading", "lines"} per
    printed label, in order: three copies of the first address, then two of
    the second...

    With `sender` lines, the spaces the customer labels leave on the last
    sheet are filled with the sender's "From" label. A full last sheet gets
    none, and nor does a sheet with no customer label on it at all.
    """
    out = []
    for label in labels:
        lines = _trimmed(label.get("lines", []))
        if lines:
            out.extend([{"heading": "To", "lines": lines}] * int(label.get("copies", 1)))
    sender = _trimmed(sender or [])
    if out and sender:
        out.extend([{"heading": "From", "lines": sender}] * (-len(out) % LABELS_PER_SHEET))
    return out


def _trimmed(lines):
    lines = [str(line) for line in lines]
    while lines and not lines[-1].strip():
        lines.pop()
    return lines if any(line.strip() for line in lines) else []


def build_docx(labels, title="Address labels", sender=None):
    """An editable .docx of the labels, as bytes. Arguments as for expand()."""
    sheet = expand(labels, sender)
    rows = [sheet[i:i + COLUMNS] for i in range(0, len(sheet), COLUMNS)]
    body = []
    if rows:
        body.append(_table(rows))
    # Word requires a paragraph after a table, and it must not be tall enough
    # to start a page of its own under a full sheet.
    body.append('<w:p><w:pPr><w:spacing w:before="0" w:after="0" w:line="20" w:lineRule="exact"/>'
                '<w:rPr><w:sz w:val="2"/><w:szCs w:val="2"/></w:rPr></w:pPr></w:p>')
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{_W}" xmlns:r="{_R}"><w:body>'
        + "".join(body) +
        f'<w:sectPr><w:pgSz w:w="{PAGE_W}" w:h="{PAGE_H}"/>'
        f'<w:pgMar w:top="{MARGIN}" w:right="{MARGIN}" w:bottom="{MARGIN}" w:left="{MARGIN}" '
        'w:header="360" w:footer="360" w:gutter="0"/><w:cols w:space="720"/>'
        '<w:docGrid w:linePitch="360"/></w:sectPr></w:body></w:document>'
    )
    now = datetime.now().strftime("%Y-%m-%dT%H:%M:%SZ")
    core = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f'<dc:title>{_xml(title)}</dc:title><dc:creator>Acme Gate Pass</dc:creator>'
        f'<dcterms:created xsi:type="dcterms:W3CDTF">{now}</dcterms:created>'
        f'<dcterms:modified xsi:type="dcterms:W3CDTF">{now}</dcterms:modified>'
        '</cp:coreProperties>'
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as package:
        package.writestr("[Content_Types].xml", _CONTENT_TYPES)
        package.writestr("_rels/.rels", _PACKAGE_RELS)
        package.writestr("word/_rels/document.xml.rels", _DOCUMENT_RELS)
        package.writestr("word/document.xml", document)
        package.writestr("word/styles.xml", _STYLES)
        package.writestr("word/settings.xml", _SETTINGS)
        package.writestr("docProps/core.xml", core)
        package.writestr("docProps/app.xml", _APP)
    return buffer.getvalue()


def _table(rows):
    cell_w = f'<w:tcW w:w="{COL_W}" w:type="dxa"/>'
    out = [
        '<w:tbl><w:tblPr>'
        f'<w:tblW w:w="{COL_W * COLUMNS}" w:type="dxa"/><w:tblLayout w:type="fixed"/>'
        '<w:tblBorders>'
        + "".join(f'<w:{side} w:val="single" w:sz="4" w:space="0" w:color="{BORDER_COLOUR}"/>'
                  for side in ("top", "left", "bottom", "right", "insideH", "insideV"))
        + '</w:tblBorders>'
        f'<w:tblCellMar><w:top w:w="{CELL_PAD_V}" w:type="dxa"/><w:left w:w="{CELL_PAD}" w:type="dxa"/>'
        f'<w:bottom w:w="{CELL_PAD_V}" w:type="dxa"/><w:right w:w="{CELL_PAD}" w:type="dxa"/></w:tblCellMar>'
        '<w:tblLook w:val="0000"/></w:tblPr><w:tblGrid>'
        + f'<w:gridCol w:w="{COL_W}"/>' * COLUMNS + '</w:tblGrid>'
    ]
    for row in rows:
        # cantSplit: a label is never torn across two sheets. atLeast, not
        # exact: an address made longer in Word grows its row instead of
        # being cut off at the bottom.
        out.append(f'<w:tr><w:trPr><w:cantSplit/><w:trHeight w:val="{ROW_H}" w:hRule="atLeast"/></w:trPr>')
        for label in row + [None] * (COLUMNS - len(row)):
            # Centred in its box, so the margin to the cut line is even above
            # and below whatever the address's length.
            out.append(f'<w:tc><w:tcPr>{cell_w}<w:vAlign w:val="center"/></w:tcPr>')
            if label is None:
                out.append("<w:p/>")
            else:
                sizes = SENDER_SIZES if label["heading"] == "From" else FONT_SIZES
                size = fit_size(label["lines"], sizes)
                out.extend(_paragraph(text, size) for text in [label["heading"]] + label["lines"])
            out.append("</w:tc>")
        out.append("</w:tr>")
    out.append("</w:tbl>")
    return "".join(out)


def _paragraph(text, size):
    half_points = size * 2
    rpr = f'<w:rPr><w:b/><w:bCs/><w:sz w:val="{half_points}"/><w:szCs w:val="{half_points}"/></w:rPr>'
    run = f'<w:r>{rpr}<w:t xml:space="preserve">{_xml(text)}</w:t></w:r>' if text else ""
    return f'<w:p><w:pPr><w:pStyle w:val="Label"/>{rpr}</w:pPr>{run}</w:p>'


_XML_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def _xml(text):
    return escape(_XML_INVALID.sub("", str(text)))


_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '<Override PartName="/word/styles.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
    '<Override PartName="/word/settings.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml"/>'
    '<Override PartName="/docProps/core.xml" '
    'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
    '<Override PartName="/docProps/app.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
    '</Types>'
)

_PACKAGE_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
    'officeDocument" Target="word/document.xml"/>'
    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/'
    'metadata/core-properties" Target="docProps/core.xml"/>'
    '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
    'extended-properties" Target="docProps/app.xml"/>'
    '</Relationships>'
)

_DOCUMENT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
    'styles" Target="styles.xml"/>'
    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
    'settings" Target="settings.xml"/>'
    '</Relationships>'
)

# "Label" is the template's "No Spacing" with its bold: a line typed into a
# label in Word comes out looking like the lines around it.
_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    f'<w:styles xmlns:w="{_W}">'
    '<w:docDefaults><w:rPrDefault><w:rPr>'
    f'<w:rFonts w:ascii="{FONT}" w:hAnsi="{FONT}" w:eastAsia="{FONT}" w:cs="{FONT}"/>'
    '<w:sz w:val="24"/><w:szCs w:val="24"/><w:lang w:val="en-IN" w:eastAsia="en-US" w:bidi="ar-SA"/>'
    '</w:rPr></w:rPrDefault><w:pPrDefault><w:pPr>'
    '<w:spacing w:after="0" w:line="240" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>'
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>'
    '<w:style w:type="paragraph" w:customStyle="1" w:styleId="Label"><w:name w:val="Label"/>'
    '<w:basedOn w:val="Normal"/><w:qFormat/><w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/>'
    '</w:pPr><w:rPr><w:b/><w:bCs/><w:sz w:val="26"/><w:szCs w:val="26"/></w:rPr></w:style>'
    '<w:style w:type="table" w:default="1" w:styleId="TableNormal"><w:name w:val="Normal Table"/>'
    '<w:uiPriority w:val="99"/><w:semiHidden/><w:unhideWhenUsed/><w:tblPr><w:tblInd w:w="0" w:type="dxa"/>'
    '<w:tblCellMar><w:top w:w="0" w:type="dxa"/><w:left w:w="108" w:type="dxa"/>'
    '<w:bottom w:w="0" w:type="dxa"/><w:right w:w="108" w:type="dxa"/></w:tblCellMar></w:tblPr></w:style>'
    '</w:styles>'
)

# compatibilityMode 15: opened as a current document, not in the
# "Compatibility Mode" Word shows for files it thinks are from Word 2007.
_SETTINGS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    f'<w:settings xmlns:w="{_W}"><w:zoom w:percent="100"/><w:defaultTabStop w:val="720"/>'
    '<w:characterSpacingControl w:val="doNotCompress"/><w:compat>'
    '<w:compatSetting w:name="compatibilityMode" w:uri="http://schemas.microsoft.com/office/word" w:val="15"/>'
    '</w:compat></w:settings>'
)

_APP = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
    '<Application>Acme Gate Pass</Application></Properties>'
)
