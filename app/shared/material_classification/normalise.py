"""Description normalisation: one raw SAP description to a list of typed tokens.

What it does, in order:

1. Upper-case, repair garbled characters, and canonicalise the multi-word synonyms (``O RING``, ``FLOOD LIGHT``).
2. Cut the description at the part-number marker (``PN:``, ``P/N``, ``REF``): what follows is a part number.
3. Tokenise. A token that contains a digit is a CODE -- a part number, size, rating or model. A CODE is never
   looked up as a word, so ``KIT000562`` is not the word KIT and ``6205`` is not a component.
4. Mark the structure words: ``FOR`` / ``F/`` (what follows is the application, not the part), ``WITH`` / ``C/W`` /
   ``W/`` (what follows is an accessory), ``AND`` / ``&`` / ``+`` (a join). Each token carries the region it is in.
5. Canonicalise words (explicit synonyms and known misspellings, then plurals).
6. Remember when a word comes straight after a dimension (``25MM SHAFT``): the engine does not take such a word
   for the component when something else could be.

No fuzzy matching, no guessing: a word is either in a table or it is left as it is.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from app.shared.material_classification import lexicon

NAME = "NAME"
APPLICATION = "APPLICATION"
ACCESSORY = "ACCESSORY"
TAIL = "TAIL"

WORD = "WORD"
CODE = "CODE"
NOISE = "NOISE"
MARK = "MARK"

TRUNCATION_LENGTH = 40
"""SAP's description limit (MAKTX). A description this long may have been cut."""

_TOKEN = re.compile(r"[A-Z0-9]+(?:[-/.'][A-Z0-9]+)*|[&+]")
_PART_NUMBER = re.compile(r"\bP\.?\s?/\s?N\b|\bP\.?N\.?\s*[:.]|\bPART\s+(?:NO|NUMBER)\b\.?|\bREF\b\.?")
_DIMENSION = re.compile(
    r"^\d+(?:[.,]\d+)?(?:MM|CM|M|IN|KG|KW|V|A|BAR|L|LT|T|MPA|KPA|HZ|RPM)?$|^\d+(?:[.,]\d+)?X\d"
)
_HYPHEN_KEEP = frozenset({"T-HEAD", "T-PIECE", "NON-RETURN", "LCC-R", "MK-III", "TRU-TRAC", "SELF-ALIGNING"})

_WITH_MARKERS = frozenset({"WITH", "INCL", "INCLUDING", "C/W"})
_JOINS = frozenset({"AND", "&", "+"})


@dataclass(frozen=True)
class Token:
    text: str
    kind: str
    region: str
    after_dimension: bool = False
    position: int = 0


@dataclass(frozen=True)
class NormalisedDescription:
    raw: str
    text: str
    tokens: tuple[Token, ...]
    part_number_marker: bool
    truncated: bool
    name_text: str = ""
    """The cleaned, upper-cased text before any part-number marker (synonyms applied, ``F/THREAD`` already
    ``FULL THREAD``). What the attribute reader reads, so a part number can never be read as a size."""

    def region(self, name: str) -> tuple[Token, ...]:
        return tuple(t for t in self.tokens if t.region == name)


def singular(word: str) -> str:
    """A plain-word token's singular, so BEARINGS meets BEARING. Applied to descriptions and to the taxonomy
    alike, so only consistency matters. Words that end in S for a reason are left alone."""
    if len(word) <= 3 or word in lexicon.KEEP_PLURAL or any(ch.isdigit() for ch in word):
        return word
    if word.endswith("ES") and word[:-2].endswith(("CH", "SH", "X", "SS", "Z")):
        return word[:-2]
    if word.endswith("S") and not word.endswith(("SS", "US", "IS", "AS")):
        return word[:-1]
    return word


def _clean(raw: str) -> str:
    s = unicodedata.normalize("NFKC", raw or "").upper()
    s = re.sub(r"[�Ø⌀]", " ", s)
    for pattern, replacement in lexicon.PHRASE_SYNONYMS:
        s = pattern.sub(replacement, s)
    return s


def _canonical_word(word: str) -> str:
    word = word.strip("-'.")
    if word.endswith("'S") and len(word) > 3:
        word = word[:-2]
    word = lexicon.MISSPELLINGS.get(word, word)
    word = lexicon.WORD_SYNONYMS.get(word, word)
    return singular(word)


def term_words(term: str) -> tuple[str, ...]:
    """A taxonomy or lexicon term as the canonical word tuple the matcher compares against.

    ``O-RING`` -> ``("ORING",)``; ``ADAPTOR SLEEVE`` -> ``("ADAPTER", "SLEEVE")``. A term goes through exactly the
    pipeline a description does, so the two cannot drift apart.
    """
    out: list[str] = []
    for tok in _TOKEN.findall(_clean(term)):
        if tok in _HYPHEN_KEEP:
            out.append(tok)
        elif ("-" in tok or "/" in tok) and all(part.isalpha() for part in re.split(r"[-/]", tok) if part):
            out.extend(_canonical_word(part) for part in re.split(r"[-/]", tok) if part)
        else:
            out.append(_canonical_word(tok))
    return tuple(w for w in out if w)


def normalise(description: str | None) -> NormalisedDescription:
    raw = description or ""
    cleaned = _clean(raw)

    part_number_marker = False
    tail_text = ""
    match = _PART_NUMBER.search(cleaned)
    if match:
        part_number_marker = True
        tail_text = cleaned[match.end():]
        cleaned = cleaned[: match.start()]

    pieces: list[tuple[str, str]] = []  # (text, kind) before regions are assigned
    for source, in_tail in ((cleaned, False), (tail_text, True)):
        for tok in _TOKEN.findall(source):
            if in_tail:
                pieces.append((tok, "TAILTOKEN"))
                continue
            if tok in ("&", "+"):
                pieces.append((tok, "JOIN"))
            elif tok in _WITH_MARKERS:
                pieces.append(("WITH", "WITHMARK"))
            elif tok == "FOR":
                pieces.append(("FOR", "FORMARK"))
            elif tok == "AND":
                pieces.append(("AND", "JOIN"))
            elif re.fullmatch(r"W/.+", tok):
                pieces.append(("WITH", "WITHMARK"))
                pieces.append((tok[2:], "PLAIN"))
            elif re.fullmatch(r"F/[A-Z].*", tok):
                pieces.append(("FOR", "FORMARK"))
                pieces.append((tok[2:], "PLAIN"))
            else:
                pieces.append((tok, "PLAIN"))

    tokens: list[Token] = []
    region = NAME
    previous_dimension = False
    for text, tag in pieces:
        if tag == "TAILTOKEN":
            tokens.append(Token(text, CODE if any(c.isdigit() for c in text) else NOISE, TAIL, False, len(tokens)))
            continue
        if tag == "FORMARK":
            region = APPLICATION
            tokens.append(Token("FOR", MARK, region, False, len(tokens)))
            continue
        if tag == "WITHMARK":
            if region == NAME:
                region = ACCESSORY
            tokens.append(Token("WITH", MARK, region, False, len(tokens)))
            continue
        if tag == "JOIN":
            tokens.append(Token("AND" if text in ("&", "+") else text, MARK, region, False, len(tokens)))
            continue

        if text in _HYPHEN_KEEP:
            parts = [text]
        elif ("-" in text or "/" in text) and all(part.isalpha() for part in re.split(r"[-/]", text) if part):
            # SCRAP/OLD, ON/OFF, HEX-HEAD: alphabetic pieces joined by a separator are separate words
            parts = [p for p in re.split(r"[-/]", text) if p]
        else:
            parts = [text]
        for part in parts:
            if any(ch.isdigit() for ch in part):
                kind = CODE
                word = part
            elif "/" in part and not all(piece.isalpha() for piece in part.split("/") if piece):
                kind, word = NOISE, part
            else:
                word = _canonical_word(part)
                kind = WORD if len(word) > 2 else NOISE
            dimension = kind == CODE and bool(_DIMENSION.match(part))
            tokens.append(Token(word, kind, region, previous_dimension and kind == WORD, len(tokens)))
            if kind == CODE:
                previous_dimension = dimension
            elif kind == NOISE and word in ("X", "BY"):
                pass  # "100 X 50 X 25MM SHAFT": the X between dimensions keeps the dimension state
            else:
                previous_dimension = False

    text = " ".join(t.text for t in tokens)
    return NormalisedDescription(
        raw=raw,
        text=text,
        tokens=tuple(tokens),
        part_number_marker=part_number_marker,
        truncated=len(raw.strip()) >= TRUNCATION_LENGTH,
        name_text=cleaned,
    )
