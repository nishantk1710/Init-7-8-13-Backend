"""The OAR Verdict preview: prod results on non-prod's Reservations tab.

See ``app/models/i13_verdict_preview.py`` for what it is and how to take it away.

* ``rule`` -- the verdict and the saving for one row (pure).
* ``store`` -- load a prod preview CSV into the table, clear it, and the reads
  the routes serve.
* ``python -m app.initiatives.i13.verdict_preview load --file X.csv`` / ``clear``.
"""
