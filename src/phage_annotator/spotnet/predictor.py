"""Suggestion-model adapter: DINOv3 + MLP spot classifier behind the assist interface."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np

from phage_annotator.core.annotation import PointSuggestion
from phage_annotator.spotnet import features as F
from phage_annotator.spotnet.features import HAND_FEATURE_NAMES
from phage_annotator.spotnet.model import SpotNet


def _roi_region(shape_hw, roi_shape: str, roi_rect) -> Optional[Tuple[int, int, int, int]]:
    if str(roi_shape or "none") == "none":
        return None
    x, y, w, h = (float(v) for v in roi_rect)
    if w <= 0 or h <= 0:
        return None
    H, W = shape_hw
    return (max(0, int(x)), max(0, int(y)), min(W, int(np.ceil(x + w))), min(H, int(np.ceil(y + h))))


def _in_roi(xy: np.ndarray, roi_shape: str, roi_rect) -> np.ndarray:
    if str(roi_shape or "none") != "circle":
        return np.ones(len(xy), bool)
    x, y, w, h = (float(v) for v in roi_rect)
    cx, cy, rx, ry = x + w / 2, y + h / 2, max(w / 2, 1e-6), max(h / 2, 1e-6)
    return ((xy[:, 0] - cx) / rx) ** 2 + ((xy[:, 1] - cy) / ry) ** 2 <= 1.0


@dataclass
class DinoMLPSuggestionModel:
    """Propose spots with a DoG detector and score them with DINOv3 features + an MLP.

    Same call signature as :class:`LocalPeakSuggestionModel` (``predict`` for a
    plane, ``predict_from_stack`` for a T/Z stack, which is what the model was
    trained on: candidates on the temporal mean, temporal features from the stack).
    ``score`` is the MLP probability that the candidate is a phage.
    """

    model_path: str = ""
    device: str = "auto"
    min_distance_px: int = 3
    model_name: str = "dinov3_mlp"
    net: Optional[SpotNet] = None
    last_timing: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.net is None and self.model_path:
            self.net = SpotNet.load(self.model_path)
        if self.net is not None:
            self.min_distance_px = int(self.net.config.min_distance)

    @classmethod
    def from_file(cls, path: str | Path, device: str = "auto") -> "DinoMLPSuggestionModel":
        return cls(model_path=str(path), device=device)

    @property
    def threshold(self) -> float:
        return float(self.net.threshold) if self.net is not None else 0.5

    def score_image(
        self,
        mean_img: np.ndarray,
        stack: Optional[np.ndarray] = None,
        region: Optional[Tuple[int, int, int, int]] = None,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Return candidate ``xy``, probabilities and handcrafted features for one image."""
        if self.net is None:
            raise RuntimeError("No DINOv3+MLP model loaded")
        import time

        t0 = time.perf_counter()
        cs = F.extract(mean_img, self.net.config, stack=stack, region=region, device=self.device)
        t1 = time.perf_counter()
        dev = F.resolve_device(self.device)
        p = self.net.predict_proba(cs.hand, cs.dino, device=dev)
        self.last_timing = {"features_s": t1 - t0, "mlp_s": time.perf_counter() - t1, "candidates": int(len(cs.xy))}
        return cs.xy, p, cs.hand

    def _suggestions(self, xy, p, hand, *, image_id, image_name, t, z, label, source_modality,
                     threshold_min_score, roi_id) -> List[PointSuggestion]:
        rows: List[PointSuggestion] = []
        for (x, y), prob, h in zip(xy, p, hand):
            if float(prob) < float(threshold_min_score):
                continue
            comps = {"p_phage": float(prob)}
            comps.update({k: float(v) for k, v in zip(HAND_FEATURE_NAMES, h)})
            rows.append(PointSuggestion(
                image_id=image_id, image_name=image_name, t=int(t), z=int(z), y=float(y), x=float(x),
                score=float(prob), label=label, source_model=self.model_name, source_modality=source_modality,
                scale_sigma=float(self.net.config.sigma), psf_radius=float(self.min_distance_px), roi_id=roi_id,
                uncertainty_score=float(1.0 - abs(2.0 * float(prob) - 1.0)),
                uncertainty_reason="near decision boundary" if abs(float(prob) - self.threshold) < 0.15 else "",
                score_components=comps,
                meta={"generator_score": float(prob), "model_threshold": self.threshold},
            ))
        rows.sort(key=lambda s: (-s.score, s.y, s.x))
        return rows

    def predict(
        self,
        image_slice: np.ndarray,
        *,
        image_id: int,
        image_name: str,
        t: int,
        z: int,
        label: str,
        strategy: str = "raw",
        threshold_min_score: float = 0.0,
        roi_id: str | None = None,
        roi_shape: str = "none",
        roi_rect: tuple = (0.0, 0.0, 0.0, 0.0),
    ) -> List[PointSuggestion]:
        """Score one 2-D plane (no temporal features)."""
        arr = np.asarray(image_slice, dtype=np.float32)
        if arr.ndim != 2 or arr.size == 0:
            return []
        xy, p, hand = self.score_image(arr, None, _roi_region(arr.shape, roi_shape, roi_rect))
        keep = _in_roi(xy, roi_shape, roi_rect)
        return self._suggestions(xy[keep], p[keep], hand[keep], image_id=image_id, image_name=image_name, t=t, z=z,
                                 label=label, source_modality="plane", threshold_min_score=threshold_min_score,
                                 roi_id=roi_id)

    def predict_from_stack(
        self,
        image_stack: np.ndarray,
        *,
        image_id: int,
        image_name: str,
        label: str,
        z_frame: int = 0,
        strategy: str = "raw",
        threshold_min_score: float = 0.0,
        roi_id: str | None = None,
        roi_shape: str = "none",
        roi_rect: tuple = (0.0, 0.0, 0.0, 0.0),
        refine_from_stack: bool = True,
    ) -> List[PointSuggestion]:
        """Detect on the temporal mean and add temporal features from the stack."""
        stack = np.asarray(image_stack, dtype=np.float32)
        if stack.ndim != 3 or stack.size == 0:
            return []
        mean = stack.mean(axis=0)
        xy, p, hand = self.score_image(mean, stack if refine_from_stack else None,
                                       _roi_region(mean.shape, roi_shape, roi_rect))
        keep = _in_roi(xy, roi_shape, roi_rect)
        return self._suggestions(xy[keep], p[keep], hand[keep], image_id=image_id, image_name=image_name, t=0,
                                 z=z_frame, label=label, source_modality="mean_stack",
                                 threshold_min_score=threshold_min_score, roi_id=roi_id)
