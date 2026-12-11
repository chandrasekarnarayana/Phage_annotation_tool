"""Batch counting: run the learned spot picker over a folder of movies.

Example::

    phage-annotator-spotnet-count --model models/spotnet_dinov3_vits16.pt \
        --root "D:/path/to/raw_data/2022-06-27" --out counts.csv --points-dir points/

Writes one row per movie (folder/condition, acquisition time parsed from the
file name, count, density) and optionally a phage-format CSV of the picked
points per movie, so every count can be opened and reviewed in the app.
"""

from __future__ import annotations

import argparse
import csv
import glob
import os
import re
import sys
import time
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from phage_annotator.spotnet.data import ANNOTATION_CROP_PX, centred_offset, load_stack

_TIME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})_(\d{1,2})h(\d{2})")


def acquisition_time(name: str) -> str:
    """``YYYY-MM-DD HH:MM`` from names like ``..._2022-06-22_19h44.tif`` (empty if absent)."""
    m = _TIME_RE.search(name)
    return f"{m.group(1)} {int(m.group(2)):02d}:{m.group(3)}" if m else ""


def find_movies(root: str | os.PathLike, pattern: str = "*.tif", exclude: Sequence[str] = ("Output",)) -> List[str]:
    files = sorted(glob.glob(os.path.join(str(root), "**", pattern), recursive=True))
    return [f for f in files if not any(e in f for e in exclude)]


def count_movies(
    model_path,
    movies: Iterable[str],
    *,
    root: str | os.PathLike = "",
    crop: Optional[int] = ANNOTATION_CROP_PX,
    threshold: Optional[float] = None,
    points_dir: Optional[str | os.PathLike] = None,
    pixel_size_um: Optional[float] = None,
    device: str = "auto",
    progress: Optional[Callable[[int, str], None]] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> List[dict]:
    """Count spots in each movie; returns one dict per movie.

    ``model_path`` is a model file or a loaded :class:`DinoMLPSuggestionModel`.

    ``crop`` restricts counting to the centred crop that was annotated during
    training (600 px); pass ``None`` to count the whole field of view.
    """
    from phage_annotator.spotnet.predictor import DinoMLPSuggestionModel

    if isinstance(model_path, DinoMLPSuggestionModel):  # an already loaded (e.g. fine-tuned) model
        model = model_path
    else:
        model = DinoMLPSuggestionModel.from_file(model_path, device=device)
    thr = float(model.threshold if threshold is None else threshold)
    movies = list(movies)
    rows: List[dict] = []
    for i, tif in enumerate(movies):
        if is_cancelled is not None and is_cancelled():
            break
        t0 = time.perf_counter()
        try:
            stack = load_stack(tif)
        except Exception as exc:  # unreadable file: record and continue
            rows.append({"movie": tif, "error": str(exc)})
            continue
        h, w = stack.shape[-2:]
        if crop and min(h, w) > crop:
            ox, oy = centred_offset((h, w), crop)
            region = (ox, oy, ox + crop, oy + crop)
        else:
            region = (0, 0, w, h)
        mean = stack.mean(axis=0)
        xy, p, _ = model.score_image(mean, stack, region)
        keep = p >= thr
        area_px = (region[2] - region[0]) * (region[3] - region[1])
        rel = os.path.relpath(tif, str(root)) if root else tif
        row = {
            "movie": rel.replace("\\", "/"),
            "folder": os.path.dirname(rel).replace("\\", "/"),
            "acquired": acquisition_time(os.path.basename(tif)),
            "frames": int(stack.shape[0]),
            "region_x0": region[0], "region_y0": region[1], "region_x1": region[2], "region_y1": region[3],
            "count": int(keep.sum()),
            "density_per_100x100px": float(keep.sum() / area_px * 1e4),
            "mean_p": float(p[keep].mean()) if keep.any() else float("nan"),
            "uncertain_0.3-0.7": int(((p >= 0.3) & (p < 0.7)).sum()),
            "threshold": thr,
            "seconds": round(time.perf_counter() - t0, 2),
        }
        if pixel_size_um:
            row["density_per_um2"] = float(keep.sum() / (area_px * pixel_size_um**2))
        if points_dir:
            out = Path(points_dir) / (Path(tif).stem + ".spotnet.csv")
            out.parent.mkdir(parents=True, exist_ok=True)
            name = Path(tif).stem
            with out.open("w", newline="", encoding="utf-8") as fh:
                wr = csv.writer(fh)
                wr.writerow(["image_id", "image_name", "t", "z", "y", "x", "label", "confidence", "source"])
                for (x, y), prob in zip(xy[keep], p[keep]):
                    wr.writerow([0, name, -1, -1, f"{y:.2f}", f"{x:.2f}", "phage", f"{prob:.4f}", "dinov3_mlp"])
            row["points_file"] = str(out)
        rows.append(row)
        if progress is not None:
            progress(int(100 * (i + 1) / max(1, len(movies))), f"{i + 1}/{len(movies)}: {row['count']} spots")
    return rows


def write_rows(rows: Sequence[dict], path: str | os.PathLike) -> None:
    keys: List[str] = []
    for r in rows:
        keys += [k for k in r if k not in keys]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        wr = csv.DictWriter(fh, fieldnames=keys)
        wr.writeheader()
        wr.writerows(rows)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Count phages in every movie under a folder with a trained SpotNet model.")
    ap.add_argument("--model", required=True)
    ap.add_argument("--root", required=True)
    ap.add_argument("--out", required=True, help="Counts CSV")
    ap.add_argument("--points-dir", default=None, help="Also write the picked points per movie here")
    ap.add_argument("--pattern", default="*.tif")
    ap.add_argument("--crop", type=int, default=ANNOTATION_CROP_PX, help="Centred crop to count in (0 = whole frame)")
    ap.add_argument("--threshold", type=float, default=None, help="Override the model's decision threshold")
    ap.add_argument("--pixel-size-um", type=float, default=None)
    ap.add_argument("--device", default="auto")
    args = ap.parse_args(argv)
    movies = find_movies(args.root, args.pattern)
    print(f"{len(movies)} movies under {args.root}")
    rows = count_movies(args.model, movies, root=args.root, crop=args.crop or None, threshold=args.threshold,
                        points_dir=args.points_dir, pixel_size_um=args.pixel_size_um, device=args.device,
                        progress=lambda pct, msg: print(f"[{pct:3d}%] {msg}", flush=True))
    write_rows(rows, args.out)
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
