"""Stage 1 of the CSV-ROI analysis: measure every movie listed in the paper-ROI sheet.

For each row: offset subtraction, photobleaching fit/correction in the ROI, 2-D ALS background, PSF-matched
spots over the whole field (with photometry, for the single-phage calibration), ROI statistics and the thesis
U-Net density count inside the ROI. Results go to ``<work>/measure/<row>.npz`` (resumable).

    python -m phage_annotator.roi_pipeline measure SHEET.csv --root "D:/path/to/raw_data" --work WORKDIR [--workers 2]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed

import numpy as np

OFFSET = 100.0  # camera dark level (counts); the darkest movie's 0.01 percentile is 100.3


def parse_name(name: str) -> dict:
    out = {}
    m = re.search(r"_(\d+)%_(\d+)ms", name)
    if m:
        out["laser_pct"], out["exposure_ms"] = int(m.group(1)), int(m.group(2))
    return out


def measure(row: dict, root: str, out_dir: str, unet_path: str = "") -> str:
    import tifffile

    from phage_annotator.analysis.roi_quant import ROI, als_background_2d, bleach_correct, detect_spots, robust_sigma

    key = int(row["row"])
    out = os.path.join(out_dir, f"{key:04d}.npz")
    if os.path.exists(out):
        return f"{key}: cached"
    t0 = time.time()
    path = os.path.join(root, row["Location"])
    raw = tifffile.imread(path).astype(np.float32)
    if raw.ndim == 2:
        raw = raw[None]
    T, H, W = raw.shape
    roi = ROI(float(row["roi_x"]), float(row["roi_y"]), float(row["roi_w"]), float(row["roi_h"]), str(row["roi_shape"]))
    mask = roi.mask((H, W))
    mean_raw_roi = float(raw.mean(axis=0)[mask].mean())
    stack, bl = bleach_correct(raw, mask, OFFSET)
    mean = stack.mean(axis=0)  # offset-subtracted, bleach-corrected temporal mean
    del stack
    bg = als_background_2d(mean)
    corr = mean - bg
    sp = detect_spots(corr)
    inroi = mask[np.clip(np.rint(sp.xy[:, 1]).astype(int), 0, H - 1), np.clip(np.rint(sp.xy[:, 0]).astype(int), 0, W - 1)] \
        if len(sp) else np.zeros(0, bool)
    noise_roi = robust_sigma(corr[mask])
    # thesis U-Net count inside the ROI (density map summed over the mask)
    unet_count = np.nan
    if unet_path:
        try:
            from phage_annotator.unet.data import normalize_stack
            from phage_annotator.unet.predict import UNetPredictor

            global _PRED
            if "_PRED" not in globals():
                _PRED = UNetPredictor.from_file(unet_path, device="cuda", batch=32)
            normed, _ = normalize_stack(raw)
            x0, y0, x1, y1 = roi.box(8, (H, W))
            dens = _PRED.density_maps(normed, (x0, y0, x1, y1))[0]
            unet_count = float(dens[mask].sum())
        except Exception as exc:  # keep measuring without it
            unet_count = np.nan
            print("unet:", exc, file=sys.stderr)
    del raw
    pad = 24
    bx = roi.box(pad, (H, W))
    x0, y0, x1, y1 = bx
    small = mean.reshape(H // 4, 4, W // 4, 4).mean(axis=(1, 3)) if H % 4 == 0 and W % 4 == 0 else mean[::4, ::4]
    bg_small = bg.reshape(H // 4, 4, W // 4, 4).mean(axis=(1, 3)) if H % 4 == 0 and W % 4 == 0 else bg[::4, ::4]
    np.savez_compressed(
        out,
        row=key, shape=np.array([T, H, W]), box=np.array(bx), roi=np.array([roi.x, roi.y, roi.w, roi.h]),
        roi_shape=str(roi.shape),
        mean_crop=mean[y0:y1, x0:x1].astype(np.float32), bg_crop=bg[y0:y1, x0:x1].astype(np.float32),
        mean_small=small.astype(np.float32), bg_small=bg_small.astype(np.float32),
        spots_xy=sp.xy.astype(np.float32), spots_I=sp.intensity.astype(np.float32), spots_snr=sp.peak_snr.astype(np.float32),
        spots_w=sp.width.astype(np.float32), spots_in_roi=inroi,
        noise_full=sp.noise, noise_roi=noise_roi, mean_raw_roi=mean_raw_roi,
        roi_area_px=float(mask.sum()), sum_mean_roi=float(mean[mask].sum()), sum_bg_roi=float(bg[mask].sum()),
        sum_corr_roi=float(corr[mask].sum()), occupancy=float((corr[mask] > 3 * noise_roi).mean()),
        bleach=json.dumps({k: v for k, v in bl.items()}), unet_count=unet_count, seconds=time.time() - t0,
    )
    return f"{key}: {int(inroi.sum())} spots in ROI, {len(sp)} in field, bleach {bl['decay']:.3f} ({'corrected' if bl['applied'] else 'not needed'}), unet {unet_count:.1f}, {time.time() - t0:.1f}s"


def main(argv=None) -> int:
    import pandas as pd

    ap = argparse.ArgumentParser()
    ap.add_argument("sheet")
    ap.add_argument("--root", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--unet", default="")
    ap.add_argument("--rows", default="", help="comma-separated row numbers (default: all)")
    a = ap.parse_args(argv)
    d = pd.read_csv(a.sheet)
    d["row"] = np.arange(len(d))
    if a.rows:
        d = d[d.row.isin([int(v) for v in a.rows.split(",")])]
    out_dir = os.path.join(a.work, "measure")
    os.makedirs(out_dir, exist_ok=True)
    rows = d.to_dict("records")
    if a.workers <= 1:
        import gc

        for r in rows:
            for attempt in range(4):
                try:
                    print(measure(r, a.root, out_dir, a.unet), flush=True)
                    break
                except (MemoryError, RuntimeError) as exc:  # machine short of RAM: wait and retry
                    gc.collect()
                    print(f"{r['row']}: retry {attempt + 1} after {type(exc).__name__}", flush=True)
                    time.sleep(10 * (attempt + 1))
            else:
                print(f"{r['row']}: ERROR gave up", flush=True)
        return 0
    with ProcessPoolExecutor(a.workers) as ex:
        futs = {ex.submit(measure, r, a.root, out_dir, a.unet): r["row"] for r in rows}
        for f in as_completed(futs):
            try:
                print(f.result(), flush=True)
            except Exception as exc:
                print(f"{futs[f]}: ERROR {type(exc).__name__}: {exc}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
