# Feature audit: Phage Annotator (Qt app) → napari plugin

This maps every user-facing feature of the standalone Qt app (menus in
`src/phage_annotator/ui_qt/utils/ui_actions.py`, docks and panels under
`ui_qt/`, documented features in `docs/reference/features.md`) to the plugin.

Legend: **Ported**: same capability, backed by the same core code.
**napari**: provided by napari itself, so not re-implemented.
**Partial**: available in a reduced form (details given).
**Not ported**: missing from the plugin.

The plugin calls the original headless packages (`algorithms`, `analysis`,
`annotation`, `core`, `io`, `smlm`) directly, so results match the Qt app for
the same inputs.

## File menu

| Qt app | Plugin | Status |
| --- | --- | --- |
| Import > Open files… / Open folder… | Project & I/O: Open files…, Open folder… (core axis standardisation, OME axes) | Ported |
| Annotations > Load for current image… | Project & I/O: For current image… (phage CSV/JSON, `x px`/`y px` sidecar with crop offset, legacy x/y CSV, ThunderSTORM CSV in px or nm) | Ported (sidecar format fixed) |
| Annotations > Load for multiple files… | Project & I/O: For multiple files… (rows matched to open images by name) | Ported, but name matching is simpler than the app's filename-token index |
| Annotations > Load all annotations now | Project & I/O: Load all now (sidecar `*.annotations.json` / `*.csv`) | Ported |
| Project > Save / Load project… | Project & I/O: Save / Load project (same `.phageproj` schema v3; the app's `load_project` reads plugin projects) | Ported |
| Open Recent | napari File > Open Recent | napari |
| Preferences… | napari Preferences | napari |
| Drag-and-drop / File > Open | npe2 readers for `.tif/.tiff`, `.phageproj`, annotation `.csv/.json` | Ported |

## Annotate menu

| Qt app | Plugin | Status |
| --- | --- | --- |
| Click to add keypoints, label, scope (current T/Z vs all frames) | Annotate: current label, scope, Start annotating. Per-slice points go in an N-D Points layer; all-frames points go in a 2-D layer that napari broadcasts to every slice | Ported |
| Undo / Redo | Annotate: Undo/Redo, plus Ctrl+Z / Ctrl+Shift+Z in the workbench, for plugin commands (accept/reject/batch/edit/delete/snap/import) | Partial: napari's own drag/move of points is outside the plugin undo stack |
| Navigate > Jump to Frame / Z slice | Annotate: Navigate | Ported |
| Copy Display Settings… | Project & I/O: Copy display settings to all | Ported |
| Measure (Results) | ROI & Measure: Measure (mean/std/min/max/area and annotation count per ROI; current plane or all frames; CSV export) | Ported |
| Reload annotations for current image | Project & I/O: Reload current | Ported |
| ROI > Clear / Copy to all images / Save as template / Apply template | ROI & Measure | Ported (templates live for the session; Save/Load ROIs writes them to disk) |
| Annotation table, bulk metadata editor, label taxonomy | Annotate: table, Edit selected (label/status/review/confidence/uncertain/notes), taxonomy add/load/save | Ported |
| Snap to local maximum (context menu) | Annotate: Snap selected (argmax + core Gaussian fit) | Ported |
| Delete nearest annotation (context menu) | Select the point, then press Delete (napari), or use Delete selected | napari |

## Assist menu

| Qt app | Plugin | Status |
| --- | --- | --- |
| Suggest Points / Suggest Points (All Slices) | Assist: Suggest (current slice / all slices), run as background jobs with a progress bar and Cancel | Ported |
| Select Strategy | Assist: Strategy (`current_view`, `raw`, `corrected`, `mean_projection`, `max_projection`, `evidence_consensus`, `evidence_contradiction`) | Ported |
| Two-channel strategies (`channel_a_only`, `channel_b_peak_a_low`, …) | n/a | **Not ported** |
| (new) Learned detector | Assist: Detector = DINOv3 + MLP, model file, fine-tune on this image, batch count folder | New: not in the Qt GUI; the Qt app can use it via `PHAGE_SPOTNET_MODEL` |
| Load Rule Config… | n/a | **Not ported** (only feeds the channel strategies) |
| Set Threshold / Show All Predictions / Show Suggestion Overlay | Assist: Display | Ported |
| Accept Visible / Accept All Green / Accept In ROI / Reject Visible / Clear | Assist: Batch actions | Ported |
| Review queue with A / R / N / P / Shift+A | Assist: Review queue. Keys are bound on the viewer and on the suggestions layer, so they win over napari's Points shortcuts (tested) | Ported |
| Explain panel / Show Snap View | Assist: Explain (score components) and Snap view (patch) | Ported |
| Train Ranker Now / Show Calibration Visualizer | Assist: Ranker (core `LightweightSuggestionRanker`, Platt-calibrated p(accept), ECE/Brier, reliability plot, save/load JSON) | Ported |
| Warmup (Balanced A/R) | Assist: queue order "warmup (balanced A/R)", which interleaves high and low confidence | Partial: ordering only, no separate warmup panel |
| Batch Correct Offset… | Assist: Batch-correct top-N uncertain by dx/dy | Ported |
| Propagate Suggestions to Remaining T/Z… | Assist: Propagate (remaining T at current Z / remaining Z / remaining T-Z grid) | Ported |
| Start/Stop Timed Session (with/without assist) | Assist: Timed session (elapsed, added/accepted/rejected, points/min) | Ported |
| sklearn `InteractiveLearningModel` (learning actions) | n/a: the calibrated ranker is used instead | **Not ported** |

## Review menu

| Qt app | Plugin | Status |
| --- | --- | --- |
| Set Current User… | Review / Annotate: current user (stamped on new points, reviews and audit events) | Ported |
| Mark Selected: In Review / Approved / Needs Changes | Review (border colour shows review state) | Ported |
| Assign Selected… | Review | Ported |
| Queue Filter: All / My Queue / Needs Review / Blocked By QC | Review: Filter | Ported |
| Show Reviewer Analytics… | Review: analytics text and per-user table (core `reviewer_analytics`), Export audit log | Ported |
| Validate QC / Jump to Next QC Issue | Quality Control (see below) | Ported |
| Toggle Assist Context Pack | n/a | **Not ported** |

## Export menu

| Qt app | Plugin | Status |
| --- | --- | --- |
| Save annotations (CSV / JSON) | Project & I/O: Save CSV / JSON (with provenance); also napari File > Save Layer (npe2 writers) | Ported |
| Standard Formats | Project & I/O: canonical CSV, canonical JSON, COCO keypoints, evidence bundle | Ported |
| Export View… | Project & I/O: Export view (canvas or window, scale factor) | Ported |

## View menu

| Qt app | Plugin | Status |
| --- | --- | --- |
| Image Panels: Frame / Mean / STD / Modality 2 | View & Projections: Mean + STD panels, any projection (mean/std/max/min/sum/median over T or Z); a second modality is another image layer | Ported |
| Link Zoom/Pan | View: side-by-side panels (napari grid shares one camera) | Ported |
| Orthoview (XY/XZ/YZ) | View: XZ + YZ reslice layers in grid, plus 2D/3D toggle | Partial: reslices are separate layers, not a synchronised three-pane view |
| Toggle Line Profile / Line profiles (raw vs corrected) | ROI & Measure: V/H/diagonal profiles through the ROI, or user-drawn lines | Ported |
| Toggle Histogram / contrast dialogs / LUTs / gamma | napari layer controls | napari |
| SMLM Overlays (localisation points, SR image) | SMLM: separate layers (toggle visibility in the layer list) | Ported |
| Show ROI Handles | napari Shapes editing | napari |
| Playback / FPS | View: Play/Stop at FPS, Ctrl+Space | Ported |
| Panels, Layouts presets, Focus Canvas Mode, Save Layout, Panel Auto-Open & Pinning | napari dock widgets (one per panel, or the tabbed "all panels" workbench) | napari |
| Show Recorder (macro recorder) | n/a: actions are captured in the audit log, but there's no replay | **Not ported** |

## Advanced menu

| Qt app | Plugin | Status |
| --- | --- | --- |
| Threshold… | Threshold & Particles: 11 auto methods + manual, dark/bright background, smoothing, ROI-only, open/close/fill/despeckle/watershed, live preview, apply to all frames (Labels layer) | Ported |
| Analyze Particles… | Threshold & Particles: area/circularity filters, edges, holes, watershed, outlines layer, CSV, centroids → annotations | Ported |
| ROI mean + bleaching fit | ROI & Measure: ROI mean over T with exponential fit | Ported |
| ROI mean table (per file) | ROI & Measure: per-image ROI means and drop % | Ported |
| SMLM > ThunderSTORM (ROI) / Re-run Last | SMLM panel (see below) | Ported |
| SMLM > Deep-STORM (ROI) | Deep-STORM panel | Ported |
| Reset confirmations / Clear histogram cache | n/a | Not applicable |

## Help menu

| Qt app | Plugin | Status |
| --- | --- | --- |
| Keyboard Shortcuts, Command Palette, About | napari Help and keybinding preferences; panel tooltips | napari |
| Contextual Help, Logs / Diagnostics, Performance panel, Dev demo job | n/a | **Not ported** (napari has its own console and performance tools) |

## Quality control

| Qt app | Plugin | Status |
| --- | --- | --- |
| Duplicate, out-of-bounds, missing-label, density-cluster checks | QC: core `QCValidator` with editable thresholds | Ported |
| Image artefacts (illumination, photobleaching, dust, patterned, clustered signal) and Fano checks | QC: enable/disable each check; image checks sample up to 32 planes (same as the core) | Partial: numeric thresholds other than duplicate/border/density/photobleaching use core defaults |
| Issue list, click-to-jump, select affected annotations | QC: table (double-click), Next issue, issue-marker layer | Ported |
| QC report export | QC: CSV / JSON / HTML (core `QCReportExporter`) | Ported |

## SMLM, Deep-STORM, density

| Qt app | Plugin | Status |
| --- | --- | --- |
| Internal ThunderSTORM pipeline (wavelet/DoG filter, MAD threshold, Gaussian fit, post-filter, merge, histogram/Gaussian render) | SMLM: all `SmlmParams`, presets (Conservative/Balanced/Sensitive), frame range, ROI, pixel size | Ported |
| Fiji subprocess / PyImageJ backends | SMLM: backend selector, Fiji path, macro, timeout/retries, Auto-discover, Preflight | Ported (needs a local Fiji install) |
| Fiji/ThunderSTORM downloader, external plugin manifest tooling | Core CLIs (`phage-annotator-fiji-plugin-tool`, `-smlm-preflight`, `-smlm-parity`) still work | Not in the GUI |
| Reproducibility runbook | SMLM: Save runbook (params, backend config, frames, ROI, macro text) | Partial: JSON runbook, not the app's lock/resolve profile state |
| Localisation CSV and SR export | SMLM: ThunderSTORM-style CSV (nm or px), SR TIFF; localisations → annotations | Ported |
| Deep-STORM (tiled Hanning blending, window/aggregation, normalisation, device auto-select) | Deep-STORM panel | Ported |
| ONNX density (NHWC/NCHW, providers, tiling, ROI counts, TIFF/CSV export) | Density: ONNX Runtime backend | Ported (on Windows it runs in a child process, see README) |
| CNN density (PyTorch `DensityPredictor`) | Density: PyTorch backend | Ported |

## Data and infrastructure

| Qt app | Plugin | Status |
| --- | --- | --- |
| TIFF/OME-TIFF reading with axis inference | npe2 TIFF reader (core `standardize_axes`, absent T/Z axes dropped, axis labels set) | Ported |
| Image metadata (OME, Micro-Manager) | Project & I/O: Image metadata | Ported |
| Multi-modality manager, modality consensus/rename, per-modality FPS | Separate image layers in napari | **Not ported** as a modality model |
| Per-axis crop bounds | ROI restriction in each analysis | **Not ported** as a crop |
| Progressive LOD, projection/disk caches, array pools | napari rendering (multiscale/dask-aware) | napari |
| Audit log | Session audit log in the same event schema as the app (feeds reviewer analytics, evidence bundle) | Ported |

## Defects found and fixed

Fixed in the core (`src/phage_annotator`), so the Qt app benefits too:

- **Automatic thresholds were all broken** with scikit-image ≥ 0.26.
  `analysis/threshold.py` built its method table eagerly and referenced
  `threshold_moments`, `threshold_renyi_entropy`, `threshold_percentile` and
  `threshold_intermodes`, none of which exist in scikit-image. Every method,
  Otsu included, raised `AttributeError`. Methods are now resolved one at a
  time, and the four ImageJ methods are implemented on a 256-bin histogram
  (Tsai moments, Kapur–Sahoo–Wong Rényi entropy, 50 % percentile,
  Prewitt–Mendelsohn intermodes). The plugin's workaround is removed.
- **The lab's own annotation files could not be loaded.** The sidecar CSVs
  next to the raw movies (`,x px,y px`) failed with "Missing columns". They
  are also in the coordinates of a centred crop (usually 600 × 600 px of a
  1200 × 1200 movie), so even a naive x/y import would put every point
  300 px off. They are now a recognised format (`xy_px`). The crop offset is
  estimated from the image by cross-correlating the clicks with spot evidence,
  then validated (the clicks must land on spots and fit inside the implied
  centred crop). Placeholder clicks such as `(1, 0)` are dropped. This works
  in the Qt app, the plugin's Project panel and napari's File > Open.
- **"Mean projection" suggestions copied the whole movie once per
  candidate.** `_extract_stack_features` recomputed `nanmean(stack.astype(float64))`
  for every candidate, about 230 MB per candidate on a 20 × 1200 × 1200 movie,
  and ran out of memory on real data. The projection and its spread are now
  computed once per stack.
- **Static spots were accepted as single-frame points.** Suggestions computed
  on the movie (mean projection or learned model) describe phages present in
  every frame, but accepting one created a point on the current frame only,
  so per-frame counts were wrong. They are now accepted as all-frames points
  (option "Accept movie-level suggestions as all-frames points", on by
  default; undo covers it).

Still open:

- On Windows with PyQt5, importing `onnxruntime` after Qt has loaded its DLLs
  can crash the process (PyQt5 ships an older `msvcp140.dll`). The plugin runs
  ONNX in a child process. The Qt app's ONNX panel and the core test suite
  (when collected in one process) are still exposed.
- `peak_detection_model.py` and `suggestion_model.py` both define a
  `LocalPeakSuggestionModel`; the app uses the latter. The duplicate should be
  removed.

## Learned spot picker (new)

The rule-based picker (`LocalPeakSuggestionModel`: local maxima plus
hand-tuned scoring, spatial penalties and score-drop cut-offs) is now joined
by a learned detector, `phage_annotator.spotnet`:

1. **Proposals:** a difference-of-Gaussians detector with a permissive
   threshold (high recall).
2. **Features:** frozen **DINOv3** ViT-S/16 (`timm`,
   `vit_small_patch16_dinov3.lvd1689m`) run on the 4× upsampled movie mean in
   tiles, giving a 384-d feature every 4 px, bilinearly sampled at each
   proposal. The DINO features are z-scored over each image's proposals,
   which removes per-movie brightness and background shifts. Twelve
   handcrafted spot and temporal measurements are added.
3. **MLP head:** LayerNorm → 64 → 1 (dropout 0.5, weight decay 1e-2,
   30 epochs), trained with class-balanced BCE. The decision threshold is
   tuned for F1. These settings won a grouped cross-validation comparison
   against a 256 → 64 head and against features without per-image
   normalisation.

It is trained on the lab's annotated movies (sidecar CSVs under the raw-data
folder). The old `.npy` patch datasets can be added as extra training data,
and are read with a restricted unpickler that only rebuilds numpy arrays. In
the plugin's Assist panel it is the default detector when a model file is
found. It also supports fine-tuning on the current image's annotations and
batch counting of a folder of movies.

### Results

| Picker | Precision | Recall | F1 | Count MAE | Count rel. error | Count r |
| --- | --- | --- | --- | --- | --- | --- |
| Rule-based (`LocalPeakSuggestionModel`) | 0.11 | 0.53 | 0.18 | 149.6 | 15.8 | 0.30 |
| MLP on handcrafted features only | 0.55 | 0.66 | 0.60 | 17.8 | 1.20 | 0.83 |
| **DINOv3 + MLP (shipped)** | **0.65** | **0.68** | **0.66** | **13.1** | **0.66** | **0.88** |

Grouped 5-fold cross-validation over 100 annotated movies (3,314 clicks,
12 acquisition folders): each fold's test movies come from folders unseen in
training, and the decision threshold is tuned on the training folds only. A
pick counts as correct when it is within 3 px of a click (one-to-one
matching). The DoG proposals contain 96% of the clicks, so recall cannot go
above that. Full numbers are in `models/spotnet_dinov3_vits16_report.json`.

Other variants tried with the same protocol:

- DINO features without per-image normalisation, 256 → 64 head: F1 0.60.
- Adding the old `.npy` patch datasets from `E:` as extra training data:
  F1 0.61–0.63.

Neither was adopted. Over handcrafted features alone, DINOv3 mainly improves
precision and count accuracy (count error 1.20 → 0.66). 39 movies have empty
CSVs and 36 have only one or two clicks, so none of them were used. 10 could
not be aligned confidently, and those were left out too.
