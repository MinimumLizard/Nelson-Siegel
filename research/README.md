# research/

Studies behind `docs/RESEARCH.md` that are not part of the nightly run.

    python research/curve_models.py     # seven yield curves, scored out of sample (~1 min)

* `bondmath.py`: cash-flow bond maths that reproduces the PDMO's own
  quoted prices exactly (clean, settled on the quote date, semiannual).
* `curvelib.py`: Nelson-Siegel and Svensson curves, fitted to yields or as
  zero-coupon curves fitted to prices, with leave-one-out errors.
* `curve_models.py`: the comparison in section 6 of `docs/RESEARCH.md`.

Everything else in the note reruns from `python -m signals.validate`: the
lead-lag between screen and trades, the rich/cheap signal scored on executed
trades, screen-versus-executed risk, and auction pricing. All of it reads
the database read-only.
