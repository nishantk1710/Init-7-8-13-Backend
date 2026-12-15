"""Another environment's Reservations tab, served here (15 Dec 2026).

Non-prod's Ledger → Reservations tab shows **prod's** reservations, every
filter working on them, each row with its verdict and saving:

* :mod:`.export` -- READ-ONLY against prod: the Reservations route's own rows,
  page by page, plus the assistant savings recorded for them, to a file;
* :mod:`.rule` -- the saving rules: Non-AI (what was bought new against the
  assistant's quantity on the day) and assistant (what was needed against
  what was locked / reserved);
* :mod:`.assess` -- each row's verdict, short note, reason and working;
* :mod:`.store` -- load the file into ``i13_reservations_import`` and the
  reads the tab serves (``/utilisation-ledger?source=prod``,
  ``/reservations-import/summary``).

The structure does not depend on where the rows came from: export the same
way from any environment (non-prod included) and load it, or switch
``I13_RESERVATIONS_IMPORT_ENABLED`` off to go back to the live ledger.
"""
