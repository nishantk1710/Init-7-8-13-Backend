"""Training, validation and storage of the LightGBM artifact that sizes OAR materials (``oar_model``, C3 of docs/i07_oar_sizing_methods.md).

Training is its own entry point (``python -m app.initiatives.i7.oar_lightgbm train``), never part of a pipeline run. A run only LOADS an
approved artifact (:func:`.repository.load_approved`) and scores with it.

* :mod:`.training`   -- rows, rolling-origin validation against SES / SBA, the per-pattern gate (pure, no database).
* :mod:`.repository` -- the corpus read, saving an artifact, loading the approved one.
"""
