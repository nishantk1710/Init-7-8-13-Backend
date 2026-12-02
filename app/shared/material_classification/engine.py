"""The rule-based classifier: one description (and MTART) to a Category, a Subcategory and a confidence.

Deterministic. No model, no fuzzy matching, no learned weights: the same text always gives the same answer, and
the answer says why.

HOW IT DECIDES
--------------
1. **Item class** from MTART and the wording (``item_class.py``). A class that is not a part name (scrap, used,
   product, placeholder) is not classified: LOW, no category.
2. **Normalise** (``normalise.py``): tokens typed WORD / CODE / NOISE / MARK, each in a region -- NAME (the part),
   APPLICATION (after ``FOR``: where it is fitted), ACCESSORY (after ``WITH`` / ``C/W``), TAIL (after ``PN:``).
3. **Find components** in the NAME region only: taxonomy terms and phrases, longest first. A machine phrase
   (``FILTER PRESS``) is context when anything else names a component. A word straight after a dimension
   (``25MM SHAFT``) is a specification, not the component, when another component exists. A *weak* term
   (``ROLLER`` in ``BEARING ROLLER``) is a qualifier when another component exists.
4. **Decide the head.** One distinct category: that is the head. Several: the description is AMBIGUOUS -- LOW, no
   category -- unless the one explicit equipment rule applies (an equipment noun, then a maker or model word, then
   exactly one other component: ``PUMP KSB LCC-R O-RING`` is an O-ring). There is NO general dominance rule: an
   ambiguity is never settled by ranking one noun above another.
5. **Subcategory.** The head category's axis values are read from the name phrase. A generic value (``ROLLER``)
   never conflicts with one of its own kinds; two different values on one axis is a conflict, not a choice.
6. **Confidence** (see ``types.Confidence``). Unrecognised content words are the main brake: one *before* the head
   makes the result LOW (it may be the real noun: ``DIAPHRAGM COMPRESSOR``, ``COLLAR SPLITTER ... BOLT``); one
   *after* the head caps it at MEDIUM; one after an equipment noun makes it LOW (it may be a part of that
   equipment: ``PUMP ... DISCHARGE PIECE``).

A LOW result has ``category = None``. The category it leans towards, if any, is in ``tentative_category`` for the
reviewer; no rule ever reads it.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass

from app.shared.material_classification import attributes as attribute_reader
from app.shared.material_classification import lexicon, normalise
from app.shared.material_classification.item_class import DEFAULT_SKIPPED_ITEM_CLASSES, item_class_for
from app.shared.material_classification.taxonomy import TAXONOMY, Axis, Taxonomy
from app.shared.material_classification.types import Classification, Confidence, ItemClass
from app.shared.material_classification.version import CLASSIFIER_VERSION

# reason codes -- stable, stored, and tested
SINGLE_HEAD_RESOLVED = "SINGLE_HEAD_RESOLVED"
EQUIPMENT_CONTEXT = "EQUIPMENT_CONTEXT_HEAD"
SUPPLIED_WITH_MATING_PARTS = "SUPPLIED_WITH_MATING_PARTS"
SUBCATEGORY_UNRESOLVED = "SUBCATEGORY_UNRESOLVED"
AXIS_CONFLICT = "AXIS_CONFLICT"
UNRECOGNISED_AFTER_HEAD = "UNRECOGNISED_WORDS_AFTER_HEAD"
UNRECOGNISED_BEFORE_HEAD = "UNRECOGNISED_WORDS_BEFORE_HEAD"
EQUIPMENT_UNRECOGNISED = "EQUIPMENT_WITH_UNRECOGNISED_WORDS"
AMBIGUOUS = "AMBIGUOUS_COMPONENTS"
MULTI_COMPONENT = "MULTI_COMPONENT"
NO_COMPONENT = "NO_COMPONENT_TERM"
HEAD_AFTER_MARKER = "HEAD_AFTER_MARKER"
ITEM_CLASS_SKIPPED = "ITEM_CLASS_NOT_A_PART"

MATING_PARTS: dict[str, frozenset[str]] = {
    "bolt": frozenset({"nut", "washer"}),
    "stud": frozenset({"nut", "washer"}),
}
"""A bolt or stud supplied WITH its own nuts / washers (``U-BOLT M12 X 50MM ... C/W NUTS``, ``16MM PLATED STUD C/W
... HEX NUTS``) is still a bolt / stud. PENDING REVIEW (decision 7): the identity is recorded (tentative category,
reason ``SUPPLIED_WITH_MATING_PARTS``) but the result stays LOW, so no rule can act on it until it is approved."""


@dataclass(frozen=True)
class ClassifierOptions:
    skip_item_classes: frozenset[ItemClass] = DEFAULT_SKIPPED_ITEM_CLASSES
    """Item classes that are not classified. Configurable because whether e.g. ROH or HIBE belong is a business
    scope decision; the default skips only what is clearly not a part."""


@dataclass(frozen=True)
class _Entry:
    category: str
    axis: str | None
    value: str | None
    weak: bool
    term: str


@dataclass(frozen=True)
class _Match:
    start: int
    end: int
    kind: str  # "component" | "context"
    entry: _Entry | None = None
    fallback: str | None = None
    words: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Component:
    start: int
    end: int
    category: str
    entry: _Entry
    after_dimension: bool


def _expand(term: str) -> list[tuple[str, ...]]:
    """``"A B"`` is one phrase; ``"A+B"`` is those words adjacent in any order."""
    if "+" not in term:
        words = normalise.term_words(term)
        return [words] if words else []
    parts = [normalise.term_words(p) for p in term.split("+")]
    return [tuple(itertools.chain.from_iterable(order)) for order in itertools.permutations(p for p in parts if p)]


class _Index:
    def __init__(self, taxonomy: Taxonomy) -> None:
        self.taxonomy = taxonomy
        self.components: dict[tuple[str, ...], _Entry] = {}
        self.sub_terms: dict[str, list[tuple[tuple[str, ...], str, str]]] = {}
        self.qualifier_words: set[str] = set()
        self.context_phrases: dict[tuple[str, ...], str | None] = {}
        self.max_len = 1

        self.neutral_qualifiers: dict[str, frozenset[str]] = {}
        for category in taxonomy.categories.values():
            neutral = frozenset(w for q in category.qualifiers for w in normalise.term_words(q))
            self.neutral_qualifiers[category.key] = neutral
            self.qualifier_words |= neutral
            weak = {w for t in category.weak_terms for w in [normalise.term_words(t)] if w}
            for term in category.terms:
                for words in _expand(term):
                    self._add(words, _Entry(category.key, None, None, words in weak, term))
            for sub in category.subcategories:
                for term in sub.terms:
                    for words in _expand(term):
                        self.sub_terms.setdefault(category.key, []).append((words, sub.axis, sub.value))
                        if len(words) > 1:
                            self._add(words, _Entry(category.key, sub.axis, sub.value, False, term))
                        else:
                            self.qualifier_words.add(words[0])

        for phrase, fallback in lexicon.CONTEXT_PHRASES.items():
            words = normalise.term_words(phrase)
            self.context_phrases[words] = fallback
            self.max_len = max(self.max_len, len(words))

    def _add(self, words: tuple[str, ...], entry: _Entry) -> None:
        existing = self.components.get(words)
        if existing is not None and existing.category != entry.category:
            raise ValueError(
                f"taxonomy term {' '.join(words)!r} names two categories: {existing.category} and {entry.category}"
            )
        if existing is not None and existing.axis is not None and entry.axis is None:
            return  # keep the entry that carries an axis value
        self.components[words] = entry
        self.max_len = max(self.max_len, len(words))

    def scan(self, tokens: list[normalise.Token]) -> list[_Match]:
        matches: list[_Match] = []
        i = 0
        while i < len(tokens):
            found = None
            for length in range(min(self.max_len, len(tokens) - i), 0, -1):
                window = tokens[i : i + length]
                if any(t.kind != normalise.WORD for t in window):
                    continue
                key = tuple(t.text for t in window)
                if key in self.context_phrases:
                    found = _Match(i, i + length, "context", fallback=self.context_phrases[key], words=key)
                elif key in self.components:
                    found = _Match(i, i + length, "component", entry=self.components[key], words=key)
                if found:
                    break
            if found:
                matches.append(found)
                i = found.end
            else:
                i += 1
        return matches


def _occurs(words: list[str], phrase: tuple[str, ...]) -> bool:
    n = len(phrase)
    return any(tuple(words[i : i + n]) == phrase for i in range(len(words) - n + 1))


def _most_specific(axis: Axis, values: set[str]) -> str | None:
    """The value every other value is an ancestor of, or ``None`` when two values genuinely disagree."""
    if len(values) == 1:
        return next(iter(values))
    parents = dict(axis.values)

    def chain(value: str) -> set[str]:
        out, seen = set(), {value}
        while parents.get(value) is not None and parents[value] not in seen:
            value = parents[value]
            out.add(value)
            seen.add(value)
        return out

    for candidate in values:
        if all(other == candidate or other in chain(candidate) for other in values):
            return candidate
    return None


class Classifier:
    def __init__(self, taxonomy: Taxonomy = TAXONOMY, options: ClassifierOptions | None = None) -> None:
        self.taxonomy = taxonomy
        self.options = options or ClassifierOptions()
        self.index = _Index(taxonomy)
        self._context = frozenset(normalise.singular(w) for w in lexicon.CONTEXT_WORDS)
        self._modifier = frozenset(normalise.singular(w) for w in lexicon.MODIFIER_WORDS)
        self._packaging = frozenset(normalise.singular(w) for w in lexicon.PACKAGING_WORDS)
        self._known = frozenset(
            normalise.singular(w)
            for group in (lexicon.CONTEXT_WORDS, lexicon.MODIFIER_WORDS, lexicon.SPEC_WORDS, lexicon.UNIT_WORDS,
                          lexicon.STOP_WORDS, lexicon.PACKAGING_WORDS, lexicon.CONDITION_WORDS)
            for w in group
        )
        self._all_qualifier_words = frozenset(self.index.qualifier_words)
        self._head_qualifier_words = {
            category: frozenset(w[0] for w, _, _ in self.index.sub_terms.get(category, []) if len(w) == 1)
            | self.index.neutral_qualifiers.get(category, frozenset())
            for category in taxonomy.categories
        }

    # ------------------------------------------------------------------------------------------ public

    def classify(
        self, description: str | None, *, material_type: str | None = None, material_number: str | None = None
    ) -> Classification:
        nd = normalise.normalise(description)
        item_class = item_class_for(material_type, nd)

        def result(confidence, reason, evidence, *, category=None, subcategory=None, axes=(), terms=(),
                   tentative=None, competing=(), ambiguous=False, unresolved=(), multi=False):
            return Classification(
                material_number=material_number,
                normalised_description=nd.text,
                material_type=material_type,
                item_class=item_class,
                category=category,
                subcategory=subcategory,
                axes=tuple(axes),
                confidence=confidence,
                reason=reason,
                evidence=tuple(evidence),
                component_terms=tuple(terms),
                tentative_category=tentative,
                competing_categories=tuple(competing),
                ambiguous=ambiguous,
                unresolved_words=tuple(unresolved),
                multi_component=multi,
                truncated=nd.truncated,
                classifier_version=CLASSIFIER_VERSION,
                attributes=attribute_reader.extract(nd.name_text, category or tentative, truncated=nd.truncated),
            )

        if item_class in self.options.skip_item_classes:
            return result(Confidence.LOW, ITEM_CLASS_SKIPPED, [f"item class {item_class.value}: not classified as a part"])

        name = [t for t in nd.tokens if t.region == normalise.NAME]
        accessory = [t for t in nd.tokens if t.region == normalise.ACCESSORY]
        application = [t for t in nd.tokens if t.region == normalise.APPLICATION]

        matches = self.index.scan(name)
        accessory_components = [m for m in self.index.scan(accessory) if m.kind == "component"]
        application_components = [m for m in self.index.scan(application) if m.kind == "component"]
        evidence: list[str] = []

        # components, with machine phrases, weak terms and specification words set aside
        components = [
            _Component(m.start, m.end, m.entry.category, m.entry, name[m.start].after_dimension)
            for m in matches
            if m.kind == "component"
        ]
        for m in matches:
            if m.kind != "context":
                continue
            if components:
                evidence.append(f"machine phrase {' '.join(m.words)} treated as context")
            elif m.fallback:
                fallback_entry = _Entry(m.fallback, None, None, False, " ".join(m.words))
                components.append(_Component(m.start, m.end, m.fallback, fallback_entry, False))
        components.sort(key=lambda c: c.start)

        if any(not c.entry.weak for c in components):
            weak = [c for c in components if c.entry.weak]
            if weak:
                evidence.append("weak term(s) read as qualifiers: " + ", ".join(c.entry.term for c in weak))
            components = [c for c in components if not c.entry.weak]
        if len(components) > 1:
            kept = [c for c in components if not c.after_dimension]
            if kept and len(kept) < len(components):
                evidence.append(
                    "after a dimension, read as a specification: "
                    + ", ".join(c.entry.term for c in components if c.after_dimension)
                )
                components = kept

        consumed = {i for m in matches for i in range(m.start, m.end)}
        terms = tuple(c.entry.term for c in components)
        categories = list(dict.fromkeys(c.category for c in components))

        unresolved: list[tuple[int, str]] = []
        for i, token in enumerate(name):
            if i in consumed or token.kind != normalise.WORD:
                continue
            if token.text in self._known:
                continue
            unresolved.append((i, token.text))
        # for a result with no single head, every category's qualifier words count as known (no noise)
        unresolved_words = tuple(w for _, w in unresolved if w not in self._all_qualifier_words)

        joined = any(t.kind == normalise.MARK and t.text == "AND" for t in name)
        packaging = any(
            i not in consumed and t.kind == normalise.WORD and t.text in self._packaging
            for i, t in enumerate(name)
        )

        if not components:
            if accessory_components or application_components:
                return result(Confidence.LOW, HEAD_AFTER_MARKER,
                              ["the only component named is after FOR / WITH, so the part itself is unknown"],
                              unresolved=unresolved_words)
            return result(Confidence.LOW, NO_COMPONENT, ["no component term in the name phrase"],
                          unresolved=unresolved_words)

        # ---- more than one category
        head_category = categories[0]
        reason = SINGLE_HEAD_RESOLVED
        if len(categories) > 1:
            head = self._equipment_head(name, components, categories)
            if head is None:
                families = {self.taxonomy.categories[c].family for c in categories}
                multi = joined or packaging or (len(categories) >= 3 and len(families) == 1)
                ev = evidence + [f"competing components: {', '.join(categories)}"]
                return result(
                    Confidence.LOW, MULTI_COMPONENT if multi else AMBIGUOUS, ev, terms=terms,
                    competing=categories, ambiguous=True, unresolved=unresolved_words, multi=multi,
                )
            head_category = head
            reason = EQUIPMENT_CONTEXT
            evidence.append(f"equipment context: the machine noun and a maker/model word precede {head_category}")

        head_components = [c for c in components if c.category == head_category]
        head_start = min(c.start for c in head_components)
        head_end = max(c.end for c in head_components)
        # Qualifier words are known only for the head's own category: CAP qualifies a screw head, but in
        # BEARING CAP it is a noun nobody has classified, and it must count against the result.
        head_words = self._head_qualifier_words.get(head_category, frozenset())
        unresolved_for_head = [(i, w) for i, w in unresolved if w not in head_words]
        unresolved_words = tuple(w for _, w in unresolved_for_head)
        before = [w for i, w in unresolved_for_head if i < head_start]
        after = [w for i, w in unresolved_for_head if i >= head_end]
        category = self.taxonomy.categories[head_category]
        evidence.append(f"component {head_category} from {', '.join(c.entry.term for c in head_components)}")

        accessory_categories = {m.entry.category for m in accessory_components}
        mating = MATING_PARTS.get(head_category, frozenset())
        if accessory_categories and accessory_categories <= mating and not joined and not packaging:
            return result(
                Confidence.LOW, SUPPLIED_WITH_MATING_PARTS,
                evidence + [f"supplied with its mating part(s): {', '.join(sorted(accessory_categories))} -- "
                            f"identity {head_category} kept as tentative; not used by any rule until approved"],
                terms=terms, tentative=head_category, unresolved=unresolved_words,
            )
        if accessory_components or joined or packaging:
            return result(
                Confidence.LOW, MULTI_COMPONENT,
                evidence + ["WITH / AND / KIT / SET names another component or a set"],
                terms=terms, tentative=head_category, unresolved=unresolved_words, multi=True,
            )
        if before:
            return result(
                Confidence.LOW, UNRECOGNISED_BEFORE_HEAD,
                evidence + [f"unrecognised word(s) before the component: {', '.join(before)}"],
                terms=terms, tentative=head_category, unresolved=unresolved_words,
            )
        if category.equipment and after:
            return result(
                Confidence.LOW, EQUIPMENT_UNRECOGNISED,
                evidence + [f"{head_category} is equipment; unrecognised word(s) after it may name a part of it: {', '.join(after)}"],
                terms=terms, tentative=head_category, unresolved=unresolved_words,
            )
        if after:
            return result(
                Confidence.LOW, UNRECOGNISED_AFTER_HEAD,
                evidence + [f"unrecognised word(s) after the component, which may be a noun that changes what the part is: {', '.join(after)}"],
                terms=terms, tentative=head_category, unresolved=unresolved_words,
            )

        # ---- subcategory axes
        words = [t.text if t.kind == normalise.WORD else "" for t in name]
        occurrences: list[tuple[int, int, str, str]] = []
        for phrase, axis, value in self.index.sub_terms.get(head_category, []):
            n = len(phrase)
            for i in range(len(words) - n + 1):
                if tuple(words[i : i + n]) == phrase:
                    occurrences.append((i, i + n, axis, value))
        taken: set[int] = set()
        found: dict[str, set[str]] = {}
        for start, end, axis, value in sorted(occurrences, key=lambda o: (-(o[1] - o[0]), o[0])):
            span = set(range(start, end))
            if span & taken:
                continue
            taken |= span
            found.setdefault(axis, set()).add(value)
        name_words = {w for w in words if w}
        for rule in category.implied:
            if rule.axis in found or not _occurs(words, normalise.term_words(rule.trigger)):
                continue
            if any(w in name_words for u in rule.unless for w in normalise.term_words(u)):
                continue
            found[rule.axis] = {rule.value}
            evidence.append(f"implied by inventory convention: {rule.trigger} -> {rule.axis}={rule.value}")
        resolved: dict[str, str] = {}
        conflicts: list[str] = []
        for axis_id, values in found.items():
            chosen = _most_specific(self.taxonomy.axes[axis_id], values)
            if chosen is None:
                conflicts.append(f"{axis_id}: {', '.join(sorted(values))}")
            else:
                resolved[axis_id] = chosen
        for rule in category.absorbs:
            if resolved.get(rule.axis) == rule.value and resolved.get(rule.drop_axis) == rule.drop_value:
                del resolved[rule.drop_axis]
                evidence.append(f"{rule.drop_axis}={rule.drop_value} read as describing {rule.axis}={rule.value}")
        ordered_axes = [(a, resolved[a]) for a in category.axes if a in resolved]
        subcategory = None
        if ordered_axes:
            axis_id, value = ordered_axes[0]
            subcategory = next(
                (s.name for s in category.subcategories if s.axis == axis_id and s.value == value),
                value.replace("_", " ").title(),
            )
            evidence.append(f"subcategory {subcategory} from axis {axis_id}={value}")
        for conflict in conflicts:
            evidence.append(f"axis conflict, left unresolved: {conflict}")

        if conflicts:
            confidence, why = Confidence.MEDIUM, AXIS_CONFLICT
        elif category.axes and not ordered_axes:
            confidence, why = Confidence.MEDIUM, SUBCATEGORY_UNRESOLVED
        else:
            confidence, why = Confidence.HIGH, reason
        if reason == EQUIPMENT_CONTEXT and confidence is Confidence.HIGH:
            why = EQUIPMENT_CONTEXT

        return result(
            confidence, why, evidence, category=head_category, subcategory=subcategory,
            axes=ordered_axes if confidence is Confidence.HIGH else (),
            terms=terms, unresolved=unresolved_words,
        )

    # ----------------------------------------------------------------------------------------- helpers

    def _equipment_head(
        self, name: list[normalise.Token], components: list[_Component], categories: list[str]
    ) -> str | None:
        """The one explicit equipment rule. ``PUMP KSB LCC-R O-RING``: an equipment noun first, a maker or model
        word straight after it, and exactly one other category -- that category is the part."""
        if len(categories) != 2:
            return None
        first = components[0]
        if not self.taxonomy.categories[first.category].equipment:
            return None
        other = next((c for c in components if c.category != first.category), None)
        if other is None or other.start < first.end:
            return None
        between = name[first.end : other.start]
        if not any(t.kind == normalise.WORD and t.text in self._context for t in between):
            return None
        qualifiers = self._head_qualifier_words.get(other.category, frozenset())  # HEXAGON before SCREW
        for token in between:
            if (
                token.kind == normalise.WORD
                and token.text not in self._context
                and token.text not in self._modifier
                and token.text not in qualifiers
            ):
                return None
        if any(c.category == first.category for c in components if c.start > other.start):
            return None
        return other.category


DEFAULT_CLASSIFIER = Classifier()


def classify_material(
    description: str | None, *, material_type: str | None = None, material_number: str | None = None
) -> Classification:
    """Classify one material with the default taxonomy and options."""
    return DEFAULT_CLASSIFIER.classify(description, material_type=material_type, material_number=material_number)
