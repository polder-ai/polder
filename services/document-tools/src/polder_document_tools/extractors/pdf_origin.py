"""PDF origin and dispatch country extractor.

Deterministic and offline: it reads the text of a PDF (optionally OCR for scans) and finds the
countries of origin and the country of dispatch with label patterns, a country lexicon, and
postal-code heuristics. The label vocabulary is deliberately multilingual (English, Dutch,
German, French, Spanish), because the documents it reads are.

* :data:`EXTRACTION_VERSION` is an audit-trail value that travels with every result. Bump it
  whenever the heuristics below materially change what the extractor returns for the same PDF.
* :func:`run_pdf_origin` returns a structured result: the two country lists, per-page evidence
  rows, and the best confidence, so a UI can render a collapsible evidence panel.
* Limits come from :class:`~polder_document_tools.config.DocumentToolsSettings`: only the first
  ``max_pages`` pages are read, and OCR skips a page whose render would exceed
  ``max_render_pixels`` (the decode ceiling of :mod:`polder_sdk.imageguard`).
"""

from __future__ import annotations

import contextlib
import logging
import re
import subprocess
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import pdfplumber
import pycountry
from rapidfuzz import fuzz, process

from polder_document_tools.config import get_settings
from polder_document_tools.extractors.pdf_pages import first_pages
from polder_sdk.imageguard import MAX_PIXELS_DEFAULT
from polder_sdk.tesseract import Tesseract, find_tesseract

logger = logging.getLogger(__name__)

EXTRACTION_VERSION = 1

# Render resolution of a page for OCR, in dots per inch. PDF page sizes are in points (1/72 in).
OCR_DPI = 220
# The languages of the documents this extractor knows the phrases of, as Tesseract names them.
OCR_LANGUAGES = ("eng", "nld")
# Tesseract lists its languages at once; one that does not answer must not hold the job.
TESSERACT_ANSWER_TIMEOUT_S = 30
# What OCR may take for a caller without settings: the default of ``job_timeout_seconds``.
JOB_TIMEOUT_S = 300


# ---------------------------
# Normalization
# ---------------------------


def normalize_text(s: str) -> str:
    s = s.replace("\u00ad", "")  # soft hyphen
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower()
    s = re.sub(r"\s+", " ", s).strip()
    return s


def normalize_for_lookup(s: str) -> str:
    s = normalize_text(s)
    s = re.sub(r"[^\w\s\-/]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


# ---------------------------
# Country lexicon (offline)
# ---------------------------


def build_country_lexicon() -> dict[str, str]:
    lex: dict[str, str] = {}

    def add(name: str, code: str):
        key = normalize_for_lookup(name)
        if key and key not in lex:
            lex[key] = code

    for c in pycountry.countries:
        add(c.name, c.alpha_2)
        if hasattr(c, "official_name"):
            add(c.official_name, c.alpha_2)
        if hasattr(c, "common_name"):
            add(c.common_name, c.alpha_2)

    # IMPORTANT: DO NOT add short ISO2 tokens like "be", "de", "us" etc.
    # They cause false positives (e.g., English word "be").
    manual_aliases = {
        "nederland": "NL",
        "netherlands": "NL",
        "the netherlands": "NL",
        "niederlande": "NL",
        "pays-bas": "NL",
        "duitsland": "DE",
        "germany": "DE",
        "deutschland": "DE",
        "allemagne": "DE",
        "alemania": "DE",
        "belgie": "BE",
        "belgië": "BE",
        "belgium": "BE",
        "belgique": "BE",
        "frankrijk": "FR",
        "france": "FR",
        "francia": "FR",
        "spanje": "ES",
        "spain": "ES",
        "espana": "ES",
        "españa": "ES",
        "verenigd koninkrijk": "GB",
        "united kingdom": "GB",
        "great britain": "GB",
        "royaume-uni": "GB",
        "reino unido": "GB",
        "verenigde staten": "US",
        "united states": "US",
        "usa": "US",
        "estados unidos": "US",
        "états-unis": "US",
        "etats-unis": "US",
        "ireland": "IE",
        "ierland": "IE",
        "irlande": "IE",
    }
    for k, v in manual_aliases.items():
        add(k, v)

    return lex


COUNTRY_LEXICON = build_country_lexicon()


def build_fuzzy_buckets(lexicon: dict[str, str]) -> dict[str, tuple[list[str], list[str]]]:
    """Group lexicon keys by first character, in lexicon order, as (keys, iso2 codes)."""
    buckets: dict[str, tuple[list[str], list[str]]] = {}
    for key, code in lexicon.items():
        if key:
            keys, codes = buckets.setdefault(key[0], ([], []))
            keys.append(key)
            codes.append(code)
    return buckets


_FUZZY_BUCKETS = build_fuzzy_buckets(COUNTRY_LEXICON)

# Minimum fuzz.ratio score (0-100) for a fuzzy country match.
FUZZY_MIN_SCORE = 90

NON_COUNTRIES = {
    normalize_for_lookup(x) for x in ["eu", "european union", "emea", "apac", "worldwide", "global"]
}


ISO2_RE = re.compile(r"\b[A-Z]{2}\b")


def find_iso2_codes_raw(text: str) -> list[str]:
    out: list[str] = []
    seen = set()
    for m in ISO2_RE.finditer(text):
        code = m.group(0)
        with contextlib.suppress(LookupError):
            if pycountry.countries.get(alpha_2=code) and code not in seen:
                out.append(code)
                seen.add(code)
    return out


def find_countries_in_text(text: str) -> list[tuple[str, str, int]]:
    """Returns list of (matched_phrase, iso2, approx_pos)."""
    norm = normalize_for_lookup(text)
    tokens = norm.split()
    results: list[tuple[str, str, int]] = []

    char_positions = []
    idx = 0
    for t in tokens:
        pos = norm.find(t, idx)
        char_positions.append(pos if pos >= 0 else idx)
        idx = (pos + len(t)) if pos >= 0 else (idx + len(t) + 1)

    max_n = 4
    for i in range(len(tokens)):
        for n in range(1, max_n + 1):
            if i + n > len(tokens):
                break
            phrase = " ".join(tokens[i : i + n])
            if phrase in NON_COUNTRIES:
                continue
            if phrase in COUNTRY_LEXICON:
                iso2 = COUNTRY_LEXICON[phrase]
                results.append((phrase, iso2, char_positions[i]))

    dedup = {}
    for phrase, iso2, pos in results:
        key = (iso2, pos)
        if key not in dedup:
            dedup[key] = (phrase, iso2, pos)
    results = list(dedup.values())

    if not results:
        for i in range(len(tokens)):
            cand = tokens[i]
            if len(cand) < 4:
                continue
            if cand in NON_COUNTRIES:
                continue
            bucket = _FUZZY_BUCKETS.get(cand[0])
            if bucket is None:
                continue
            keys, codes = bucket
            # extractOne keeps the first of equal scores, like the lexicon-order scan it replaces.
            best = process.extractOne(cand, keys, scorer=fuzz.ratio, score_cutoff=FUZZY_MIN_SCORE)
            if best is not None:
                results.append((cand, codes[best[2]], char_positions[i]))

    for code in find_iso2_codes_raw(text):
        results.append((code, code, 0))

    return results


def join_continuation_lines(lines: list[str]) -> list[str]:
    out = []
    i = 0
    while i < len(lines):
        cur = lines[i].strip()
        if (cur.endswith(";") or cur.endswith(",")) and i + 1 < len(lines):
            nxt = lines[i + 1].strip()
            out.append(cur + " " + nxt)
            i += 2
        else:
            out.append(cur)
            i += 1
    return out


def find_countries_in_list_line(line: str) -> list[str]:
    parts = re.split(r"[;,]\s*", line)
    out: list[str] = []
    seen = set()

    for part in parts:
        part = part.strip()
        if not part:
            continue

        norm = normalize_for_lookup(part)
        tokens = norm.split()
        if not tokens:
            continue

        iso2 = None

        for n in (4, 3, 2, 1):
            if len(tokens) >= n:
                cand = " ".join(tokens[-n:])
                if cand in NON_COUNTRIES:
                    continue
                if cand in COUNTRY_LEXICON:
                    iso2 = COUNTRY_LEXICON[cand]
                    break

        if iso2 is None and norm in COUNTRY_LEXICON:
            iso2 = COUNTRY_LEXICON[norm]

        if iso2 and iso2 not in seen:
            out.append(iso2)
            seen.add(iso2)

    return out


def extract_multi_country_lines(page: int, text: str) -> list[tuple[str, float, str]]:
    out: list[tuple[str, float, str]] = []
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    lines = join_continuation_lines(lines)

    for ln in lines:
        if (";" not in ln) and ("," not in ln):
            continue

        iso2s = find_countries_in_list_line(ln)
        if len(iso2s) >= 2:
            for iso2 in iso2s:
                out.append((iso2, 0.67, ln[:350]))

    return out


# ---------------------------
# Word-based page reconstruction
# ---------------------------


def page_text_from_words(page: pdfplumber.page.Page) -> str:
    words = page.extract_words(use_text_flow=True, keep_blank_chars=False) or []
    if not words:
        return page.extract_text() or ""

    words = sorted(words, key=lambda w: (round(w.get("top", 0.0), 1), w.get("x0", 0.0)))

    lines: list[list[str]] = []
    current_line: list[str] = []
    current_y: float | None = None
    y_thresh = 3.0

    for w in words:
        y = float(w.get("top", 0.0))
        txt = (w.get("text") or "").strip()
        if not txt:
            continue

        if current_y is None or abs(y - current_y) <= y_thresh:
            current_line.append(txt)
            current_y = y if current_y is None else current_y
        else:
            lines.append(current_line)
            current_line = [txt]
            current_y = y

    if current_line:
        lines.append(current_line)

    return "\n".join(" ".join(line) for line in lines)


def iter_pdf_pages_text(pdf_path: Path, max_pages: int) -> Iterable[tuple[int, str]]:
    """Text of the first ``max_pages`` pages; later pages are never parsed."""
    with first_pages(pdf_path, max_pages) as pages:
        for page in pages:
            yield page.page_number, page_text_from_words(page)


def render_pixels(page: pdfplumber.page.Page, dpi: int = OCR_DPI) -> int:
    """Pixel count of ``page`` rendered at ``dpi``, from its size alone (nothing is rendered)."""
    scale = dpi / 72
    return int(float(page.width) * scale) * int(float(page.height) * scale)


def _ocr_language(tesseract: Tesseract) -> str | None:
    """The installed ones of :data:`OCR_LANGUAGES`, as Tesseract takes them (``eng+nld``).

    Asking for one that is not installed would make every page fail. None, Tesseract's own
    default, when none is installed or the program does not say.
    """
    try:
        installed = tesseract.languages(TESSERACT_ANSWER_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("ocr_languages_unknown", extra={"error": type(exc).__name__})
        return None
    return "+".join(name for name in OCR_LANGUAGES if name in installed) or None


def ocr_pdf_pages_if_needed(
    pdf_path: Path,
    max_pages: int = 5,
    max_pixels: int = MAX_PIXELS_DEFAULT,
    tesseract_path: str = "",
    timeout_s: float = JOB_TIMEOUT_S,
) -> list[tuple[int, str]] | None:
    """OCR the first ``max_pages`` pages; a page whose render exceeds ``max_pixels`` is skipped
    (0 = no limit), because the render alone would be a host memory event. ``tesseract_path``
    names another program than the one in the Polder bundle or on ``PATH``. The pages share
    ``timeout_s`` equally; one that takes longer than its part is skipped."""
    try:
        import pytesseract
    except ImportError:
        logger.warning(
            "ocr_unavailable",
            extra={"hint": "install the 'ocr' extra of polder-document-tools"},
        )
        return None

    tesseract = find_tesseract(tesseract_path)
    language = _ocr_language(tesseract)
    ocr_pages: list[tuple[int, str]] = []
    with first_pages(pdf_path, max_pages) as pages:
        for i, page in enumerate(pages, start=1):
            pixels = render_pixels(page)
            if max_pixels and pixels > max_pixels:
                logger.warning(
                    "ocr_page_too_large",
                    extra={"page": i, "pixels": pixels, "max_pixels": max_pixels},
                )
                continue
            try:
                img = page.to_image(resolution=OCR_DPI).original
                with tesseract.selected(pytesseract):
                    txt = pytesseract.image_to_string(
                        img, lang=language, timeout=timeout_s / max(1, max_pages)
                    )
                if txt and txt.strip():
                    ocr_pages.append((i, txt))
            except Exception as exc:  # one unreadable page must not stop the others
                logger.warning("ocr_page_failed", extra={"page": i, "error": type(exc).__name__})
                continue

    return ocr_pages if ocr_pages else None


# ---------------------------
# Patterns
# ---------------------------


def _rx(expr: str) -> re.Pattern:
    return re.compile(expr, flags=re.IGNORECASE)


ORIGIN_PATTERNS = [
    _rx(r"\b(land(en)? van\s+(oorsprong|herkomst)|herkomstland|oorsprongsland)\b"),
    _rx(r"\b(ursprungsland|herkunftsland|land\s+des\s+ursprungs)\b"),
    _rx(r"\b(country(\(ies\))?\s+of\s+origin|origin\s+country|place\s+of\s+origin)\b"),
    _rx(r"\b(pays\s+d['\u2019]origine|origine\s+du\s+produit)\b"),
    _rx(r"\b(pa[ií]s\s+de\s+origen|origen\s+del\s+producto|pa[ií]s\s+originario)\b"),
]

CONSIGNMENT_PATTERNS = [
    _rx(
        r"\b(country\s+of\s+consignment|country\s+of\s+dispatch|country\s+of\s+provenance|shipped\s+from)\b"
    ),
    _rx(r"\b(pays\s+de\s+provenance|pays\s+d['\u2019]exp[ée]dition)\b"),
    _rx(r"\b(pa[ií]s\s+de\s+procedencia|pa[ií]s\s+de\s+expedici[oó]n)\b"),
    _rx(r"\b(land\s+van\s+verzending|land\s+van\s+afzending|land\s+van\s+provenance)\b"),
    _rx(r"\b(versandland|absendeland|land\s+der\s+versendung)\b"),
]

LAST_PROCESSING_PATTERNS = [
    _rx(
        r"\b(laatste\s+bewerking|laatste\s+behandeling|laatste\s+verwerking"
        r"|laatste\s+substanti[eë]le\s+bewerking|land\s+van\s+laatste\s+bewerking)\b"
    ),
    _rx(
        r"\b(letzte\s+bearbeitung|letzte\s+verarbeitung"
        r"|letzte\s+wesentliche\s+be[- ]?oder\s+verarbeitung)\b"
    ),
    _rx(
        r"\b(last\s+processing|last\s+substantial\s+transformation|final\s+assembly\s+in|processed\s+in)\b"
    ),
    _rx(
        r"\b(derni[eè]re\s+transformation\s+substantielle|derni[eè]re\s+transformation|assembl[eé]\s+en|fabriqu[eé]\s+en)\b"
    ),
    _rx(r"\b([uú]ltima\s+transformaci[oó]n\s+substancial|ensamblado\s+en|fabricado\s+en)\b"),
]

INGREDIENTS_HEADER_PATTERNS = [
    _rx(
        r"\b(list\s+of\s+ingredients|ingredients|ingrediënten|ingredienten|zutaten|liste\s+des\s+ingr[eé]dients|ingr[eé]dients|lista\s+de\s+ingredientes|ingredientes)\b"
    ),
]

COMPANY_HEADER_PATTERNS = [
    _rx(r"\b(company\s+information|company\s+info|contact\s+information)\b"),
    _rx(r"\b(contactgegevens|bedrijfsgegevens|bedrijfsinformatie|contact\s+informatie)\b"),
    _rx(r"\b(firmeninformationen|kontaktinformationen)\b"),
    _rx(r"\b(informations\s+sur\s+la\s+soci[eé]t[eé]|coordonn[ée]es)\b"),
    _rx(r"\b(informaci[oó]n\s+de\s+la\s+empresa|informaci[oó]n\s+de\s+contacto)\b"),
]

ADDRESS_ROLE_PATTERNS: list[tuple[str, re.Pattern]] = [
    (
        "manufacturer",
        _rx(
            r"\b(manufacturer|manufactured\s+by|made\s+by|hersteller|fabricant|fabricado\s+por|produit\s+par|produziert\s+von|fabrikant|producent)\b"
        ),
    ),
    (
        "importer",
        _rx(r"\b(importer|imported\s+by|importeur|importador|importiert\s+von|ingevoerd\s+door)\b"),
    ),
    (
        "distributor",
        _rx(
            r"\b(distributor|distributed\s+by|vertrieb|distributeur|distribuidor|gedistribueerd\s+door)\b"
        ),
    ),
    (
        "contact",
        _rx(
            r"\b(contact\s+information|contactgegevens|kontakt|coordonn[ée]es|informaci[oó]n\s+de\s+contacto)\b"
        ),
    ),
    (
        "sender",
        _rx(
            r"\b(sender|shipper|dispatch(ed)?\s+from|exporter|consignor|afzender|verzender|exp[ée]diteur|remitente)\b"
        ),
    ),
]

ADDRESS_LABEL_PATTERNS = [
    _rx(r"\b(company\s+name|address|postal\s+code|city)\b"),
    _rx(r"\b(bedrijfsnaam|adres|postcode|plaats|stad)\b"),
    _rx(r"\b(firmenname|adresse|plz|postleitzahl|ort|stadt)\b"),
    _rx(r"\b(nom\s+de\s+l['\u2019]entreprise|adresse|code\s+postal|ville)\b"),
    _rx(r"\b(nombre\s+de\s+la\s+empresa|direcci[oó]n|c[oó]digo\s+postal|ciudad)\b"),
]


POSTAL_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("NL", re.compile(r"\b\d{4}\s?[A-Z]{2}\b", re.IGNORECASE)),
    ("GB", re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?\s?\d[A-Z]{2})\b", re.IGNORECASE)),
    ("DE", re.compile(r"\b\d{5}\b")),
    ("FR", re.compile(r"\b\d{5}\b")),
    ("ES", re.compile(r"\b\d{5}\b")),
    ("US", re.compile(r"\b\d{5}(-\d{4})?\b")),
    ("BE", re.compile(r"\b\d{4}\b")),
]


def score_country_from_postal_context(text_block: str) -> tuple[str, float, str] | None:
    norm = normalize_for_lookup(text_block)

    if POSTAL_PATTERNS[0][1].search(text_block):
        return ("NL", 0.78, "Matched NL postcode pattern (1234 AB)")

    if POSTAL_PATTERNS[1][1].search(text_block):
        return ("GB", 0.70, "Matched UK postcode pattern")

    if re.search(r"\b\d{5}\b", text_block):
        fr_hint = re.search(r"\b(ville|code postal|coordonnees|entreprise)\b", norm)
        de_hint = re.search(r"\b(plz|stadt|adresse|firmenname|kontakt)\b", norm)
        es_hint = re.search(r"\b(codigo postal|ciudad|direccion|empresa|contacto)\b", norm)
        en_hint = re.search(r"\b(postal code|city|address|company)\b", norm)

        if fr_hint:
            return ("FR", 0.62, "5-digit postcode + French context")
        if de_hint:
            return ("DE", 0.62, "5-digit postcode + German context")
        if es_hint:
            return ("ES", 0.62, "5-digit postcode + Spanish context")
        if en_hint:
            return ("US", 0.45, "5-digit postcode + English labels (ambiguous)")

        return ("DE", 0.48, "5-digit postcode found but ambiguous (DE/FR/ES/US)")

    if re.search(r"\b\d{4}\b", text_block):
        nl_hint = re.search(r"\b(postcode|plaats|adres|bedrijfsnaam|contactgegevens)\b", norm)
        fr_hint = re.search(r"\b(code postal|ville|adresse|coordonnees)\b", norm)
        if nl_hint or fr_hint:
            return ("BE", 0.40, "4-digit postcode + Benelux-ish context (ambiguous)")
    return None


# ---------------------------
# Data classes
# ---------------------------


@dataclass
class Evidence:
    page: int
    confidence: float
    snippet: str


@dataclass
class FieldValue:
    countries: list[str]
    best_confidence: float
    evidence: list[Evidence]


def split_into_segments(text: str) -> list[str]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    segs = []
    segs.extend(lines)
    for i in range(len(lines) - 1):
        segs.append(lines[i] + " " + lines[i + 1])
    return segs


def extract_labeled_field(
    page: int, text: str, patterns: list[re.Pattern], field_name: str
) -> list[tuple[str, float, str]]:
    out = []
    segs = split_into_segments(text)
    for seg in segs:
        if any(pat.search(seg) for pat in patterns):
            countries = find_countries_in_text(seg)
            conf = 0.82 if re.search(r"[:\-\u2013]\s*", seg) else 0.72

            if not countries:
                parts = re.split(r"[:\-\u2013]\s*", seg, maxsplit=1)
                tail = parts[1] if len(parts) == 2 else ""
                if tail:
                    countries = find_countries_in_text(tail)
                    conf = 0.78

            for _name, iso2, _pos in countries:
                out.append((iso2, conf, seg[:350]))
    return out


def extract_trailing_country_lines(page: int, text: str) -> list[tuple[str, float, str]]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    page_has_ing = any(p.search(text) for p in INGREDIENTS_HEADER_PATTERNS)

    out = []
    for ln in lines:
        norm_ln = normalize_for_lookup(ln)
        tokens = norm_ln.split()

        if len(tokens) == 1:
            continue

        for n in (4, 3, 2, 1):
            if len(tokens) < n:
                continue
            tail = " ".join(tokens[-n:])
            if tail in NON_COUNTRIES:
                continue
            if tail in COUNTRY_LEXICON:
                iso2 = COUNTRY_LEXICON[tail]
                conf = 0.55 + (0.12 if page_has_ing else 0.0)
                out.append((iso2, min(0.80, conf), ln[:350]))
                break
    return out


def extract_sender_country(page: int, text: str) -> list[tuple[str, float, str]]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    norm = [normalize_for_lookup(ln) for ln in lines]

    top_n = min(35, len(lines))
    cut = top_n
    for i in range(top_n):
        ln_norm = norm[i]
        if any(pat.search(ln_norm) for pat in INGREDIENTS_HEADER_PATTERNS):
            cut = i
            break
        if ";" in lines[i]:
            cut = min(cut, i)
            break

    top_block = "\n".join(lines[: max(1, cut)])

    anchor = None
    for i in range(top_n):
        if any(pat.search(norm[i]) for pat in COMPANY_HEADER_PATTERNS):
            anchor = i
            break

    if anchor is not None:
        start = anchor
        end = min(len(lines), anchor + 18)
        block = "\n".join(lines[start:end])
    else:
        block = top_block

    hits = find_countries_in_text(block)
    iso2s = []
    seen = set()
    for _name, iso2, _pos in hits:
        if iso2 not in seen:
            seen.add(iso2)
            iso2s.append(iso2)

    out = []
    for c in iso2s:
        out.append((c, 0.75, (block[:300] + "\n[sender inferred from company/top section]")[:350]))
    return out


def find_address_blocks(text: str) -> list[tuple[str, str]]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    norm = [normalize_for_lookup(ln) for ln in lines]

    blocks: list[tuple[str, str]] = []

    anchors: list[tuple[int, str]] = []
    for i, ln in enumerate(norm):
        for role, pat in ADDRESS_ROLE_PATTERNS:
            if pat.search(ln):
                anchors.append((i, role))

    if not anchors:
        for i, ln in enumerate(norm):
            if any(p.search(ln) for p in ADDRESS_LABEL_PATTERNS):
                anchors.append((i, "contact"))
                break

    if not anchors:
        postal_any = re.compile(
            r"(\b\d{4}\s?[A-Z]{2}\b)|(\b[A-Z]{1,2}\d[A-Z\d]?\s?\d[A-Z]{2}\b)|(\b\d{5}(-\d{4})?\b)|(\b\d{4}\b)",
            re.IGNORECASE,
        )
        for i, ln in enumerate(lines):
            if postal_any.search(ln):
                anchors.append((max(0, i - 2), "sender"))
                break

    for idx, role in anchors:
        start = max(0, idx)
        end = min(len(lines), idx + 14)
        block_lines = lines[start:end]
        block_join = "\n".join(block_lines)

        if any(p.search(block_join) for p in ADDRESS_LABEL_PATTERNS) or re.search(
            r"\b\d{4,5}\b", block_join
        ):
            blocks.append((role, block_join))

    return blocks


def infer_country_from_address_blocks(page: int, text: str) -> list[tuple[str, str, float, str]]:
    out: list[tuple[str, str, float, str]] = []
    blocks = find_address_blocks(text)

    for role, block in blocks:
        explicit = find_countries_in_text(block)
        if explicit:
            seen = set()
            for _name, iso2, _pos in explicit:
                if iso2 in seen:
                    continue
                seen.add(iso2)
                out.append(
                    (
                        role,
                        iso2,
                        0.72,
                        (block[:260] + "\n[explicit country in address block]")[:350],
                    )
                )
            continue

        inferred = score_country_from_postal_context(block)
        if inferred:
            iso2, conf, reason = inferred
            out.append((role, iso2, conf, (block[:260] + f"\n[reason: {reason}]")[:350]))

    return out


def merge_field_values(items: list[tuple[str, float, str]], page: int) -> FieldValue:
    if not items:
        return FieldValue(countries=[], best_confidence=0.0, evidence=[])

    countries = []
    seen = set()
    best = 0.0
    ev: list[Evidence] = []

    for iso2, conf, snip in items:
        if iso2 not in seen:
            seen.add(iso2)
            countries.append(iso2)
        best = max(best, conf)
        ev.append(Evidence(page=page, confidence=conf, snippet=snip))

    return FieldValue(countries=countries, best_confidence=round(best, 3), evidence=ev[:12])


def choose_best_country(codes_with_conf: list[tuple[str, float]]) -> str | None:
    if not codes_with_conf:
        return None
    codes_with_conf = sorted(codes_with_conf, key=lambda x: (-x[1], x[0]))
    return codes_with_conf[0][0]


def pick_single_dispatch(structured: dict[str, FieldValue]) -> list[str]:
    """Return 0..1 dispatch countries, preferring explicit consignment > last
    processing > sender_address > sender_country (top/company block)."""

    def looks_like_country_list(fv: FieldValue) -> bool:
        if len(fv.countries) >= 3:
            return True
        return any(";" in (e.snippet or "") for e in fv.evidence)

    def pick_best_from_fv(fv: FieldValue) -> str | None:
        if not fv or not fv.countries:
            return None
        return fv.countries[0]

    fv = structured.get("consignment")
    if fv and fv.countries:
        return [fv.countries[0]]

    fv = structured.get("last_processing")
    if fv and fv.countries:
        return [fv.countries[0]]

    fv = structured.get("sender_address")
    if fv and fv.countries and not looks_like_country_list(fv):
        return [fv.countries[0]]

    fv = structured.get("sender_country")
    if fv and fv.countries and not looks_like_country_list(fv):
        return [fv.countries[0]]

    return []


# ---------------------------
# Main extraction
# ---------------------------


def extract_structured(
    pdf_path: Path,
    use_ocr: bool = False,
    *,
    max_pages: int = 200,
    max_pixels: int = MAX_PIXELS_DEFAULT,
    tesseract_path: str = "",
    timeout_s: float = JOB_TIMEOUT_S,
) -> dict[str, FieldValue]:
    origin_items: list[tuple[str, float, str]] = []
    multi_origin_items: list[tuple[str, float, str]] = []
    cons_items: list[tuple[str, float, str]] = []
    lastproc_items: list[tuple[str, float, str]] = []
    unlabeled_origin_items: list[tuple[str, float, str]] = []
    sender_items: list[tuple[str, float, str]] = []

    address_role_hits: list[tuple[str, str, float, str, int]] = []

    pages = list(iter_pdf_pages_text(pdf_path, max_pages))
    nonempty_ratio = sum(1 for _, t in pages if t.strip()) / max(1, len(pages))

    if use_ocr and nonempty_ratio < 0.25:
        ocr_pages = ocr_pdf_pages_if_needed(
            pdf_path,
            max_pages=min(5, len(pages)),
            max_pixels=max_pixels,
            tesseract_path=tesseract_path,
            timeout_s=timeout_s,
        )
        if ocr_pages:
            for pnum, t in ocr_pages:
                origin_items += extract_labeled_field(pnum, t, ORIGIN_PATTERNS, "origin")
                cons_items += extract_labeled_field(pnum, t, CONSIGNMENT_PATTERNS, "consignment")
                lastproc_items += extract_labeled_field(
                    pnum, t, LAST_PROCESSING_PATTERNS, "last_processing"
                )
                unlabeled_origin_items += extract_trailing_country_lines(pnum, t)
                multi_origin_items += extract_multi_country_lines(pnum, t)
                sender_items += extract_sender_country(pnum, t)

                for role, iso2, conf, snip in infer_country_from_address_blocks(pnum, t):
                    address_role_hits.append((role, iso2, conf, snip, pnum))

    for pnum, t in pages:
        if not t.strip():
            continue
        origin_items += extract_labeled_field(pnum, t, ORIGIN_PATTERNS, "origin")
        cons_items += extract_labeled_field(pnum, t, CONSIGNMENT_PATTERNS, "consignment")
        lastproc_items += extract_labeled_field(
            pnum, t, LAST_PROCESSING_PATTERNS, "last_processing"
        )
        unlabeled_origin_items += extract_trailing_country_lines(pnum, t)
        multi_origin_items += extract_multi_country_lines(pnum, t)
        sender_items += extract_sender_country(pnum, t)

        for role, iso2, conf, snip in infer_country_from_address_blocks(pnum, t):
            address_role_hits.append((role, iso2, conf, snip, pnum))

    origin = merge_field_values(origin_items, page=1)
    origin_multi = merge_field_values(multi_origin_items, page=1)
    consignment = merge_field_values(cons_items, page=1)
    last_processing = merge_field_values(lastproc_items, page=1)
    origin_unlabeled = merge_field_values(unlabeled_origin_items, page=1)
    sender_country = merge_field_values(sender_items, page=1)

    addr_by_role: dict[str, FieldValue] = {}
    for role in ("sender", "manufacturer", "importer", "distributor", "contact"):
        role_items = [
            (iso2, conf, snip) for (r, iso2, conf, snip, _p) in address_role_hits if r == role
        ]
        addr_by_role[role] = merge_field_values(role_items, page=1)

    pooled_candidates: list[tuple[str, float]] = []
    for role in ("sender", "manufacturer", "distributor", "importer", "contact"):
        fv = addr_by_role.get(role)
        if not fv or not fv.countries:
            continue
        role_weight = {
            "sender": 0.10,
            "manufacturer": 0.06,
            "distributor": 0.04,
            "importer": 0.02,
            "contact": 0.00,
        }[role]
        for c in fv.countries:
            pooled_candidates.append((c, min(0.90, fv.best_confidence + role_weight)))

    inferred_best_from_address = choose_best_country(pooled_candidates)

    if not last_processing.countries and inferred_best_from_address:
        last_processing = FieldValue(
            countries=[inferred_best_from_address],
            best_confidence=0.50,
            evidence=[
                Evidence(
                    page=1,
                    confidence=0.50,
                    snippet=(
                        "Best guess: inferred from address blocks "
                        "(sender/manufacturer/importer/contact)."
                    ),
                )
            ],
        )

    return {
        "origin": origin,
        "origin_multi": origin_multi,
        "consignment": consignment,
        "last_processing": last_processing,
        "origin_candidate_unlabeled": origin_unlabeled,
        "sender_country": sender_country,
        "sender_address": addr_by_role["sender"],
        "manufacturer_address": addr_by_role["manufacturer"],
        "importer_address": addr_by_role["importer"],
        "distributor_address": addr_by_role["distributor"],
        "contact_address": addr_by_role["contact"],
    }


def run_pdf_origin(
    pdf_path: Path,
    use_ocr: bool = False,
    *,
    max_pages: int | None = None,
    max_pixels: int | None = None,
    tesseract_path: str | None = None,
    timeout_s: float | None = None,
) -> dict:
    """Run the extractor and return the result as plain data.

    The result has the keys ``payload`` (``origin_countries`` and ``dispatch_countries``, both
    sorted lists of ISO 3166-1 alpha-2 codes), ``best_confidence``, ``evidence`` (rows with
    ``page``, ``confidence``, ``snippet``), and ``extraction_version``.

    ``max_pages``, ``max_pixels``, ``tesseract_path`` and ``timeout_s`` (for OCR) default to the
    settings ``max_pages``, ``max_render_pixels``, ``tesseract_path`` and
    ``job_timeout_seconds``."""

    if max_pages is None or max_pixels is None or tesseract_path is None or timeout_s is None:
        settings = get_settings()
        max_pages = settings.max_pages if max_pages is None else max_pages
        max_pixels = settings.max_render_pixels if max_pixels is None else max_pixels
        tesseract_path = settings.tesseract_path if tesseract_path is None else tesseract_path
        timeout_s = settings.job_timeout_seconds if timeout_s is None else timeout_s
    structured = extract_structured(
        pdf_path,
        use_ocr=use_ocr,
        max_pages=max_pages,
        max_pixels=max_pixels,
        tesseract_path=tesseract_path,
        timeout_s=timeout_s,
    )

    def uniq(seq):
        out = []
        seen = set()
        for x in seq:
            if x and x not in seen:
                out.append(x)
                seen.add(x)
        return out

    origins: list[str] = []
    if structured.get("origin") and structured["origin"].countries:
        origins += structured["origin"].countries
    if structured.get("origin_multi") and structured["origin_multi"].countries:
        origins += structured["origin_multi"].countries
    if (
        structured.get("origin_candidate_unlabeled")
        and structured["origin_candidate_unlabeled"].countries
    ):
        origins += structured["origin_candidate_unlabeled"].countries

    dispatch = pick_single_dispatch(structured)

    origins_sorted = sorted(uniq(origins))
    dispatch_sorted = sorted(uniq(dispatch))

    # Aggregate evidence rows from origin, consignment, last processing, and the sender address.
    evidence: list[dict] = []
    best_conf = 0.0
    for key in ("origin", "origin_multi", "consignment", "last_processing", "sender_address"):
        fv = structured.get(key)
        if not fv:
            continue
        if fv.best_confidence > best_conf:
            best_conf = fv.best_confidence
        for e in fv.evidence[:6]:
            evidence.append(
                {"page": e.page, "confidence": round(e.confidence, 3), "snippet": e.snippet}
            )

    return {
        "payload": {
            "origin_countries": origins_sorted,
            "dispatch_countries": dispatch_sorted,
        },
        "best_confidence": round(best_conf, 3),
        "evidence": evidence[:24],
        "extraction_version": EXTRACTION_VERSION,
    }
