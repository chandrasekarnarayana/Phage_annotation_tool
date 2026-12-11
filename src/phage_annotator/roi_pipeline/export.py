"""Stage 6: tables for the user and for re-analysis.

* ``paper_roi_sheet_with_predictions.csv``: the original sheet, every original column unchanged, with the predicted
  counts, densities, errors and regime appended;
* ``roi_coordinates.csv``: one row per movie with the ROI rectangle (x, y, w, h; top-left origin, x = column, y = row,
  pixels and µm), centre, radius, area and the predicted count;
* ``all_values_per_movie.csv``: every quantity measured per movie (counting, calibration, background, whole field,
  crowding, ICS, dynamics) and ``all_values_per_movie_columns.csv`` describing each column (meaning, unit);
* ``phage_roi_tables.xlsx`` with the same tables as sheets.

    python -m phage_annotator.roi_pipeline export SHEET.csv --out RESULTS [--copy-sheet-to DIR]
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys

import numpy as np
import pandas as pd

PIXEL_UM = 0.069

APPENDED = {
    "Predicted Count": ("Total Count", "phages (phage equivalents) in the ROI: fluorescence above the unbound-phage background / single-phage brightness I1; "
                                       "used for the kinetics; dominated by background uncertainty in resolved fields"),
    "Predicted Count err": (None, "1 s.d. of the predicted count (brightness statistics, background uncertainty, field-to-field spread)"),
    "Predicted Density (um^-2)": ("Density", "predicted count / ROI area"),
    "Predicted Density err (um^-2)": ("Density_err", "1 s.d. of the predicted density"),
    "Regime": (None, "resolved: single phages visible (ROI noise <= 6 counts at 200 ms); dense: phages overlap, intensity count only"),
    "Resolved phage spots in ROI": ("n_spots", "number of detected spots in the ROI with phage brightness (lower bound on phages; meaningful in resolved fields)"),
    "Spot-based Count": ("n_spot_equiv", "sum over the phage spots in the ROI of spot brightness / I1: independent of the background model and "
                                          "precise where phages are resolved; about 10x below the intensity count where both apply (see report), "
                                          "a lower bound where phages overlap"),
    "Spot-based Density (um^-2)": (None, "spot-based count / ROI area"),
    "Spot-based Count err": (None, "1 s.d.: sqrt(N (1 + CV^2)) (counting statistics only)"),
    "Specific Density (um^-2)": (None, "predicted density minus the 0 nM Nef control at the same time and phage concentration (kinetics systems S1-S3)"),
    "Specific Density err (um^-2)": (None, "1 s.d. of the specific density"),
    "Whole-field Density (um^-2)": ("wf_density", "same calculation over the whole field of view (6,856 um^2 for 1200 x 1200 px)"),
    "Whole-field Density err (um^-2)": ("wf_density_err_tot", "1 s.d., including field-to-field spread"),
    "QC flags": ("qc_flags", "automatic quality notes"),
    "Prediction figure": ("prediction_figure", "per-movie figure (results/prediction_figures)"),
}

DESCR = {
    "row": ("", "row of the sheet (0-based), also the number of the prediction figure"),
    "Date": ("", "acquisition date"), "Usage": ("", "1 = used in the paper subset (sheet column)"),
    "Modality": ("", "TIRF penetration depth or illumination mode from the sheet"),
    "Nef (nM)": ("nM", "antigen coating concentration (0 = control surface)"), "Nef19 (nM)": ("nM", "phage (Nef19 display) concentration in the well"),
    "Location": ("", "movie path relative to the raw-data folder"), "acquisition_time": ("", "time stamp from the sheet"),
    "Time (Sec)": ("s", "time after the sheet's t = 0 of the series"),
    "roi_x": ("px", "ROI top-left x (column)"), "roi_y": ("px", "ROI top-left y (row)"), "roi_w": ("px", "ROI width"), "roi_h": ("px", "ROI height"),
    "roi_shape": ("", "square or circle (circle inscribed in the w x h box)"), "roi_radius_px": ("px", "circle radius"),
    "roi_area_px": ("px^2", "ROI area"), "roi_area_um2": ("um^2", "ROI area"), "mean_intensity": ("counts", "ROI mean from the sheet"),
    "total_frames": ("", "frames in the movie"), "Total Count": ("phages", "predicted count in the ROI (phage equivalents)"),
    "Density": ("um^-2", "predicted density in the ROI"), "sheet_Total_Count": ("", "count typed into the original sheet (manual)"),
    "sheet_Density": ("um^-2", "density typed into the original sheet"), "Density_err": ("um^-2", "1 s.d. of Density"),
    "Total_Count_err": ("phages", "1 s.d. of Total Count without the field-to-field spread"), "method": ("", "counting method used"),
    "resolved": ("", "True = single phages resolved in the ROI"), "n_spots": ("", "phage-bright spots detected in the ROI"),
    "n_spot_equiv": ("phages", "sum of spot brightness / I1 in the ROI"), "n_intensity": ("phages", "intensity count in the ROI"),
    "unet_count": ("", "thesis U-Net count (trained on 2022 data; not used, kept for comparison)"),
    "I1": ("counts px", "single-phage brightness at the field centre (aperture photometry, this day/depth/exposure)"),
    "I1_cv": ("", "coefficient of variation of single-phage brightness"), "I1_source": ("", "which calibration I1 came from"),
    "F_roi": ("", "relative excitation (flat field) averaged over the ROI; 1 at the centre"),
    "bg_roi_counts": ("counts/px", "unbound-phage background in the ROI (from the 0 nM Nef fields, linear in phage concentration)"),
    "bg_source": ("", "which controls the background came from"), "noise_roi": ("counts", "noise of the background-corrected mean image in the ROI"),
    "occupancy": ("", "fraction of ROI pixels above 3 noise s.d."), "bleach_decay": ("", "fractional intensity loss over the movie"),
    "bleach_k": ("1/frame", "bleaching rate"), "bleach_applied": ("", "bleaching correction applied"),
    "exposure_ms": ("ms", "exposure time per frame"), "mean_raw_roi": ("counts", "raw ROI mean (incl. camera offset 100)"),
    "specific_density_S1": ("um^-2", "specific density in kinetics system S1"), "specific_density_err_S1": ("um^-2", "1 s.d."),
    "specific_density_S2": ("um^-2", "specific density in kinetics system S2"), "specific_density_err_S2": ("um^-2", "1 s.d."),
    "specific_density_S3": ("um^-2", "specific density in kinetics system S3 (84 nm)"), "specific_density_err_S3": ("um^-2", "1 s.d."),
    "qc_flags": ("", "automatic quality notes"), "prediction_figure": ("", "per-movie figure"), "control": ("", "True = 0 nM Nef surface"),
    "wf_count": ("phages", "phage equivalents over the whole field"), "wf_count_err": ("phages", "1 s.d. (counting statistics and background)"),
    "wf_density": ("um^-2", "whole-field density"), "wf_density_err": ("um^-2", "1 s.d. without field-to-field spread"),
    "wf_density_err_tot": ("um^-2", "1 s.d. including field-to-field spread"),
    "centre_count": ("phages", "phage equivalents in the central 600 x 600 px (41 x 41 um)"), "centre_density": ("um^-2", "density in the central region"),
    "centre_density_err": ("um^-2", "1 s.d."), "centre_phage_spots": ("", "phage-bright spots in the central region"),
    "centre_spot_density": ("um^-2", "phage-bright spots per um^2 in the central region"),
    "spot_brightness_median_I1": ("I1", "median spot brightness in single-phage units (central region)"),
    "spot_brightness_mean_I1": ("I1", "mean spot brightness in single-phage units = phages per detected spot"),
    "frac_spots_ge2_I1": ("", "fraction of spots at least twice as bright as one phage"),
    "clark_evans_R": ("", "mean nearest-neighbour distance / random expectation (resolved fields; 1 random, <1 clustered, >1 regular)"),
    "nn_mean_um": ("um", "mean nearest-neighbour distance between resolved phages"),
    "ics_density_roi": ("um^-2", "density of independent emitters from image correlation spectroscopy of the ROI (no I1 needed)"),
    "ics_brightness_roi": ("counts px", "mean brightness per emitter from ICS (brightness-weighted)"),
    "ics_sigma_px_roi": ("px", "PSF sigma from the ICS autocorrelation width"),
    "ics_brightness_ratio_roi": ("", "ICS brightness / (I1 (1 + CV^2) F): 1 = independent single phages, >1 aggregates, <1 smoother than independent phages"),
    "ics_relerr_amp_roi": ("", "relative error of the ICS amplitude"), "ics_density_centre": ("um^-2", "ICS density, central region"),
    "ics_brightness_ratio_centre": ("", "ICS brightness ratio, central region"), "ics_sigma_px_centre": ("px", "PSF sigma, central region"),
    "signal_roi_box": ("counts/px", "mean signal above the unbound background in the ROI box"), "signal_centre": ("counts/px", "same, central region"),
    "T": ("frames", "frames analysed"), "lag1_roi_minus_null": ("", "pixel temporal correlation at 1 frame in the ROI minus the white-noise value (>0: slow fluctuations)"),
    "lag1_bg_minus_null": ("", "same for background pixels"), "ptc_bg_slope": ("counts/e", "photon-transfer slope of background pixels"),
    "nb_roi_B_over_gain": ("", "number-and-brightness ratio var/(gain mean) of ROI pixels (1 = shot noise only)"),
    "roi_sum_var_over_shot": ("", "variance of the ROI total over 20 frames / shot-noise variance (number fluctuations if >1)"),
    "roi_numfluct_varN": ("phages^2", "excess variance of the ROI total in phage units"),
    "roi_numfluct_sdN_rel": ("", "s.d. of the bound number over 4 s / bound number"),
    "roi_net_change_frac_per_s": ("1/s", "net change of the ROI total per second relative to the mean (after removing global bleaching)"),
    "n_tracked": ("", "spots followed frame by frame"), "aperture_noise": ("counts", "noise of an empty aperture per frame"),
    "n_phage_spots": ("", "tracked spots with phage brightness (resolved fields)"),
    "frac_persistent": ("", "phage spots present in >= 19 of 20 frames"), "frac_landing": ("", "absent in the first >= 2 frames, then present to the end"),
    "frac_departing": ("", "present from the start, absent in the last >= 2 frames"), "frac_transient": ("", "present in <= half the frames"),
    "frac_other": ("", "other patterns (blinking-like)"), "landing_rate_um2_s": ("um^-2 s^-1", "landings per area per second"),
    "transient_rate_um2_s": ("um^-2 s^-1", "short visits per area per second"),
    "departure_rate_per_phage_s": ("s^-1", "departures per bound phage per second (desorption or bleaching)"),
    "n_landing": ("", "landing events"), "n_departing": ("", "departure events"), "n_transient": ("", "short visits"),
    "bound_at_frame0": ("", "phage spots present in the first frame"), "stage_drift_nm": ("nm", "stage drift over the movie (removed before MSD)"),
    "n_msd": ("", "spots used for the mean squared displacement"), "D_median_um2_s": ("um^2/s", "median apparent diffusion coefficient of bound phages"),
    "D_p90_um2_s": ("um^2/s", "90th percentile of D"), "loc_noise_nm": ("nm", "per-frame localisation noise from the MSD at 1 frame"),
    "frac_mobile": ("", "fraction of bound phages moving more than 80 nm (rms) beyond noise in 1.6 s"),
    "fluct_excess_median": ("", "intensity variance of a bound phage over 20 frames / photon shot-noise variance (median)"),
    "fluct_excess_frac_gt2": ("", "fraction of bound phages with more than twice the shot-noise variance"),
    "spot_lag1_minus_null": ("", "frame-to-frame correlation of a bound phage's intensity minus the white-noise value"),
}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("sheet", help="the original sheet (CSV)")
    ap.add_argument("--out", required=True, help="results folder with phage_roi_predictions.csv")
    ap.add_argument("--copy-sheet-to", default="", help="also write the filled sheet into this folder")
    a = ap.parse_args(argv)
    orig = pd.read_csv(a.sheet)
    P = pd.read_csv(os.path.join(a.out, "phage_roi_predictions.csv"))
    if len(orig) != len(P) or not (orig.Location.values == P.Location.values).all():
        raise SystemExit("sheet and predictions do not match row by row")
    P["row"] = np.arange(len(P))
    cd = os.path.join(a.out, "crowding_dynamics")
    extra = []
    for f in ("per_movie_spatial_and_whole_field.csv", "per_movie_ics.csv", "per_movie_dynamics.csv"):
        fp = os.path.join(cd, f)
        if os.path.exists(fp):
            t = pd.read_csv(fp)
            keep = [c for c in t.columns if c == "row" or c not in P.columns]
            extra.append(t[keep])
    A = P.copy()
    for t in extra:
        A = A.merge(t, on="row", how="left")
    # ---- filled sheet
    F = orig.copy()
    for col, (src, _) in APPENDED.items():
        if src is not None and src in A.columns:
            F[col] = A[src].values
    F["Regime"] = np.where(A.resolved.astype(bool), "resolved", "dense")
    area_um2 = (A.roi_area_px * PIXEL_UM ** 2).to_numpy(float)
    F["Spot-based Density (um^-2)"] = A.n_spot_equiv.to_numpy(float) / area_um2
    F["Predicted Count err"] = A.Density_err.to_numpy(float) * area_um2
    res = A.resolved.astype(bool).to_numpy()
    sp = A.n_spot_equiv.to_numpy(float)
    sp_e = np.sqrt(np.maximum(sp, 1.0) * (1 + A.I1_cv.to_numpy(float) ** 2))
    F["Spot-based Count err"] = sp_e
    spec = A.specific_density_S1.combine_first(A.specific_density_S2).combine_first(A.specific_density_S3)
    spec_e = A.specific_density_err_S1.combine_first(A.specific_density_err_S2).combine_first(A.specific_density_err_S3)
    F["Specific Density (um^-2)"] = spec.values
    F["Specific Density err (um^-2)"] = spec_e.values
    F = F[list(orig.columns) + [c for c in APPENDED if c in F.columns]]
    p_sheet = os.path.join(a.out, "paper_roi_sheet_with_predictions.csv")
    F.to_csv(p_sheet, index=False, encoding="utf-8-sig")
    if a.copy_sheet_to:
        base = os.path.splitext(os.path.basename(a.sheet))[0]
        shutil.copyfile(p_sheet, os.path.join(a.copy_sheet_to, f"{base} - with predictions.csv"))
    # ---- ROI coordinates
    circ = orig.roi_shape.astype(str).str.lower().eq("circle")
    R = pd.DataFrame({
        "row": P.row, "Location": orig.Location, "roi_shape": orig.roi_shape,
        "roi_x": orig.roi_x, "roi_y": orig.roi_y, "roi_w": orig.roi_w, "roi_h": orig.roi_h,
        "roi_center_x": orig.roi_x + orig.roi_w / 2.0, "roi_center_y": orig.roi_y + orig.roi_h / 2.0,
        "roi_radius_px": np.where(circ, orig.roi_w / 2.0, np.nan),
        "roi_area_px": A.roi_area_px, "roi_area_um2": A.roi_area_px * PIXEL_UM ** 2,
        "roi_x_um": orig.roi_x * PIXEL_UM, "roi_y_um": orig.roi_y * PIXEL_UM, "roi_w_um": orig.roi_w * PIXEL_UM, "roi_h_um": orig.roi_h * PIXEL_UM,
        "Predicted Count": A["Total Count"], "Predicted Count err": F["Predicted Count err"],
        "Predicted Density (um^-2)": A["Density"], "Predicted Density err (um^-2)": A["Density_err"],
        "Regime": F["Regime"], "Resolved phage spots in ROI": A["n_spots"],
        "Spot-based Count": F["Spot-based Count"], "Spot-based Density (um^-2)": F["Spot-based Density (um^-2)"],
    })
    R.to_csv(os.path.join(a.out, "roi_coordinates.csv"), index=False, encoding="utf-8-sig")
    # ---- all values + dictionary
    A.to_csv(os.path.join(a.out, "all_values_per_movie.csv"), index=False, encoding="utf-8-sig")
    rows = []
    for c in A.columns:
        u, dsc = DESCR.get(c, ("", ""))
        rows.append({"column": c, "unit": u, "meaning": dsc})
    Dd = pd.DataFrame(rows)
    Dd.to_csv(os.path.join(a.out, "all_values_per_movie_columns.csv"), index=False, encoding="utf-8-sig")
    try:
        with pd.ExcelWriter(os.path.join(a.out, "phage_roi_tables.xlsx")) as xw:
            F.to_excel(xw, sheet_name="sheet with predictions", index=False)
            R.to_excel(xw, sheet_name="ROI coordinates", index=False)
            A.to_excel(xw, sheet_name="all values per movie", index=False)
            Dd.to_excel(xw, sheet_name="column meanings", index=False)
            pd.DataFrame([{"column": k, "meaning": v[1]} for k, v in APPENDED.items()]).to_excel(xw, sheet_name="appended columns", index=False)
    except Exception as exc:  # openpyxl missing
        print("xlsx not written:", exc)
    print(f"wrote {p_sheet}, roi_coordinates.csv, all_values_per_movie.csv ({A.shape[1]} columns)")
    undocumented = [c for c in A.columns if c not in DESCR]
    if undocumented:
        print("columns without description:", undocumented)
    return 0


if __name__ == "__main__":
    sys.exit(main())
