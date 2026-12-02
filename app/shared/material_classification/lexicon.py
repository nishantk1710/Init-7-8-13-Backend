"""Word lists the classifier reads: synonyms, known misspellings, and the words that are NOT components.

Everything here is data. Like ``taxonomy.py`` it is PROVISIONAL until the taxonomy owner has reviewed it, and a
change to it is a change to the classifier: bump ``taxonomy.TAXONOMY_VERSION`` (a test pins the fingerprint).

The lists were seeded from the real production descriptions of plants 1300 and 1500. They are deliberately
conservative: a word is listed only when what it means is clear. A word that is not listed here, not in the
taxonomy and not a code is an UNRECOGNISED content word, and an unrecognised word next to the component lowers
the classification confidence -- so a gap in this file costs coverage, never correctness.

FUZZY MATCHING IS NOT USED. Misspellings are an explicit table of ones actually seen, each mapped to the word it
is; ``BRG`` is NOT expanded to BEARING because that abbreviation has not been confirmed with the business.
"""

from __future__ import annotations

import re

# --------------------------------------------------------------------------------- phrase synonyms
# Applied to the upper-cased text BEFORE tokenising, in order. (pattern, replacement)

_ROD_QUALIFIER = r"(?:HT|HIGH\s+TENSILE|E\.?\s?GALV\.?|GALV\.?|GALVANI[SZ]ED|S/S|SS|STAINLESS(?:\s+STEEL)?|BLACK)"

PHRASE_SYNONYMS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(p), r)
    for p, r in (
        # F/ and P/ in front of a thread word abbreviate FULL / PART thread (``SCREW,HEX HEAD(F/THREAD)``,
        # ``SCREW,HEX HEAD P/THREAD``). Anywhere else ``F/`` keeps meaning FOR (``STUD F/PLATE PUMP WARMAN``).
        # Seen in production: F/THREAD, F/THREADED, P/THREAD.
        (r"\bF/\s*(?=THR(?:EAD(?:ED|S)?)?\b)", "FULL "),
        (r"\bP/\s*(?=THR(?:EAD(?:ED|S)?)?\b)", "PART "),
        # SAP names a threaded rod "SCREW ... THREADED ... ROD": SCREW FULL THREADED ROD M30 X 1000MM,
        # SCREW FULL THREADED HT ROD M39, SCREW FULL THREADED E.GALV ROD M10, SCREW F/THREADED HT ROD M10 X 1000MM.
        # The whole phrase is ONE component, a threaded rod; its qualifiers are kept, after it. ROD on its own is
        # never rewritten: production uses it for grinding rods, welding rods, tie rods, piston rods and rod mills.
        (rf"\bSCREWS?[\s,]+(FULL[\s\-]+|FULLY[\s\-]+)?(?:THREADED|THREAD|THR\.?)\s+((?:{_ROD_QUALIFIER}\s+)*)RODS?\b",
         r"\1THREADED ROD \2"),
        (r"\bSETSCREWS?\b", "SET SCREW"),
        (r"\bU[\s\-]+BOLTS?\b", "UBOLT"),
        (r"\bO[\s\-'`’´]+RINGS?\b", "ORING"),
        (r"\bO'RINGS?\b", "ORING"),
        (r"\bORINGS?\b", "ORING"),
        (r"\bFLOOD[\s\-]+LIGHTS?\b", "FLOODLIGHT"),
        (r"\bGEAR[\s\-]+BOX(?:ES)?\b", "GEARBOX"),
        (r"\bDRIVE[\s\-]+SHAFTS?\b", "DRIVESHAFT"),
        (r"\bPRE[\s\-]+WIRED\b", "PREWIRED"),
        (r"\bV[\s\-]+BELTS?\b", "VBELT"),
        (r"\bVEE[\s\-]+BELTS?\b", "VBELT"),
        (r"\bSTUB[\s\-]+ENDS?\b", "STUB END"),
        (r"\bNON[\s\-]+RETURN\b", "NON-RETURN"),
        (r"\bT[\s\-]+HEAD\b", "T-HEAD"),
        (r"\bS/STEEL\b|\bS/STL\b", "STAINLESS STEEL"),
        (r"\bFLOW[\s\-]+METERS?\b", "FLOWMETER"),
        (r"\bPUSH[\s\-]+BUTTONS?\b", "PUSHBUTTON"),
        (r"\bLOAD[\s\-]+CELLS?\b", "LOADCELL"),
        (r"\bWEAR[\s\-]+PLATES?\b", "WEARPLATE"),
    )
)

# ----------------------------------------------------------------------------------- word synonyms
# One token to its canonical token. Applied after tokenising, before the taxonomy is consulted.

WORD_SYNONYMS: dict[str, str] = {
    "ADAPTOR": "ADAPTER",
    "ADAPTORS": "ADAPTER",
    "ASSY": "ASSEMBLY",
    "ASS'Y": "ASSEMBLY",
    "ASSEM": "ASSEMBLY",
    "ASSEMB": "ASSEMBLY",
    "HEX": "HEXAGON",
    "HEXAGONAL": "HEXAGON",
    "BUSH": "BUSHING",
    "BUSHES": "BUSHING",
    "BUSHINGS": "BUSHING",
    "STL": "STEEL",
    "PLIERS": "PLIER",
    "SPANNERS": "SPANNER",
    "CTRL": "CONTROL",
    "SUPPORTING": "SUPPORT",
    "THR": "THREAD",
    "E.GALV": "GALVANISED",
}

# Misspellings that have actually been seen in production descriptions, each with the word it is.
MISSPELLINGS: dict[str, str] = {
    "CONTACTR": "CONTACTOR",
    "PRESSUE": "PRESSURE",
    "SEPERATOR": "SEPARATOR",
    "GUAGE": "GAUGE",
    "SWITH": "SWITCH",
    "SWICH": "SWITCH",
    "LUBRCNT": "LUBRICANT",
    "SEGMNT": "SEGMENT",
    "TNSLE": "TENSILE",
    "DOUBAL": "DOUBLE",
    "LOADCEL": "LOADCELL",
}

# ------------------------------------------------------------------------------- not-component words

UNIT_WORDS = frozenset(
    "MM CM M KM KG G MG T TON TONS L LT LTR LITRE ML KW HP V KV VAC VDC AC DC A MA KA AMP AMPS BAR MPA KPA PSI "
    "RPM HZ NM MIC MICRON DEG DEGREE PCS PC EA SET PAIR ROLL BOX PACK PKT PER INCH IN FT MTR MTRS M2 M3".split()
)

STOP_WORDS = frozenset(
    "AND OR THE OF IN ON TO BY AT AS A AN IS NO NOS NR NUMBER TYPE MODEL OPT OPTION ITEM CODE SIZE REF ONLY "
    "ALL NEW GENUINE ORIGINAL STD STANDARD COMPLETE UNIT SPARE SPARES PART PARTS SET KITS GENERIC ON OFF".split()
)

PACKAGING_WORDS = frozenset("KIT SET PACK PACKET".split())
"""KIT and SET are packaging: ``SEAL KIT`` is a seal kit, ``BOLT NUT WASHER KIT`` a multi-component kit.
A packaging word alone is not a component and never makes a category."""

CONDITION_WORDS = frozenset("SCRAP USED WASTE OLD DELETED OBSOLETE REPLICA RECONDITIONED REFURBISHED".split())

MODIFIER_WORDS = frozenset(
    """
    FRONT REAR LEFT RIGHT TOP BOTTOM UPPER LOWER INNER OUTER MIDDLE CENTRE CENTER SIDE END MAIN AUXILIARY
    SMALL LARGE LONG SHORT HIGH LOW MEDIUM THICK THIN WIDE NARROW DEEP HEAVY DUTY LIGHTWEIGHT SPECIAL
    HYDRAULIC PNEUMATIC ELECTRIC ELECTRICAL MECHANICAL MANUAL AUTOMATIC DIGITAL ANALOG ANALOGUE
    AIR OIL WATER FUEL GAS STEAM SLURRY DIESEL PETROL
    MALE FEMALE STRAIGHT ANGLED ROUND SQUARE FLAT TAPERED THREADED FLANGED WELDED SCREWED
    SINGLE DOUBLE TRIPLE TWIN DUAL PAIR EXTRA FULL HALF QUARTER METRIC IMPERIAL
    PLAIN SPRING LOCK LOCKING SAFETY PROTECTION PROTECTIVE
    TRUCK LOADER SPARES COMMON GENERAL
    GRADE CLASS SERIES PHASE POLE POLES WAY
    SPRAY DOSING PRESSURE LEVEL FLOW TEMPERATURE SPEED CONTROL
    ELEMENT CARBON
    ASSEMBLY MOUNTING HEAD BACK TIER NON REGRIND WEAR SERVICE RETURN CARRY BASE INPUT OUTPUT INLET OUTLET BODY
    """.split()
)

SPEC_WORDS = frozenset(
    """
    STEEL STAINLESS MILD CARBON IRON CAST BRASS BRONZE COPPER ALUMINIUM ALUMINUM ZINC GALVANISED GALVANIZED GALV
    PLASTIC RUBBER NITRILE VITON NEOPRENE POLYURETHANE PU PVC HDPE PE UPVC NYLON TEFLON PTFE CERAMIC GRAPHITE
    LEATHER FIBRE FIBER KEVLAR CHROME CHROMED PLATED PLTD ZINC-PLATED HARDENED HIGH-TENSILE TENSILE HT
    BLACK WHITE RED GREEN BLUE YELLOW ORANGE GREY GRAY BROWN SILVER GOLD CLEAR PURPLE PINK
    THK THICK LG LENGTH WIDTH DIA DIAMETER BORE OD ID WALL PITCH THREAD
    UNC UNF BSP BSPT NPT ISO DIN ASME ANSI SABS BS EN API JIS HDG BSW HRC FBE
    """.split()
)

# ----------------------------------------------------------------------------------- context words
# Machines, makers and models. They name where a part is fitted or who made it, never what the part is.
# Provisional: plant-specific lists owned by the taxonomy owner. A word missing here is merely unrecognised.

MACHINE_WORDS = frozenset(
    """
    CRUSHER MILL SAG FLOTATION CELL THICKENER CONVEYOR CRANE CYCLONE FEEDER SCREEN JAW CONE GYRATORY
    ROCKBREAKER ROCKDRILL RIG DRIFTER BOOMER BOLTEC LOADER DUMPER VEHICLE TROLLEY SCOOP
    CEMENTUNIT APRONFEEDER SAMPLER DEWATERING DRILL
    """.split()
)

MAKER_WORDS = frozenset(
    """
    KSB WARMAN KREBS METSO ANDRITZ SANDVIK SIEMENS SCHNEIDER ABB SKF FAG NSK FENNER TORO ATLAS COPCO BOSCH DEWALT
    IVECO JCB KOMATSU CAT CATERPILLAR EPIROC LAROX WEIR GEDORE BURKERT HELLA DONALDSON HAWKINS MATLEC CABLETECH
    BIMAN GATES BIBBY SENTRON SIRIUS SITOR SIMATIC SINAMICS PHOENIX HARTING EATON CHINT FLOWROX NORDBERG
    OUTOTEC FLSMIDTH SOLO POTAIN WAGNER PRESTOLITE TSURUMI HONDA KARCHER LUPROSET SEFAR TRU-TRAC KREBALLOY BOLTON
    """.split()
)

MODEL_WORDS = frozenset(
    "RAPTOR HYDROCONE CURVE BATTLEMAX MILLMAX SLURRYMAX LCC-R MKIII MK-III FLOATFORCE KREEPY KRAULY ROCKET ETANORM".split()
)

CONTEXT_WORDS = MACHINE_WORDS | MAKER_WORDS | MODEL_WORDS

CONTEXT_PHRASES: dict[str, str | None] = {
    # phrase -> the category it falls back to if NOTHING else in the description is a component
    "FILTER PRESS": None,
    "PRESS FILTER": None,
    "SAG MILL": None,
    "BALL MILL": None,
    "ROD MILL": None,
    "JAW CRUSHER": None,
    "CONE CRUSHER": None,
    "BATTERY CHARGER": "charger",
    "ROCK DRILL": None,
    "DRILL RIG": None,
}
"""A machine named as a phrase is context when another component is present (``FUSE ... BATTERY CHARGER`` is a
fuse; ``FILTER PRESS ... SPRAY NOZZLE`` is a nozzle). ``BATTERY CHARGER`` alone is a charger."""

# ------------------------------------------------------------------------------ plural protection
# Words whose trailing S is part of the word. The singulariser never touches these, nor anything in the
# taxonomy or the lists above (it consults them first), so ATLAS can never become ATLA.

KEEP_PLURAL = frozenset("ATLAS GAS BUS LENS PLUS THIS CANVAS BIAS NEXUS SIRIUS".split())
