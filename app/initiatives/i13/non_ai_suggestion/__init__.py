""""AI on the day" for Non-AI OAR reservations (2 Dec 2026).

For every OAR reservation raised in SAP without the assistant since go-live (a
NO_PLAN exception), what the assistant WOULD have suggested on the day it was
raised: the demand-pattern rule (``demand_pattern.suggest``) on the 24 months
before that day, sized to the window up to the requirement date, less the stock
and open PO held at the start of that day. Shown beside the reserved quantity
on the Utilization Ledger, with the difference, the possible saving at the I07
MBEW price and the full working.

* :mod:`.asof` -- stock and open PO as of a past day (pure)
* :mod:`.compute` -- one line's inputs, the rule's answer, the stored row (pure)
* :mod:`.sources` -- the reads, for the lines and materials being sized only
* :mod:`.store` -- the ``i13_non_ai_suggestion`` table
* :mod:`.runner` -- the step after detection; ``python -m`` this package to backfill

Behind ``I13_NON_AI_SUGGESTION_ENABLED`` (off).
"""
