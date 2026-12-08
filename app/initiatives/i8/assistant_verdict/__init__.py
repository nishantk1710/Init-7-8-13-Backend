""""What the assistant would have said" for the repair register (8-Dec-2026).

Every 80-series requisition line records a decision: send this unit out for
repair, or buy a new one. Almost none of them went through the reservation
assistant -- 0 of 2,497 repair lines on the 2-Dec-2026 export carry a session
reference, and RESB-SGTXT is empty on all 6,549 of the 543 lines even though
the field is filled on 381,281 other reservation rows. So the assistant has no
record of nearly anything, and the register cannot say "they were advised" --
only "here is what we would have advised, and whether we would have argued".

That is what this package works out: for one line, on the day it was raised,
what was on the shelf, what was already on order, what the part costs new and
what else was in flight -- and whether any of it argues with the decision.

* :mod:`.asof` -- stock and open supply as of a past day (pure; ported from
  I13's ``non_ai_suggestion``)
* :mod:`.rules` -- the candidate rules and the four outcomes (pure)
* :mod:`.sources` -- the five reads, 80-series only
* :mod:`.preview` -- judge everything and write a CSV; ``python -m`` this package

Nothing here is wired into the register yet, and that is deliberate. The rules
are proposals until the preview says how often each fires: a rule that fires on
most of the register is noise however well it reads. Run the preview, look at
the per-rule counts, then decide what reaches a screen.
"""
