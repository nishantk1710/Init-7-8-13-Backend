"""Backtest, distribution and calibration reports for the OAR sizing methods (Phase 7).

Tooling the business and the team run on a non-production database; nothing here is called by the pipeline and nothing
writes to the database. Run ``python -m app.initiatives.i7.oar_report --help``. Specified in
``docs/i07_oar_sizing_methods.md`` (section 22).

* :mod:`.simulation`   -- a stock simulation under a reorder point and a max (pure).
* :mod:`.backtest`     -- fit on months 1-12 of a material's own history, simulate months 13-24, per method.
* :mod:`.distribution` -- what the latest recommendation run actually did (a read of ``i7_recommendation``).
* :mod:`.calibration`  -- suggested values for the settings still marked "needs sign-off", with the evidence.
* :mod:`.render`       -- markdown and CSV.
"""
