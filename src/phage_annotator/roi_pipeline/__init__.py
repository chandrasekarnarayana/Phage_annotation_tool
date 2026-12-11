"""Sheet-ROI pipeline: phage counts per movie and binding kinetics (thesis Eq. 4.39) from a sheet of ROIs.

Stages (each resumable, each a module with a ``main(argv)``):

1. ``measure``  - per movie: offset subtraction, photobleaching correction, 2-D ALS background, PSF-matched spot
   detection with aperture photometry; cached as ``<work>/measure/<row>.npz``.
2. ``analyse``  - flat field, single-phage brightness (GMM), counts with uncertainty, per-image prediction figures,
   global Langmuir fits with bootstrap, s_max profile; writes ``phage_roi_predictions.csv``, ``phage_roi_results.xlsx``,
   figures and ``index.html``.
3. ``extras``   - field-of-view identity over time, within-movie persistence, super-resolution feasibility.
4. ``dynamics`` - per movie, frame by frame: spot traces and centroids, pixel temporal statistics, ICS
   autocorrelations; cached as ``<work>/dynamics/<row>.npz``.
5. ``crowding`` - crowding tests (spot overlap, pair correlation, ICS emitter number and brightness, binding rate vs
   density, depth ratio) and single-phage dynamics (persistence, landing/departure, mobility, fluctuations).
6. ``export``   - the sheet with predicted counts added, ROI coordinates and the per-movie value table.

Command line::

    python -m phage_annotator.roi_pipeline run SHEET.csv --root RAW_DIR --work WORK_DIR --out RESULTS_DIR
    python -m phage_annotator.roi_pipeline dynamics SHEET.csv --root RAW_DIR --work WORK_DIR
    python -m phage_annotator.roi_pipeline crowding SHEET.csv --work WORK_DIR --out RESULTS_DIR
    python -m phage_annotator.roi_pipeline export SHEET.csv --out RESULTS_DIR
"""

STAGES = ("measure", "analyse", "extras", "dynamics", "crowding", "export")
