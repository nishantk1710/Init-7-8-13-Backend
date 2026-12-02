"""The Material Category / Subcategory taxonomy, as data.

Nothing in this file decides anything: it is a declaration the engine reads. Changing a term, a category or an
axis is a reviewed change to this file plus a bump of ``TAXONOMY_VERSION`` -- ``tests`` pin the fingerprint of
this data, so an edit that forgets the bump fails the build.

STATUS: PROPOSED. Every category granularity, every subcategory axis and its enforcement below is a proposal
from the Phase 0/1 investigation. None has business approval yet (docs/i07_material_classification.md lists the
decisions). Enforcement is only ever *applied* by OAR when ``OAR_CATEGORY_GATE_ENABLED`` is on, which it is not
by default.

SHAPE
-----
* A **category** is a kind of part that is not substitutable for another category in stocking terms.
  ``terms`` are the words/phrases that name it. Equipment and its components are different categories (a pump is
  not an impeller).
* A **subcategory** is a variant of a category. It lives on an **axis** (``bearing.element``) as one **value**
  (``ball``). A subcategory ``S(name, axis, value, *terms)`` is signalled by its terms.
* An **axis** has an ``enforcement``: ``hard`` (a mismatch may block a candidate), ``soft`` (a signal, never a
  block) or ``none``. Values may have a parent: ``tapered_roller`` is a kind of ``roller``. A generic value
  (``roller``) never conflicts with one of its own kinds -- only two *different* kinds do.
* Terms are written in the canonical spelling the normaliser produces (``ADAPTER``, ``ORING``, ``HEXAGON``);
  they are normalised through the same pipeline when the index is built, so ``O-RING`` here is fine.
* Term syntax: ``"A B"`` an ordered phrase; ``"A+B"`` all of these words, in any order.

Light has TWO axes on purpose -- form (flood, panel...) and technology (LED...). They describe different
attributes, so LED and FLOODLIGHT are never rivals.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

TAXONOMY_VERSION = "v0.4-draft"
"""v0.4: threaded_rod category; screw head shape split from drive (new axis screw.drive); SET SCREW read as
hex-head by inventory convention; CAP no longer a head value; STUD BOLT is a stud; U-bolt / Huck / carriage bolt
subtypes and RAWL as an anchor term. Every axis remains PROPOSED."""
"""Bump on ANY change to this file's data or to ``lexicon.py``. See ``fingerprint()``."""

HARD = "hard"
SOFT = "soft"
NONE = "none"

PROPOSED = "proposed"
APPROVED = "approved"
"""An axis's ``status``. ``APPROVED`` is the business's decision that the axis may REJECT a candidate in OAR; it is
recorded here, in the versioned taxonomy, and nowhere else. Changing it changes ``fingerprint()``, so it also needs a
``TAXONOMY_VERSION`` bump. Configuration can only SELECT among approved axes; it can never approve one."""


@dataclass(frozen=True)
class Axis:
    id: str
    label: str
    enforcement: str
    values: tuple[tuple[str, str | None], ...]
    """``(value, parent_value_or_None)``."""
    status: str = PROPOSED

    def parent_of(self, value: str) -> str | None:
        return dict(self.values).get(value)

    def family(self, value: str) -> str:
        """The root of ``value``'s chain: ``tapered_roller`` -> ``roller``; ``ball`` -> ``ball``."""
        parents = dict(self.values)
        seen = {value}
        while parents.get(value) is not None:
            value = parents[value]
            if value in seen:
                break
            seen.add(value)
        return value

    def is_specific(self, value: str) -> bool:
        """A value with no children of its own. ``roller`` (parent of ``tapered_roller``) is generic."""
        return not any(parent == value for _, parent in self.values)


@dataclass(frozen=True)
class Subcategory:
    name: str
    axis: str
    value: str
    terms: tuple[str, ...]


@dataclass(frozen=True)
class Implied:
    """An axis value a phrase implies by INVENTORY CONVENTION rather than states.

    Applied only when the description states no value on that axis itself and contains none of ``unless``.
    Recorded in the classification's evidence as implied, so it is never mistaken for a stated fact.
    """

    trigger: str
    axis: str
    value: str
    unless: tuple[str, ...] = ()


@dataclass(frozen=True)
class Absorbs:
    """When ``axis=value`` is found, a ``drop_axis=drop_value`` found in the same description describes it, not the
    part: in ``SCREW,SOCKET HEAD,HEX`` and ``CAP SCREW HEX ALLEN`` the HEX is the hexagon SOCKET, not a hex head.
    The dropped value is recorded in the evidence."""

    axis: str
    value: str
    drop_axis: str
    drop_value: str


@dataclass(frozen=True)
class Category:
    key: str
    name: str
    family: str
    terms: tuple[str, ...]
    subcategories: tuple[Subcategory, ...] = ()
    axes: tuple[str, ...] = ()
    """Axes that apply to this category; the first is the *primary* axis (it names the subcategory)."""
    equipment: bool = False
    """Whole equipment: it can be named as the machine in front of its own part (``PUMP KSB ... O-RING``)."""
    weak_terms: tuple[str, ...] = ()
    """Terms that are only a component when nothing else is: ``ROLLER`` in ``BEARING ROLLER`` is a qualifier."""
    qualifiers: tuple[str, ...] = ()
    """Words that are known next to THIS category's head but carry no axis value (``CAP`` in ``CAP SCREW``). Known
    for this head only: ``BEARING CAP`` still has an unrecognised noun."""
    implied: tuple[Implied, ...] = ()
    absorbs: tuple[Absorbs, ...] = ()


def _a(id: str, label: str, enforcement: str, *values: str | tuple[str, str]) -> Axis:
    return Axis(
        id=id,
        label=label,
        enforcement=enforcement,
        values=tuple((v, None) if isinstance(v, str) else (v[0], v[1]) for v in values),
    )


def _s(name: str, axis: str, value: str, *terms: str) -> Subcategory:
    return Subcategory(name, axis, value, tuple(terms))


def _c(
    key: str,
    name: str,
    family: str,
    *terms: str,
    subs: tuple[Subcategory, ...] = (),
    axes: tuple[str, ...] = (),
    equipment: bool = False,
    weak: tuple[str, ...] = (),
    qualifiers: tuple[str, ...] = (),
    implied: tuple[Implied, ...] = (),
    absorbs: tuple[Absorbs, ...] = (),
) -> Category:
    return Category(key, name, family, tuple(terms), subs, axes, equipment, weak, qualifiers, implied, absorbs)


# ------------------------------------------------------------------------------------------------- axes

AXES: tuple[Axis, ...] = (
    _a("bearing.element", "Bearing element", HARD, "ball", "roller", ("cylindrical_roller", "roller"),
       ("tapered_roller", "roller"), ("spherical_roller", "roller"), "needle", "thrust", "plain"),
    _a("valve.type", "Valve type", HARD, "ball", "butterfly", "check", "gate", "knife_gate", "globe", "pinch",
       "relief", "directional", "float", "dart"),
    _a("valve.actuation", "Valve actuation", SOFT, "solenoid", "pneumatic", "manual"),
    _a("nut.shape", "Nut shape", HARD, "hexagon", "square", "wing"),
    _a("nut.locking", "Nut locking", SOFT, "lock"),
    # Head SHAPE and DRIVE are separate facts: CAP SCREW CSK ... SOCKET HEAD is countersunk AND socket-driven.
    # Until v0.4 "socket" was a value of screw.head, so that description was an axis conflict. Both stay PROPOSED.
    _a("screw.head", "Screw head shape", HARD, "hexagon", "countersunk", "cheese", "pan", "button", "headless"),
    _a("screw.drive", "Screw drive", HARD, "socket"),
    _a("bolt.type", "Bolt type", SOFT, "hexagon", "anchor", "eye", "tee", "countersunk", "u_bolt", "huck", "carriage"),
    _a("filter.medium", "Filter medium", HARD, "air", "oil", "fuel", "hydraulic", "water"),
    _a("filter.form", "Filter form", SOFT, "element", "cartridge", "spin_on", "breather"),
    _a("seal.type", "Seal type", SOFT, "oil", "mechanical", "lip", "dust"),
    _a("pump.type", "Pump type", HARD, "slurry", "hydraulic", "dosing", "gear", "submersible", "vacuum"),
    _a("hose.application", "Hose application", SOFT, "hydraulic", "air", "suction", "water"),
    _a("nipple.type", "Nipple type", HARD, "grease", "pipe"),
    _a("fitting.type", "Fitting type", SOFT, "adapter", "reducer", "tee", "union", "lateral", "stub_end"),
    _a("breaker.type", "Circuit breaker type", HARD, "miniature", "moulded_case", "earth_leakage"),
    _a("switch.function", "Switch function", HARD, "pressure", "limit", "level", "float", "isolator", "pushbutton"),
    _a("sensor.measurand", "Sensor measurand", HARD, "proximity", "pressure", "temperature", "level", "speed"),
    _a("belt.profile", "Belt profile", HARD, "v_belt", "timing", "conveyor"),
    _a("light.form", "Lamp form", HARD, "flood", "panel", "strip", "bulkhead", "highbay"),
    _a("light.technology", "Lamp technology", SOFT, "led", "fluorescent", "incandescent"),
    _a("drill_bit.type", "Drill bit type", HARD, "twist", "masonry", "rock"),
    _a("gauge.type", "Gauge type", SOFT, "pressure", "temperature", "level"),
    _a("tool.type", "Tool type", SOFT, "wrench", "hammer", "plier", "chisel", "punch"),
    _a("steel_section.shape", "Section shape", HARD, "angle", "flat", "round", "channel", "beam"),
    _a("motor.type", "Motor type", SOFT, "geared"),
    _a("bushing.type", "Bushing type", SOFT, "taper_lock"),
    _a("cable.use", "Cable use", SOFT, "welding", "control", "power"),
)

# ------------------------------------------------------------------------------------------- categories

CATEGORIES: tuple[Category, ...] = (
    # --- Bearings and drive
    _c("bearing", "Bearing", "Bearings and drive", "BEARING", axes=("bearing.element",), weak=(), subs=(
        _s("Ball Bearing", "bearing.element", "ball", "BALL", "BALL+BEARING"),
        _s("Roller Bearing", "bearing.element", "roller", "ROLLER"),
        _s("Cylindrical Roller Bearing", "bearing.element", "cylindrical_roller", "CYLINDRICAL", "CYLINDRICAL+ROLLER"),
        _s("Tapered Roller Bearing", "bearing.element", "tapered_roller", "TAPERED", "TAPER+ROLLER"),
        _s("Spherical Roller Bearing", "bearing.element", "spherical_roller", "SPHERICAL+ROLLER", "SELF+ALIGNING"),
        _s("Needle Bearing", "bearing.element", "needle", "NEEDLE"),
        _s("Thrust Bearing", "bearing.element", "thrust", "THRUST"),
        _s("Plain Bearing", "bearing.element", "plain", "PLAIN", "SPHERICAL+PLAIN"),
    )),
    _c("bearing_housing", "Bearing Housing", "Bearings and drive", "BEARING HOUSING", "HOUSING BEARING",
       "PLUMMER BLOCK", "PILLOW BLOCK"),
    _c("adapter_sleeve", "Adapter Sleeve", "Bearings and drive", "ADAPTER SLEEVE", "WITHDRAWAL SLEEVE"),
    _c("bushing", "Bushing", "Bearings and drive", "BUSHING", "THROATBUSH", axes=("bushing.type",), subs=(
        _s("Taper-Lock Bushing", "bushing.type", "taper_lock", "TAPER LOCK", "TAPERLOCK"),
    )),
    _c("clutch", "Clutch", "Bearings and drive", "CLUTCH"),
    _c("hub", "Hub", "Bearings and drive", "HUB"),
    _c("spring", "Spring", "Bearings and drive", "SPRING", weak=("SPRING",)),
    _c("shaft", "Shaft", "Bearings and drive", "SHAFT", "DRIVESHAFT", "AXLE", "SPINDLE"),
    _c("gear", "Gear", "Bearings and drive", "GEAR", "PINION"),
    _c("gearbox", "Gearbox", "Bearings and drive", "GEARBOX", equipment=True),
    _c("coupling", "Coupling", "Bearings and drive", "COUPLING"),
    _c("pulley", "Pulley", "Bearings and drive", "PULLEY"),
    _c("belt", "Belt", "Bearings and drive", "BELT", "VBELT", axes=("belt.profile",), subs=(
        _s("V-Belt", "belt.profile", "v_belt", "VBELT"),
        _s("Timing Belt", "belt.profile", "timing", "TIMING"),
        _s("Conveyor Belt", "belt.profile", "conveyor", "CONVEYOR BELT"),
    )),
    _c("chain", "Chain", "Bearings and drive", "CHAIN"),
    _c("sprocket", "Sprocket", "Bearings and drive", "SPROCKET"),
    _c("idler", "Idler", "Bearings and drive", "IDLER"),
    _c("roller", "Roller", "Bearings and drive", "ROLLER", weak=("ROLLER",)),
    # --- Fasteners (bolt, screw, stud, nut, washer, pin are NOT grouped)
    _c("bolt", "Bolt", "Fasteners", "BOLT", "UBOLT", axes=("bolt.type",), subs=(
        _s("Hex Bolt", "bolt.type", "hexagon", "HEXAGON"),
        _s("Anchor Bolt", "bolt.type", "anchor", "ANCHOR", "RAWL"),
        _s("Eye Bolt", "bolt.type", "eye", "EYE"),
        _s("T-Head Bolt", "bolt.type", "tee", "T-HEAD"),
        _s("Countersunk Bolt", "bolt.type", "countersunk", "COUNTERSUNK"),
        _s("U-Bolt", "bolt.type", "u_bolt", "UBOLT"),
        _s("Huck Bolt", "bolt.type", "huck", "HUCK"),
        _s("Carriage Bolt", "bolt.type", "carriage", "CARRIAGE"),
    )),
    # SET SCREW is a screw word, not a head: in this inventory 209 of 267 set screws say HEX and 5 say socket,
    # grub or Allen, so an unqualified SET SCREW is read as hex-head (``implied`` below), never as a grub screw.
    # CAP names neither a head shape nor a drive (both CAPSCREW HEXAGON and CAP SCREW ... SOCKET HEAD exist).
    _c("screw", "Screw", "Fasteners", "SCREW", "CAPSCREW", "SET SCREW", axes=("screw.head", "screw.drive"),
       qualifiers=("CAP", "MACHINE"),
       implied=(Implied("SET SCREW", "screw.head", "hexagon", unless=("SOCKET", "GRUB", "ALLEN")),),
       # all 24 production screws that name both a socket drive and HEX are socket screws (SOCKET HEAD,HEX;
       # CAP SCREW HEX ALLEN): the HEX is the socket's shape
       absorbs=(Absorbs("screw.drive", "socket", "screw.head", "hexagon"),),
       subs=(
        _s("Hex Head Screw", "screw.head", "hexagon", "HEXAGON"),
        _s("Countersunk Screw", "screw.head", "countersunk", "COUNTERSUNK", "CSK"),
        _s("Cheese Head Screw", "screw.head", "cheese", "CHEESE"),
        _s("Pan Head Screw", "screw.head", "pan", "PAN"),
        _s("Button Head Screw", "screw.head", "button", "BUTTON HEAD"),
        _s("Grub Screw", "screw.head", "headless", "GRUB"),
        _s("Socket Drive Screw", "screw.drive", "socket", "SOCKET HEAD", "HEXAGON SOCKET", "ALLEN"),
    )),
    # Not a screw and not a bolt: SCREW FULL THREADED ROD M30 X 1000MM is a 1 m threaded rod (the lexicon rewrites
    # that SAP wording to THREADED ROD). ROD alone is never this category.
    _c("threaded_rod", "Threaded Rod", "Fasteners", "THREADED ROD"),
    _c("nut", "Nut", "Fasteners", "NUT", "LOCKNUT", axes=("nut.shape", "nut.locking"), subs=(
        _s("Hex Nut", "nut.shape", "hexagon", "HEXAGON"),
        _s("Square Nut", "nut.shape", "square", "SQUARE"),
        _s("Wing Nut", "nut.shape", "wing", "WING"),
        _s("Lock Nut", "nut.locking", "lock", "LOCK", "LOCKNUT", "NYLOC"),
    )),
    _c("washer", "Washer", "Fasteners", "WASHER"),
    _c("stud", "Stud", "Fasteners", "STUD", "STUD BOLT"),
    _c("pin", "Pin", "Fasteners", "PIN", "DOWEL"),
    _c("circlip", "Circlip", "Fasteners", "CIRCLIP", "SNAP RING", "RETAINING RING"),
    _c("clamp", "Clamp", "Fasteners", "CLAMP"),
    # --- Sealing
    _c("seal", "Seal", "Sealing", "SEAL", axes=("seal.type",), subs=(
        _s("Oil Seal", "seal.type", "oil", "OIL SEAL"),
        _s("Mechanical Seal", "seal.type", "mechanical", "MECHANICAL SEAL"),
        _s("Lip Seal", "seal.type", "lip", "LIP SEAL"),
        _s("Dust Seal", "seal.type", "dust", "DUST SEAL"),
    )),
    _c("oring", "O-Ring", "Sealing", "ORING"),
    _c("gasket", "Gasket", "Sealing", "GASKET"),
    _c("packing", "Packing", "Sealing", "PACKING", "GLAND PACKING"),
    _c("seal_kit", "Seal Kit", "Sealing", "SEAL KIT", "SEALING KIT"),
    # --- Fluid handling
    _c("valve", "Valve", "Fluid handling", "VALVE", axes=("valve.type", "valve.actuation"), subs=(
        _s("Ball Valve", "valve.type", "ball", "BALL VALVE", "BALL+VALVE"),
        _s("Butterfly Valve", "valve.type", "butterfly", "BUTTERFLY"),
        _s("Check Valve", "valve.type", "check", "CHECK", "NON-RETURN", "NRV"),
        _s("Knife Gate Valve", "valve.type", "knife_gate", "KNIFE GATE", "KNIFE"),
        _s("Gate Valve", "valve.type", "gate", "GATE"),
        _s("Globe Valve", "valve.type", "globe", "GLOBE"),
        _s("Pinch Valve", "valve.type", "pinch", "PINCH"),
        _s("Relief Valve", "valve.type", "relief", "RELIEF"),
        _s("Directional Valve", "valve.type", "directional", "DIRECTIONAL"),
        _s("Float Valve", "valve.type", "float", "FLOAT"),
        _s("Dart Valve", "valve.type", "dart", "DART"),
        _s("Solenoid Valve", "valve.actuation", "solenoid", "SOLENOID", "SOLENOID VALVE", "VALVE SOLENOID"),
    )),
    _c("pump", "Pump", "Fluid handling", "PUMP", axes=("pump.type",), equipment=True, subs=(
        _s("Slurry Pump", "pump.type", "slurry", "SLURRY"),
        _s("Hydraulic Pump", "pump.type", "hydraulic", "HYDRAULIC PUMP"),
        _s("Dosing Pump", "pump.type", "dosing", "DOSING"),
        _s("Gear Pump", "pump.type", "gear", "GEAR PUMP"),
        _s("Submersible Pump", "pump.type", "submersible", "SUBMERSIBLE"),
        _s("Vacuum Pump", "pump.type", "vacuum", "VACUUM"),
    )),
    _c("impeller", "Impeller", "Fluid handling", "IMPELLER"),
    _c("casing", "Casing", "Fluid handling", "CASING"),
    _c("pipe", "Pipe", "Fluid handling", "PIPE"),
    _c("tube", "Tube", "Fluid handling", "TUBE", "TUBING"),
    _c("hose", "Hose", "Fluid handling", "HOSE", axes=("hose.application",), subs=(
        _s("Hydraulic Hose", "hose.application", "hydraulic", "HYDRAULIC"),
        _s("Air Hose", "hose.application", "air", "AIR"),
        _s("Suction Hose", "hose.application", "suction", "SUCTION"),
        _s("Water Hose", "hose.application", "water", "WATER"),
    )),
    _c("fitting", "Fitting", "Fluid handling", "FITTING", "ADAPTER PIPELINE", "PIPELINE ADAPTER", "PIPE ADAPTER",
       "REDUCER", "TEE", "UNION", "LATERAL", "STUB END", "T-PIECE", axes=("fitting.type",), subs=(
        _s("Adapter", "fitting.type", "adapter", "ADAPTER PIPELINE", "PIPELINE ADAPTER", "PIPE ADAPTER"),
        _s("Reducer", "fitting.type", "reducer", "REDUCER"),
        _s("Tee", "fitting.type", "tee", "TEE", "T-PIECE"),
        _s("Union", "fitting.type", "union", "UNION"),
        _s("Lateral", "fitting.type", "lateral", "LATERAL"),
        _s("Stub End", "fitting.type", "stub_end", "STUB END"),
    )),
    _c("elbow", "Elbow", "Fluid handling", "ELBOW", "BEND", "PIPE ELBOW"),
    _c("flange", "Flange", "Fluid handling", "FLANGE"),
    _c("nipple", "Nipple", "Fluid handling", "NIPPLE", axes=("nipple.type",), subs=(
        _s("Grease Nipple", "nipple.type", "grease", "GREASE NIPPLE", "NIPPLE GREASE"),
        _s("Pipe Nipple", "nipple.type", "pipe", "PIPE NIPPLE", "NIPPLE PIPE"),
    )),
    _c("nozzle", "Nozzle", "Fluid handling", "NOZZLE"),
    _c("strainer", "Strainer", "Fluid handling", "STRAINER"),
    _c("accumulator", "Accumulator", "Fluid handling", "ACCUMULATOR"),
    _c("cylinder", "Cylinder", "Fluid handling", "CYLINDER"),
    _c("piston", "Piston", "Fluid handling", "PISTON"),
    _c("actuator", "Actuator", "Fluid handling", "ACTUATOR"),
    _c("compressor", "Compressor", "Fluid handling", "COMPRESSOR", equipment=True),
    _c("engine", "Engine", "Fluid handling", "ENGINE", equipment=True),
    _c("fan", "Fan", "Fluid handling", "FAN", "BLOWER"),
    _c("cooler", "Cooler", "Fluid handling", "COOLER", "RADIATOR"),
    # --- Filtration
    _c("filter", "Filter", "Filtration", "FILTER", "BREATHER", axes=("filter.medium", "filter.form"), subs=(
        _s("Air Filter", "filter.medium", "air", "AIR"),
        _s("Oil Filter", "filter.medium", "oil", "OIL"),
        _s("Fuel Filter", "filter.medium", "fuel", "FUEL"),
        _s("Hydraulic Filter", "filter.medium", "hydraulic", "HYDRAULIC"),
        _s("Water Filter", "filter.medium", "water", "WATER"),
        _s("Filter Element", "filter.form", "element", "ELEMENT"),
        _s("Breather Filter", "filter.form", "breather", "BREATHER"),
    )),
    _c("filter_cloth", "Filter Cloth", "Filtration", "FILTER CLOTH"),
    # --- Wear and structure
    _c("liner", "Liner", "Wear and structure", "LINER", "LINING", "BACKLINER"),
    _c("plate", "Plate", "Wear and structure", "PLATE"),
    _c("wear_plate", "Wear Plate", "Wear and structure", "WEAR PLATE", "WEARPLATE"),
    _c("bracket", "Bracket", "Wear and structure", "BRACKET"),
    _c("cover", "Cover", "Wear and structure", "COVER", "COVER PLATE", "PLATE COVER", "LID"),
    _c("housing", "Housing", "Wear and structure", "HOUSING"),
    _c("sleeve", "Sleeve", "Wear and structure", "SLEEVE", "SHAFT SLEEVE", "SLEEVE SHAFT"),
    _c("spacer", "Spacer", "Wear and structure", "SPACER"),
    _c("shim", "Shim", "Wear and structure", "SHIM"),
    _c("support", "Support", "Wear and structure", "SUPPORT"),
    _c("guard", "Guard", "Wear and structure", "GUARD"),
    _c("frame", "Frame", "Wear and structure", "FRAME"),
    _c("hinge", "Hinge", "Wear and structure", "HINGE"),
    _c("handle", "Handle", "Wear and structure", "HANDLE"),
    _c("steel_section", "Steel Section", "Wear and structure", "ANGLE IRON", "ANGLE STEEL", "FLAT BAR", "BAR FLAT",
       "ROUND BAR", "CHANNEL IRON", "BEAM UNIVERSAL", "UNIVERSAL BEAM", axes=("steel_section.shape",), subs=(
        _s("Angle", "steel_section.shape", "angle", "ANGLE IRON", "ANGLE STEEL"),
        _s("Flat Bar", "steel_section.shape", "flat", "FLAT BAR", "BAR FLAT"),
        _s("Round Bar", "steel_section.shape", "round", "ROUND BAR"),
        _s("Channel", "steel_section.shape", "channel", "CHANNEL IRON"),
        _s("Beam", "steel_section.shape", "beam", "BEAM UNIVERSAL", "UNIVERSAL BEAM"),
    )),
    # --- Electrical
    _c("cable", "Cable", "Electrical", "CABLE", axes=("cable.use",), subs=(
        _s("Welding Cable", "cable.use", "welding", "WELDING"),
        _s("Control Cable", "cable.use", "control", "CONTROL"),
        _s("Power Cable", "cable.use", "power", "POWER"),
    )),
    _c("harness", "Harness", "Electrical", "HARNESS", "WIRING", "PREWIRED+CABLE", "PREWIRED+PLUG+CABLE",
       "CABLE ASSEMBLY", "ASSEMBLY CABLE"),
    _c("connector", "Connector", "Electrical", "CONNECTOR"),
    _c("gland", "Gland", "Electrical", "GLAND", "CABLE GLAND"),
    _c("circuit_breaker", "Circuit Breaker", "Electrical", "CIRCUIT BREAKER", "BREAKER CIRCUIT", "BREAKER", "MCB",
       "MCCB", axes=("breaker.type",), subs=(
        _s("Miniature Circuit Breaker", "breaker.type", "miniature", "MINIATURE", "MINI", "MCB"),
        _s("Moulded Case Circuit Breaker", "breaker.type", "moulded_case", "MCCB", "MOULDED+CASE"),
        _s("Earth Leakage Breaker", "breaker.type", "earth_leakage", "EARTH+LEAKAGE", "RCD"),
    )),
    _c("fuse", "Fuse", "Electrical", "FUSE"),
    _c("relay", "Relay", "Electrical", "RELAY"),
    _c("contactor", "Contactor", "Electrical", "CONTACTOR"),
    _c("contact", "Electrical Contact", "Electrical", "CONTACT BLOCK", "AUXILIARY CONTACT", "CONTACT KIT"),
    _c("switch", "Switch", "Electrical", "SWITCH", "PUSHBUTTON", "PUSH BUTTON", "FUSE SWITCH",
       axes=("switch.function",), subs=(
        _s("Pressure Switch", "switch.function", "pressure", "PRESSURE SWITCH", "PRESSURE+SWITCH"),
        _s("Limit Switch", "switch.function", "limit", "LIMIT"),
        _s("Level Switch", "switch.function", "level", "LEVEL"),
        _s("Float Switch", "switch.function", "float", "FLOAT"),
        _s("Isolator / Fuse Switch", "switch.function", "isolator", "ISOLATOR", "FUSE SWITCH", "DISCONNECTOR"),
        _s("Push Button", "switch.function", "pushbutton", "PUSHBUTTON", "PUSH BUTTON"),
    )),
    _c("motor", "Motor", "Electrical", "MOTOR", "GEAR MOTOR", "MOTOR GEAR", equipment=True, axes=("motor.type",), subs=(
        _s("Geared Motor", "motor.type", "geared", "GEAR MOTOR", "MOTOR GEAR", "GEARED"),
    )),
    _c("transformer", "Transformer", "Electrical", "TRANSFORMER"),
    _c("inverter", "Drive / Inverter", "Electrical", "INVERTER", "VSD", "VFD", "FREQUENCY CONVERTER"),
    _c("battery", "Battery", "Electrical", "BATTERY"),
    _c("charger", "Charger", "Electrical", "CHARGER", "BATTERY CHARGER", "CHARGER BATTERY"),
    _c("starter", "Starter", "Electrical", "STARTER"),
    _c("terminal", "Terminal", "Electrical", "TERMINAL"),
    _c("light", "Light", "Electrical", "LIGHT", "LAMP", "FLOODLIGHT", "LUMINAIRE", axes=("light.form", "light.technology"), subs=(
        _s("Floodlight", "light.form", "flood", "FLOODLIGHT", "FLOOD"),
        _s("Panel Light", "light.form", "panel", "PANEL LIGHT"),
        _s("Strip Light", "light.form", "strip", "STRIPLIGHT", "STRIP LIGHT"),
        _s("Bulkhead Light", "light.form", "bulkhead", "BULKHEAD"),
        _s("High Bay Light", "light.form", "highbay", "HIGH BAY"),
        _s("LED", "light.technology", "led", "LED"),
        _s("Fluorescent", "light.technology", "fluorescent", "FLUORESCENT"),
    )),
    _c("socket_plug", "Socket / Plug", "Electrical", "SOCKET", "PLUG"),
    _c("alternator", "Alternator", "Electrical", "ALTERNATOR"),
    _c("stator", "Stator", "Electrical", "STATOR"),
    _c("ferrule", "Ferrule", "Electrical", "FERRULE"),
    _c("joystick", "Joystick", "Electrical", "JOYSTICK"),
    _c("wiper", "Wiper", "Electrical", "WIPER"),
    # --- Instrumentation
    # A proximity (inductive) switch IS a proximity sensor: the old identity vocabulary says so, and a taxonomy that
    # filed it under Switch would reject it against a proximity sensor. Pinned by the identity/taxonomy test.
    _c("sensor", "Sensor", "Instrumentation", "SENSOR", "PROBE", "TRANSDUCER", "PROXIMITY SWITCH", "INDUCTIVE SENSOR",
       axes=("sensor.measurand",), subs=(
        _s("Proximity Sensor", "sensor.measurand", "proximity", "PROXIMITY", "PROXIMITY SWITCH", "INDUCTIVE SENSOR",
           "INDUCTIVE"),
        _s("Pressure Sensor", "sensor.measurand", "pressure", "PRESSURE"),
        _s("Temperature Sensor", "sensor.measurand", "temperature", "TEMPERATURE"),
        _s("Level Sensor", "sensor.measurand", "level", "LEVEL"),
        _s("Speed Sensor", "sensor.measurand", "speed", "SPEED"),
    )),
    _c("gauge", "Gauge", "Instrumentation", "GAUGE", "THERMOMETER", axes=("gauge.type",), subs=(
        _s("Pressure Gauge", "gauge.type", "pressure", "PRESSURE GAUGE", "PRESSURE+GAUGE"),
        _s("Thermometer", "gauge.type", "temperature", "THERMOMETER", "TEMPERATURE"),
        _s("Level Gauge", "gauge.type", "level", "LEVEL"),
    )),
    _c("transmitter", "Transmitter", "Instrumentation", "TRANSMITTER"),
    _c("flowmeter", "Flowmeter", "Instrumentation", "FLOWMETER", "FLOW METER"),
    _c("controller", "Controller", "Instrumentation", "CONTROLLER"),
    _c("plc", "PLC", "Instrumentation", "PLC"),
    _c("card_module", "Card / Module", "Instrumentation", "CARD", "MODULE"),
    # --- Tools and consumables
    _c("drill_bit", "Drill Bit", "Tools and consumables", "DRILL BIT", "TWIST DRILL", "BUTTON BIT",
       axes=("drill_bit.type",), subs=(
        _s("Twist Drill Bit", "drill_bit.type", "twist", "TWIST"),
        _s("Masonry Drill Bit", "drill_bit.type", "masonry", "MASONRY"),
        _s("Rock Drill Bit", "drill_bit.type", "rock", "ROCK", "BUTTON"),
    )),
    _c("abrasive_wheel", "Abrasive Wheel", "Tools and consumables", "ABRASIVE WHEEL", "WHEEL ABRASIVE",
       "GRINDING WHEEL"),
    _c("tool", "Tool", "Tools and consumables", "WRENCH", "SPANNER", "HAMMER", "PLIER", "CHISEL", "ANGLE GRINDER",
       "SOCKET WRENCH", "SOCKET SET",
       axes=("tool.type",), subs=(
        _s("Wrench", "tool.type", "wrench", "WRENCH", "SPANNER"),
        _s("Hammer", "tool.type", "hammer", "HAMMER"),
        _s("Plier", "tool.type", "plier", "PLIER"),
        _s("Chisel", "tool.type", "chisel", "CHISEL"),
    )),
    _c("reagent", "Reagent / Chemical", "Tools and consumables", "REAGENT", "CHEMICAL", "FLOCCULANT"),
    _c("lubricant", "Lubricant", "Tools and consumables", "GREASE", "LUBRICANT"),
    _c("sign", "Sign / Sticker", "Tools and consumables", "SIGN", "STICKER", "DECAL", "LABEL"),
    _c("tyre", "Tyre", "Tools and consumables", "TYRE", "TIRE"),
)


# ------------------------------------------------------------------------------------------- the index

@dataclass(frozen=True)
class Taxonomy:
    version: str
    categories: dict[str, Category]
    axes: dict[str, Axis]
    families: tuple[str, ...] = field(default_factory=tuple)

    def category(self, key: str) -> Category | None:
        return self.categories.get(key)

    def hard_axes(self) -> frozenset[str]:
        """Every axis PROPOSED as exclusive (``enforcement == 'hard'``), approved or not."""
        return frozenset(a.id for a in self.axes.values() if a.enforcement == HARD)

    def approved_hard_axes(self) -> frozenset[str]:
        """The axes that may actually reject a candidate: exclusive (``hard``) AND ``status == 'approved'``."""
        return frozenset(a.id for a in self.axes.values() if a.enforcement == HARD and a.status == APPROVED)


def _validate(categories: tuple[Category, ...], axes: tuple[Axis, ...]) -> None:
    by_axis = {a.id: a for a in axes}
    if len(by_axis) != len(axes):
        raise ValueError("duplicate axis id")
    keys = [c.key for c in categories]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate category key")
    for axis in axes:
        if axis.status not in (PROPOSED, APPROVED):
            raise ValueError(f"axis {axis.id}: status must be {PROPOSED!r} or {APPROVED!r}, not {axis.status!r}")
        values = [v for v, _ in axis.values]
        if len(set(values)) != len(values):
            raise ValueError(f"axis {axis.id}: duplicate value")
        for _, parent in axis.values:
            if parent is not None and parent not in values:
                raise ValueError(f"axis {axis.id}: unknown parent {parent!r}")
    for category in categories:
        for axis_id in category.axes:
            if axis_id not in by_axis:
                raise ValueError(f"category {category.key}: unknown axis {axis_id!r}")
        for sub in category.subcategories:
            axis = by_axis.get(sub.axis)
            if axis is None or sub.axis not in category.axes:
                raise ValueError(f"category {category.key}: subcategory {sub.name!r} uses axis {sub.axis!r} it does not declare")
            if sub.value not in [v for v, _ in axis.values]:
                raise ValueError(f"category {category.key}: subcategory {sub.name!r} has unknown value {sub.value!r}")
        for rule in category.implied:
            axis = by_axis.get(rule.axis)
            if axis is None or rule.axis not in category.axes:
                raise ValueError(f"category {category.key}: implied value uses axis {rule.axis!r} it does not declare")
            if rule.value not in [v for v, _ in axis.values]:
                raise ValueError(f"category {category.key}: implied value {rule.value!r} unknown on {rule.axis}")
            if rule.trigger not in category.terms:
                raise ValueError(f"category {category.key}: implied trigger {rule.trigger!r} is not one of its terms")
        for rule in category.absorbs:
            for axis_id, value in ((rule.axis, rule.value), (rule.drop_axis, rule.drop_value)):
                axis = by_axis.get(axis_id)
                if axis is None or axis_id not in category.axes or value not in [v for v, _ in axis.values]:
                    raise ValueError(f"category {category.key}: absorbs rule names {axis_id}={value} it does not declare")


def build_taxonomy() -> Taxonomy:
    _validate(CATEGORIES, AXES)
    families: list[str] = []
    for c in CATEGORIES:
        if c.family not in families:
            families.append(c.family)
    return Taxonomy(
        version=TAXONOMY_VERSION,
        categories={c.key: c for c in CATEGORIES},
        axes={a.id: a for a in AXES},
        families=tuple(families),
    )


def fingerprint() -> str:
    """A stable hash of the taxonomy data. A test pins it, so editing this file without bumping
    ``TAXONOMY_VERSION`` (and the pinned value) fails the build."""
    h = hashlib.sha256()
    h.update(repr(AXES).encode())
    h.update(repr(CATEGORIES).encode())
    return h.hexdigest()[:16]


TAXONOMY = build_taxonomy()
