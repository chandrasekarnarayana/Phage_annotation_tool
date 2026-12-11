"""Whole-movie inference with the thesis U-Net: counts in the circular ROI, density maps and phage positions."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import numpy as np
from scipy import ndimage as ndi

from phage_annotator.unet.data import normalize_stack, resample_frames, roi_geometry, roi_mask
from phage_annotator.unet.model import UNetCounter, model_input

PIXEL_UM = 0.069  # 100x objective with 1.6x tube lens on the Photometrics camera (thesis)


def resolve_device(device: str = "auto") -> str:
    if device != "auto":
        return device
    try:
        import torch

        return "cuda" if torch.cuda.is_available() else "cpu"
    except Exception:
        return "cpu"


@dataclass
class MovieCount:
    """U-Net result for one movie (coordinates in image pixels)."""

    count: float  # phages in the ROI (mean over frames for the 3-D model)
    count_per_frame: np.ndarray
    density: np.ndarray  # (H, W) phages per pixel (temporal mean), zero where not processed
    points_xy: np.ndarray  # (N, 2) phage positions inside the ROI
    point_mass: np.ndarray  # (N,) integrated density around each position
    roi: Tuple[float, float, float]  # cx, cy, r
    bounds: Tuple[float, float]  # normalisation (min, p99.99)
    seconds: float = 0.0
    info: dict = field(default_factory=dict)

    @property
    def roi_area_um2(self) -> float:
        return float(np.pi * (self.roi[2] * PIXEL_UM) ** 2)


def _tile_starts(lo: int, hi: int, size: int, stride: int) -> List[int]:
    """Tile origins covering ``[lo, hi)`` (``hi - lo >= size``), last tile flush with ``hi``."""
    if hi - lo <= size:
        return [lo]
    s = list(range(lo, hi - size + 1, stride))
    if s[-1] != hi - size:
        s.append(hi - size)
    return s


def _blend_window(size: int, floor: float = 0.05) -> np.ndarray:
    """Weights favouring tile centres (tile borders have less context)."""
    r = np.hanning(size + 2)[1:-1]
    return np.maximum(np.outer(r, r), floor).astype(np.float32)


def find_peaks(density: np.ndarray, mask: Optional[np.ndarray] = None, threshold: float = 0.3,
               min_distance: int = 2, radius: int = 3) -> Tuple[np.ndarray, np.ndarray]:
    """Local maxima of a density map whose integrated mass in a ``(2r+1)^2`` box reaches ``threshold``.

    Returns ``xy`` (N, 2) and the masses, strongest first.
    """
    d = np.asarray(density, np.float32)
    k = 2 * int(radius) + 1
    mass = ndi.uniform_filter(d, k, mode="constant") * k * k
    peak = (d == ndi.maximum_filter(d, 2 * int(min_distance) + 1, mode="constant")) & (d > 0)
    if mask is not None:
        peak &= mask
    y, x = np.nonzero(peak & (mass >= threshold))
    m = mass[y, x]
    order = np.argsort(-m, kind="stable")
    return np.stack([x[order], y[order]], axis=1).astype(float), m[order]


@dataclass
class UNetPredictor:
    """Run a :class:`UNetCounter` over whole movies (tiled, blended)."""

    model: UNetCounter
    device: str = "auto"
    stride: int = 32
    batch: int = 8
    roi_radius: Optional[float] = None
    last_timing: dict = field(default_factory=dict)

    @classmethod
    def from_file(cls, path: str | Path, device: str = "auto", **kw) -> "UNetPredictor":
        return cls(UNetCounter.load(path), device=device, **kw)

    @property
    def config(self):
        return self.model.config

    def _radius(self) -> float:
        return float(self.roi_radius if self.roi_radius is not None else self.config.norm.get("roi_radius", 300))

    def density_maps(self, normed: np.ndarray, box: Tuple[int, int, int, int], progress=None, is_cancelled=None
                     ) -> np.ndarray:
        """Blended density maps over ``box = (x0, y0, x1, y1)`` of a normalised ``(T, H, W)`` stack.

        Returns ``(F, H, W)`` phages per pixel, with ``F`` = frames (3-D) or 1.
        """
        import torch

        cfg = self.config
        dev = resolve_device(self.device)
        net = self.model.network(dev)
        P = cfg.patch
        T, H, W = normed.shape
        pad_y, pad_x = max(0, P - H), max(0, P - W)
        if pad_y or pad_x:
            normed = np.pad(normed, ((0, 0), (0, pad_y), (0, pad_x)))
        x0, y0, x1, y1 = box
        x1, y1 = max(x1, x0 + P), max(y1, y0 + P)
        x0, y0 = max(0, min(x0, normed.shape[2] - P)), max(0, min(y0, normed.shape[1] - P))
        x1, y1 = min(x1, normed.shape[2]), min(y1, normed.shape[1])
        tiles = [(ty, tx) for ty in _tile_starts(y0, y1, P, self.stride) for tx in _tile_starts(x0, x1, P, self.stride)]
        nf = T if cfg.mode == "3d" else 1
        acc = np.zeros((nf,) + normed.shape[1:], np.float32)
        wacc = np.zeros(normed.shape[1:], np.float32)
        w = _blend_window(P)
        use_amp = dev.startswith("cuda")
        for b in range(0, len(tiles), self.batch):
            if is_cancelled is not None and is_cancelled():
                raise InterruptedError("cancelled")
            chunk = tiles[b : b + self.batch]
            x = np.stack([model_input(normed[:, ty : ty + P, tx : tx + P], cfg.mode) for ty, tx in chunk])
            with torch.no_grad(), torch.autocast("cuda", dtype=torch.float16, enabled=use_amp):
                out = net(torch.from_numpy(x).to(dev)).float().cpu().numpy() / cfg.alpha
            out = out.reshape(len(chunk), nf, P, P)
            for (ty, tx), o in zip(chunk, out):
                acc[:, ty : ty + P, tx : tx + P] += o * w
                wacc[ty : ty + P, tx : tx + P] += w
            if progress is not None:
                progress(min(len(tiles), b + self.batch), len(tiles))
        dens = np.where(wacc > 0, acc / np.maximum(wacc, 1e-12), 0.0).astype(np.float32)
        return dens[:, :H, :W]

    def count_movie(self, stack: np.ndarray, roi: Optional[Tuple[float, float, float]] = None,
                    normalized: bool = False, bounds: Optional[Tuple[float, float]] = None,
                    progress=None, is_cancelled=None) -> MovieCount:
        """Count phages in a ``(T, H, W)`` movie (or ``(H, W)`` image).

        ``roi`` is ``(cx, cy, r)``; default: the centred circle of radius 300 px
        (or the largest that fits). With ``normalized`` the stack is used as is.
        """
        t0 = time.perf_counter()
        s = np.asarray(stack, np.float32)
        if s.ndim == 2:
            s = s[None]
        cfg = self.config
        roi = tuple(roi) if roi is not None else roi_geometry(s.shape[-2:], self._radius())
        if normalized:
            normed = s
            bnd = bounds or (0.0, 1.0)
        else:
            normed, bnd = normalize_stack(s, roi=roi, p_high=float(cfg.norm.get("p_high", 99.99)))
        if cfg.mode == "3d":
            normed = resample_frames(normed, cfg.frames)
        cx, cy, r = roi
        H, W = normed.shape[-2:]
        box = (int(np.floor(cx - r)), int(np.floor(cy - r)), int(np.ceil(cx + r)) + 1, int(np.ceil(cy + r)) + 1)
        box = (max(0, box[0]), max(0, box[1]), min(W, box[2]), min(H, box[3]))
        dens = self.density_maps(normed, box, progress=progress, is_cancelled=is_cancelled)
        m = roi_mask((H, W), cx, cy, r)
        per_frame = dens[:, m].sum(axis=1)
        mean_map = dens.mean(axis=0)
        xy, mass = find_peaks(mean_map, m, threshold=self.model.peak_threshold)
        dt = time.perf_counter() - t0
        self.last_timing = {"seconds": dt}
        return MovieCount(count=float(per_frame.mean()), count_per_frame=per_frame, density=mean_map, points_xy=xy,
                          point_mass=mass, roi=(float(cx), float(cy), float(r)), bounds=bnd, seconds=dt,
                          info={"mode": cfg.mode, "stride": self.stride})


# --------------------------------------------------------------------------- assist-panel adapter
@dataclass
class UNetSuggestionModel:
    """U-Net density peaks behind the same interface as the other suggestion models."""

    model_path: str = ""
    device: str = "auto"
    model_name: str = "unet_counter"
    predictor: Optional[UNetPredictor] = None
    last_timing: dict = field(default_factory=dict)
    last_count: Optional[MovieCount] = None

    def __post_init__(self) -> None:
        if self.predictor is None and self.model_path:
            self.predictor = UNetPredictor.from_file(self.model_path, device=self.device)

    @classmethod
    def from_file(cls, path: str | Path, device: str = "auto") -> "UNetSuggestionModel":
        return cls(model_path=str(path), device=device)

    @property
    def threshold(self) -> float:
        return float(self.predictor.model.peak_threshold) if self.predictor else 0.3

    def _roi(self, shape_hw, roi_shape: str, roi_rect) -> Optional[Tuple[float, float, float]]:
        if str(roi_shape or "none") == "circle":
            x, y, w, h = (float(v) for v in roi_rect)
            if w > 0 and h > 0:
                return (x + w / 2, y + h / 2, min(w, h) / 2)
        return None

    def _rows(self, res: MovieCount, *, image_id, image_name, t, z, label, modality, threshold_min_score, roi_id):
        from phage_annotator.core.annotation import PointSuggestion

        rows = []
        for (x, y), m in zip(res.points_xy, res.point_mass):
            score = float(min(1.0, m))
            if score < float(threshold_min_score):
                continue
            rows.append(PointSuggestion(
                image_id=image_id, image_name=image_name, t=int(t), z=int(z), y=float(y), x=float(x), score=score,
                label=label, source_model=self.model_name, source_modality=modality,
                scale_sigma=float(self.predictor.config.sigma), psf_radius=3.0, roi_id=roi_id,
                uncertainty_score=float(1.0 - min(1.0, abs(2.0 * score - 1.0))), uncertainty_reason="",
                score_components={"density_mass": float(m)},
                meta={"roi_count": res.count, "model_threshold": self.threshold},
            ))
        return rows

    def predict(self, image_slice, *, image_id, image_name, t, z, label, strategy="raw", threshold_min_score=0.0,
                roi_id=None, roi_shape="none", roi_rect=(0.0, 0.0, 0.0, 0.0)):
        arr = np.asarray(image_slice, np.float32)
        if arr.ndim != 2 or arr.size == 0:
            return []
        res = self.predictor.count_movie(arr, roi=self._roi(arr.shape, roi_shape, roi_rect))
        self.last_count, self.last_timing = res, {"seconds": res.seconds}
        return self._rows(res, image_id=image_id, image_name=image_name, t=t, z=z, label=label, modality="plane",
                          threshold_min_score=threshold_min_score, roi_id=roi_id)

    def predict_from_stack(self, image_stack, *, image_id, image_name, label, z_frame=0, strategy="raw",
                           threshold_min_score=0.0, roi_id=None, roi_shape="none", roi_rect=(0.0, 0.0, 0.0, 0.0),
                           refine_from_stack=True):
        stack = np.asarray(image_stack, np.float32)
        if stack.ndim != 3 or stack.size == 0:
            return []
        res = self.predictor.count_movie(stack, roi=self._roi(stack.shape[-2:], roi_shape, roi_rect))
        self.last_count, self.last_timing = res, {"seconds": res.seconds}
        return self._rows(res, image_id=image_id, image_name=image_name, t=0, z=z_frame, label=label,
                          modality="stack", threshold_min_score=threshold_min_score, roi_id=roi_id)
