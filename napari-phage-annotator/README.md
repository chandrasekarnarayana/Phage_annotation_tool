# napari-phage-annotator

A napari plugin that brings the Phage Annotator GUI (keypoint annotation,
assisted suggestions with review, QC, ROI measurements, threshold/particles,
projections, SMLM/ThunderSTORM, Deep-STORM and density counting) into napari.

The plugin is a thin UI layer. All analysis runs through the existing
`phage_annotator` core package in the parent folder, so results match the
standalone Qt app. See [FEATURE_AUDIT.md](FEATURE_AUDIT.md) for the full
feature-by-feature parity matrix and the list of gaps.

## Screenshots

| Installation verified (Windows) | Plugin menu in napari |
| --- | --- |
| ![Verified plugin installation](docs/screenshots/01_installation_verified.png) | ![Phage Annotator in the napari Plugins menu](docs/screenshots/02_plugins_menu.png) |

**Simple mode: confirm the region of interest (ROI)**

![Drawing and confirming an ROI in Phage Annotator](docs/screenshots/03_roi_confirmation.png)

The ROI screenshot uses a local demonstration image; microscopy source files
are not included in this repository.

## Install

### From the source repository

Use the repository root for the core package, then install the plugin:

```bash
python -m pip install -e .
python -m pip install -e napari-phage-annotator
```

### From the release ZIP

Extract the ZIP, open a terminal in the extracted
`napari-phage-annotator-0.2.0` directory, and create a clean Python
environment. Python 3.10 or newer is required by the plugin.

**Windows (PowerShell):**

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .\core
python -m pip install -e .\napari-phage-annotator
```

**Linux:**

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ./core
python -m pip install -e ./napari-phage-annotator
```

This installs the included core package and registers the plugin with napari.
Start napari with `napari` or `python -m napari`, then open **Plugins >
Phage Annotator**. On Linux, run in a graphical desktop session with the Qt
libraries supported by napari; headless sessions need a virtual display for
GUI tests.

For the learned spot picker, Deep-STORM, and ONNX density features, install
the optional machine-learning dependencies from the extracted directory:

```bash
python -m pip install -e "napari-phage-annotator[ml]"
```

The archive includes the U-Net and spot-picker model files. The first use of
the DINOv3 spot picker may still download its DINOv3 backbone weights from
Hugging Face. Fiji/ThunderSTORM integration requires a separate local Fiji
installation; it is not bundled.

### Platform and package notes

The plugin requires napari 0.5 or newer and is pure Python, so its source
bundle targets both Windows and Linux. It has been exercised with napari 0.8.0
and PyQt5 on Windows 11; Linux support is intended but has not been verified
in this release. Different Qt bindings, graphics drivers, and display servers
can affect GUI behavior. On Windows, ONNX inference is isolated in a child
process to avoid a known PyQt5/ONNX Runtime DLL conflict.

The source ZIP contains the plugin, its tests and feature audit, the
`phage_annotator` core source, license, and trained model weights. It excludes
virtual environments, generated build output, logs, and raw experimental
images. Install dependencies into a dedicated environment as above; the ZIP
is a source distribution, not a prebuilt Windows or Linux executable.

## Use

Open napari, then **Plugins > Phage Annotator > Simple mode**. There are four steps:

1. **Load image / folder.** Open a TIFF or **Add / open folder…**. Folder browsing loads
   one image at a time. Its saved `phage_results/session.json` automatically restores ROI,
   model predictions and editable annotations. Lab annotation sidecars and prediction
   CSVs in `predictions/` or `phage_results/predictions/` are also recognized. Imported
   prediction positions without ROI/model metadata are explicitly marked unverified.
2. **Draw and confirm ROI.** Draw an ellipse, rectangle or polygon, or choose the default
   central circle. **Confirm ROI for image / folder** applies those pixel coordinates to
   the folder. Enter the calibrated pixel size. The count, detected positions and area
   all use the exact drawn mask, including rotated shapes. Different image sizes are
   flagged rather than silently resizing the ROI. Changing the ROI invalidates old results.
3. **Annotate, predict and process folder.** Predict with the bundled U-Net, use predictions
   as editable annotations, or annotate manually. Add, move, delete, undo and redo are
   available. **Use my corrected annotations for this result** explicitly selects the
   reviewed point count (including a deliberate zero) instead of the model's density
   estimate. Points outside the ROI are saved but do not contribute to that count.
   **Process all … loaded files and save** runs in the background, reuses predictions only
   when image, model and ROI match, and checkpoints each completed image. Cancellation
   preserves completed work. Reviewed corrections are retained.
4. **Results, graphs and export.** The table shows count, density, count source and errors.
   The folder graph shows count and density over acquisition time (or explicit image order
   if timestamps are unavailable). **Save session / results** saves resumable JSON, a CSV
   summary and a PNG graph under `phage_results/`. **Export all results…** exports CSV tables,
   full annotation JSON/CSV, prediction positions, sessions, `project.json`, and PNG/SVG
   graphs. **Open saved session…** can reopen the exported project. Source TIFFs are referenced,
   not copied into the export. **Open graph in window** shows a larger interactive plot.

For **concentration curves and binding fits**, add each concentration folder and its
matched no-antigen control to the folder list. Enable **Include this folder in concentration /
control graph** and enter antigen nM (0 for a control), antibody pM, dye and injection time.
At least two phage concentrations and their matched controls are required for binding fits.
If injection time is blank, the displayed first-movie delay is an explicit assumption
(default 60 s). The effective concentration fraction is editable (default 0.2).
The **Concentrations / binding** graph and exported fit tables use those settings.
Error bars follow the existing heuristic `sqrt(max(count, 1)) / area`; model and
control-fit uncertainty are not included. Failed or pending images are never plotted as zeros.

Time movies default to **Whole movie (all frames)**: the trained model predicts from
the movie, and the resulting annotation positions appear on every time frame.
Choose **Current frame / Z slice** for frame-specific edits and predictions.
Z stacks use the current slice so points are not copied onto other depths.
Folder processing supports grayscale images and time movies. Multi-slice Z stacks are
reported as requiring individual slice processing, rather than flattening depth into time.
PyTorch is required for prediction; annotation, restoring saved results and graphing work without it.

**Plugins > Phage Annotator > Advanced workbench (all panels)** opens the original tools:

| Widget | What it does |
| --- | --- |
| Advanced workbench (all panels) | Tabbed workbench with every panel below |
| Project & I/O | Open files/folders, load/save annotations, `.phageproj` projects, standard exports, view export |
| Annotate | Labels/taxonomy, scope (current slice or all frames), annotation table, bulk edit, snap to maximum, jump to T/Z, undo/redo |
| Assist & Review Queue | Learned (DINOv3 + MLP) or rule-based suggestions, propagate, batch accept/reject, review queue, fine-tune on the current image, batch-count a folder of movies, ranker + calibration, timed sessions |
| Review | Users, review states, assignment, queue filters, reviewer analytics, audit log export |
| Quality Control | Annotation and image QC, issue table, jump-to-issue, CSV/JSON/HTML reports |
| ROI & Measure | Draw/auto/copy ROIs, templates, measurements, ROI mean + bleaching fit, line profiles |
| Threshold & Particles | Auto/manual threshold preview, apply to all frames, particle analysis |
| View & Projections | Mean/STD/… projections, side-by-side panels, orthoview reslices, playback |
| SMLM (ThunderSTORM) | Internal or Fiji backends, presets, localisations + SR image, exports, runbook |
| Deep-STORM | TorchScript model inference on an ROI |
| Density | ONNX Runtime or PyTorch density maps and per-ROI counts |
| Kinetics | Add folders of movies one by one with antigen / antibody names and concentrations; counts every movie with the thesis U-Net (or the DINOv3 picker), plots density over time, subtracts the matched no-antigen control and fits kon, koff, KD (thesis Eq. 4.39); shows any movie with its predicted phages |

Files can also be opened directly with **File > Open** or drag-and-drop:
`.tif/.tiff` (axes standardised to T,Z,Y,X), `.phageproj` projects, and
annotation `.csv/.json` files, including the `x px, y px` sidecar CSVs that sit
next to each movie (see below). Points layers can be saved with **File > Save
Layer** as phage CSV/JSON. **File > Open Sample > Phage Annotator** provides
a synthetic phage time-lapse and an SMLM blinking movie to try things out.

### Keys

| Key | Action |
| --- | --- |
| A / R | Accept / reject the current suggestion |
| N / P | Next / previous suggestion in the review queue |
| Shift+A | Accept all visible suggestions |
| Ctrl+Z / Ctrl+Shift+Z | Plugin undo / redo (workbench) |
| Ctrl+Shift+Q | Validate QC |
| Ctrl+Space | Play / pause along time |

Review keys take priority over napari's Points-layer shortcuts while the
plugin is loaded.

## Learned spot picker (DINOv3 + MLP)

The Assist panel's default detector is a learned picker
(`phage_annotator.spotnet`). It proposes spots with a difference-of-Gaussians
filter, describes each one with frozen DINOv3 ViT-S/16 features plus twelve
spot and temporal measurements, and scores it with a small MLP. Suggestions
are made on the movie's mean projection using the whole time stack. When
**Accept movie-level suggestions as all-frames points** is ticked, accepted
suggestions become points that apply to every frame.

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
above that. Full numbers are in the core package's
`phage_annotator/bundled_models/spotnet_dinov3_vits16_report.json`.

The bundled model file `phage_annotator/bundled_models/spotnet_dinov3_vits16.pt`
is found automatically. Set `PHAGE_SPOTNET_MODEL` to use a different file, or
to `none` to turn auto-loading off. The first run downloads the DINOv3 weights
(about 90 MB) from Hugging Face.

From the panel you can also:

- **Fine-tune on this image:** retrain the head on the current image's points
  (points not clicked count as negatives inside the ROI), then **Save model…**.
- **Batch count folder of movies…:** writes one row per movie (folder,
  acquisition time, count, density, number of uncertain picks) and a
  reviewable points CSV per movie.

The same tasks are available from the command line:

```bash
# retrain from movie.tif + movie.csv (x px, y px) pairs; --npy adds old patch datasets
phage-annotator-train-spotnet --raw-root "D:/path/to/raw_data" --out models/spotnet_dinov3_vits16.pt     --cache spotnet_cache --report models/spotnet_dinov3_vits16_report.json
# count every movie under a folder
phage-annotator-spotnet-count --model models/spotnet_dinov3_vits16.pt     --root "D:/path/to/raw_data/2022-06-27" --out counts.csv --points-dir points/
```

### Sidecar annotation CSVs

The lab's per-movie CSVs (`, x px, y px`) store click positions relative to a
centred crop, not to the full frame. Their offset is not recorded and varies
(300, 450, 500, 550 px). On import, the plugin finds the offset by matching
the clicks against the spots in the movie. It only accepts an offset when the
clicks land on clear spots and fit inside the implied crop. Otherwise it falls
back to the centred 600 px crop and warns. The `(1, 0)` placeholder row is dropped.

## Thesis U-Net counter and the Kinetics panel

`phage_annotator.unet` is a PyTorch port of the U-Net from the thesis
(*Deep learning-based counting and binding kinetics of bacteriophages imaged
by fluorescence microscopy*, ch. 4), checked against the original Keras code
on the cluster backup:

- **Architecture:** five double-convolution blocks (conv → ReLU → BatchNorm),
  32-512 filters, pooling 2, 2, 4, 4 (and 2 along time in the 3-D model),
  skip connections, and a 1×1 ReLU convolution giving the density map `D`.
  The count is `ΣD / 100`. Variants: `3d` (whole 20-frame stack), `2.5d`
  (temporal mean), `2.5d-ms` (mean and standard deviation), `2d` (one frame).
- **Losses:** `count` (MSE on the count), `loc` (pixel MSE against
  σ = 2 px Gaussians on the clicks, × 100), `alt` (alternating per epoch),
  `sum`. Adam with encoder / decoder learning rates 1e-4 / 1.5e-4, L2 1e-4,
  learning-rate reduction on plateau, early stopping on validation MRE.
- **Pre-processing:** exactly the thesis normalisation, reproduced
  bit-for-bit on the original patch datasets: `(I − min) / (p99.99 − min)`
  over the whole stack inside the central circle (r = 300 px).
- **Whole movies:** overlapping 64 × 64 tiles (step 32 px) blended with a
  Hann window; the count is the integrated density inside the circle, and
  phage positions are density peaks holding enough mass.

### Choosing the configuration

All numbers are for held-out data. Training data: 171 annotated movies (3366
clicks, 39 empty controls kept as true zeros) from the laboratory dataset, plus
the 1265 thesis patches. Whole-movie counts are compared with the clicks
inside the r = 300 px circle. Detection F1 matches predicted points to clicks
within 3 px.

| Protocol | Mode | Loss | Count MAE | Bias | r | Detection F1 (P / R) |
|---|---|---|---|---|---|---|
| Leave-movie-out, 5 folds (171 movies) | **2.5d** | **loc** | **6.8** | −2.7 | **0.90** | **0.75** (0.72 / 0.77) |
| Leave-movie-out, 5 folds | 2.5d | sum (λ = 10) | 9.4 | +0.8 | 0.85 | 0.64 |
| Leave-movie-out, 5 folds | 2.5d | alt | 11.0 | +0.3 | 0.78 | 0.48 |
| Leave-movie-out, folds 0-2 (103 movies) | 3d | loc | 9.9 | −2.7 | 0.82 | 0.77 |
| Leave-movie-out, folds 0-2 (103 movies) | 2.5d | loc | 6.4 | – | 0.94 | 0.76 |
| Leave-folder-out, 5 folds | 2.5d | loc | 19.3 | +10.3 | 0.63 | 0.66 |
| Leave-folder-out, 5 folds | 2.5d | count | 25.7 | +15.1 | 0.61 | 0.33 |
| Leave-folder-out, 5 folds | 2.5d-ms | loc | 26.4 | +16.4 | 0.36 | 0.59 |
| Thesis patch protocol (64 × 64 patches, 5 folds) | 2.5d | count | 0.44 per patch | – | 0.90 | – |

**Chosen configuration:** 2.5-D input (temporal mean), localisation loss,
30 % thesis patches mixed into each batch, D4 augmentation, Adam 1e-4 / 1.5e-4,
up to 150 epochs with patience 30. The shipped model
`phage_annotator/bundled_models/unet_counter.pt`
(2.5-D, 7.85 M parameters) was trained this way on 138 movies and all 1265
patches. The remaining 33 movies (three folders) were used only for early
stopping: count MRE 0.11 on their windows, stopped at epoch 81. The file
stores the leave-movie-out tables, and its point threshold is 0.2 (best F1).

**Kinetics with the shipped model** (16 folders from 2022-06-22/23/27/28,
D488 and Rho, 21-215 pM phage, 0.1 nM antigen vs 0 nM controls; no
injection times entered, so the first movie of each folder is placed 60 s
after injection):

| System | kon (M⁻¹s⁻¹) | koff (s⁻¹) | KD | Thesis KD |
|---|---|---|---|---|
| Nef–Nef19 | 2.0e7 ± 0.5e7 | 5.1e-5 ± 2.8e-5 | 2.5 ± 1.6 pM | 8.2 pM |
| CD16–C28 | 2.9e7 ± 2.0e7 | 4.6e-4 ± 3.7e-4 | 16 ± 17 pM | 1.96 nM |

Nef–Nef19 lands in the thesis's picomolar range. CD16–C28 is poorly
determined: its specific signal is only about 0.01 µm⁻², close to its
controls. The thesis fits used the exact injection times and only the
Rho 21.5 pM series, so enter the injection time for each folder when you
know it.

What the comparison shows:

- **The localisation loss beats the count loss.** Supervising every pixel of
  the density map generalises much better than the count alone, and it makes
  the peaks usable as phage positions. Alternating the two losses or adding
  them both did worse.
- **3-D vs 2.5-D.** The 3-D model was slightly better on patches (validation
  MRE about 0.065, close to the thesis's 0.05). On whole movies it was worse
  and about 10 times slower. Within the 4 GB GPU it could only train at
  batch 8 for 45 epochs, so this comparison is not final. With more GPU
  memory and the full 3000-epoch schedule from the thesis, 3-D may still win.
- **Thesis patch protocol.** The 80-epoch run reached MRE 0.17. The thesis
  reports 0.08 after up to 3000 epochs.
- **Caveat: unseen acquisition conditions.** When a whole folder (a day or
  condition) is held out, the error triples. Most of it comes from the
  Rho 210 pM folders, whose background is much higher. The model counts
  movies like the ones it was trained on well. For a new dye, concentration
  or imaging setting, annotate a few movies and retrain.

### Kinetics panel

1. **Add a folder** for each condition: the antigen on the surface and its
   concentration (0 nM = no-antigen control), the phage-displayed antibody and
   its concentration, an optional label (dye) and the injection time. *Fill
   from name* guesses the fields from folder names like
   `Nef0.1nM/Nef19_Rho_21.5pM`; every field stays editable in the table.
   Leave the injection time blank to place the first movie a set delay
   (default 60 s) after it. Acquisition times come from the TIFF metadata
   (MetaMorph `acquisition-time-local`, to the millisecond), else from the
   file name.
2. **Count all folders & fit.** Each movie gets a phage count and density
   (`C / A`, error `√C / A`, A = π(r · 0.069 µm)²). Every antigen folder is
   paired with the control of the same antibody, concentration and label. The
   control is fitted with `A(1 − e^(−kt))` and subtracted. Each
   antigen-antibody system is then fitted globally with Eq. 4.39,
   `σ = s_max / (1 + koff / (kon C)) · (1 − e^(−(koff + kon C) t))` with
   `C = 0.2 · [Ab]`.
3. Use the plots and the kon / koff / KD table. **Refit** re-runs the analysis
   after you edit concentrations or times, without recounting.
   **Show selected movie** opens a movie with its predicted phages and the
   ROI (the movie is predicted on the spot if its points are not in memory).
   **Open plot in window** shows the plot full size. **Export** writes
   `movie_counts.csv`, `kinetic_fits.csv`, `conditions.json`, `kinetics.png`
   and one predictions CSV per movie. **Load results…** reopens an exported
   `movie_counts.csv` (or the CLI's output) without recounting.

The same pipeline runs from the command line:

```bash
phage-annotator-kinetics conditions.json --model models/unet_counter.pt --out results/
```

The bundled U-Net model file `phage_annotator/bundled_models/unet_counter.pt`
is found automatically. Set `PHAGE_UNET_MODEL` to use another one. To retrain
it:

```bash
# one-off: convert the thesis crossfold datasets and build a store of annotated movies
phage-annotator-train-unet --bank unet_bank --convert-crossfold "E:/path/to/thesis/dataset"
phage-annotator-train-unet --store unet_store --build-store "D:/path/to/raw_data"
# cross-validate a configuration (protocols: movies, folders, thesis)
phage-annotator-train-unet --store unet_store --bank unet_bank --protocol movies --mode 2.5d --loss loc --report cv.json
# final model on all data, point threshold taken from the CV report
phage-annotator-train-unet --store unet_store --bank unet_bank --final --mode 2.5d --loss loc --epochs 150 --patience 30 --cv-report cv.json --out models/unet_counter.pt
```

## Notes

- **Windows + ONNX Runtime:** importing `onnxruntime` into a process that has
  already loaded PyQt5's DLLs can crash it, because PyQt5 bundles an older
  `msvcp140.dll`. On Windows the density panel runs ONNX inference in a
  separate Python process (`_onnx_subprocess.py`), so napari keeps running.
  The PyTorch backend runs in-process.
- The Fiji/PyImageJ SMLM backends are wired up but need a local Fiji with
  ThunderSTORM installed.

## Tests

Run from the extracted bundle's `napari-phage-annotator` directory. The GUI
tests need a working Qt installation and a display; on headless Linux, use a
virtual display such as Xvfb.

**Windows (PowerShell):**

```powershell
cd .\napari-phage-annotator
$env:QT_API = "pyqt5"
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = "1"
python -m pytest -q tests
```

**Linux:**

```bash
cd napari-phage-annotator
QT_API=pyqt5 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -q tests
```

The Deep-STORM and ONNX tests are skipped when `torch` / `onnx` /
`onnxruntime` aren't installed.
