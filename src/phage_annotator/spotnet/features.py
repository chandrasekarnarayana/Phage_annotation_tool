"""Candidate detection and per-candidate features (handcrafted + DINOv3).

Pipeline for one image (usually the temporal mean of a movie):

1. :func:`detect_candidates` - high-recall local maxima of a difference of
   Gaussians, thresholded in robust z units. This replaces the hand-tuned
   rules as the *proposal* step; it is deliberately permissive.
2. :func:`handcrafted_features` - a dozen cheap measurements per candidate
   (DoG z, peak contrast against a background ring, sharpness and, when the
   movie is available, temporal persistence across frames).
3. :class:`DinoBackbone` - frozen DINOv3 ViT run on the upsampled image in
   tiles; its dense patch features are bilinearly sampled at each candidate.

An MLP (:mod:`phage_annotator.spotnet.model`) turns these into p(phage).
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Dict, Optional, Sequence, Tuple

import numpy as np
from scipy import ndimage as ndi

DEFAULT_BACKBONE = "vit_small_patch16_dinov3.lvd1689m"

HAND_FEATURE_NAMES = [
    "dog_z",
    "int_z",
    "ring_contrast",
    "peak_to_ring",
    "sharpness",
    "local_max_ratio",
    "sigma_ratio",
    "t_mean_z",
    "t_std_z",
    "t_cv",
    "t_frac_on",
    "t_max_z",
]


@dataclass
class FeatureConfig:
    """Settings shared by training and inference (stored in the model file)."""

    backbone: str = DEFAULT_BACKBONE
    upsample: int = 4  # DINO patch 16 px / 4 => one feature every 4 image px
    tile_px: int = 128  # tile size in image px (before upsampling)
    overlap_px: int = 16
    zmax: float = 25.0  # robust-z value mapped to white for the DINO input
    sigma: float = 1.5  # expected spot sigma (px)
    candidate_z: float = 2.5  # DoG robust-z threshold for proposals
    min_distance: int = 3  # px between proposals
    border_px: int = 3
    use_dino: bool = True
    dino_norm: str = "image"  # z-score DINO features over each image's candidates ("none" to disable)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "FeatureConfig":
        known = {k: v for k, v in dict(d or {}).items() if k in cls.__dataclass_fields__}
        return cls(**known)


# --------------------------------------------------------------------------- normalisation
def robust_stats(img: np.ndarray) -> Tuple[float, float]:
    """Median and MAD-based sigma of an image."""
    v = np.asarray(img, dtype=np.float32)
    med = float(np.median(v))
    mad = float(np.median(np.abs(v - med))) * 1.4826
    return med, max(mad, 1e-6)


def robust_z(img: np.ndarray) -> np.ndarray:
    med, sd = robust_stats(img)
    return (np.asarray(img, dtype=np.float32) - med) / sd


def dino_input(img: np.ndarray, zmax: float) -> np.ndarray:
    """Map an image to [0, 1] in robust-z units (crop-size and exposure invariant)."""
    z = robust_z(ndi.gaussian_filter(np.asarray(img, dtype=np.float32), 0.7))
    return np.clip((z + 3.0) / (3.0 + float(zmax)), 0.0, 1.0).astype(np.float32)


# --------------------------------------------------------------------------- candidates
def dog_image(img: np.ndarray, sigma: float) -> np.ndarray:
    img = np.asarray(img, dtype=np.float32)
    return ndi.gaussian_filter(img, sigma) - ndi.gaussian_filter(img, 1.6 * sigma)


def detect_candidates(
    img: np.ndarray,
    cfg: FeatureConfig,
    region: Optional[Tuple[int, int, int, int]] = None,
) -> np.ndarray:
    """High-recall spot proposals as an ``(N, 2)`` int array of (x, y).

    ``region`` = (x0, y0, x1, y1) restricts proposals (e.g. to the annotated crop).
    """
    dog = dog_image(img, cfg.sigma)
    med, sd = robust_stats(dog if region is None else dog[region[1] : region[3], region[0] : region[2]])
    z = (dog - med) / sd
    size = 2 * int(cfg.min_distance) + 1
    peaks = (z == ndi.maximum_filter(z, size=size)) & (z > float(cfg.candidate_z))
    b = int(cfg.border_px)
    peaks[:b, :] = peaks[-b:, :] = False
    peaks[:, :b] = peaks[:, -b:] = False
    if region is not None:
        x0, y0, x1, y1 = region
        mask = np.zeros_like(peaks)
        mask[max(0, y0) : max(0, y1), max(0, x0) : max(0, x1)] = True
        peaks &= mask
    yy, xx = np.nonzero(peaks)
    return np.stack([xx, yy], axis=1).astype(np.int64) if len(xx) else np.zeros((0, 2), np.int64)


# --------------------------------------------------------------------------- handcrafted features
def _ring_kernel(r_in: float = 4.0, r_out: float = 7.0) -> np.ndarray:
    r = int(math.ceil(r_out))
    y, x = np.mgrid[-r : r + 1, -r : r + 1]
    d = np.hypot(x, y)
    k = ((d >= r_in) & (d <= r_out)).astype(np.float32)
    return k / k.sum()


def _sample(img: np.ndarray, xy: np.ndarray) -> np.ndarray:
    xi = np.clip(np.round(xy[:, 0]).astype(int), 0, img.shape[1] - 1)
    yi = np.clip(np.round(xy[:, 1]).astype(int), 0, img.shape[0] - 1)
    return img[yi, xi]


def handcrafted_features(
    mean_img: np.ndarray,
    xy: np.ndarray,
    cfg: FeatureConfig,
    stack: Optional[np.ndarray] = None,
) -> np.ndarray:
    """``(N, len(HAND_FEATURE_NAMES))`` float32 features at candidate positions."""
    xy = np.asarray(xy, dtype=float).reshape(-1, 2)
    n = len(xy)
    out = np.zeros((n, len(HAND_FEATURE_NAMES)), np.float32)
    if n == 0:
        return out
    img = np.asarray(mean_img, dtype=np.float32)
    _, noise = robust_stats(img - ndi.gaussian_filter(img, 3.0))
    sm = ndi.gaussian_filter(img, cfg.sigma)
    ring_k = _ring_kernel()
    ring_mean = ndi.convolve(img, ring_k, mode="reflect")
    ring_sq = ndi.convolve(img * img, ring_k, mode="reflect")
    ring_std = np.sqrt(np.maximum(ring_sq - ring_mean**2, 1e-6))
    dog = dog_image(img, cfg.sigma)
    dmed, dsd = robust_stats(dog)
    imed, isd = robust_stats(sm)
    lap = -ndi.gaussian_laplace(img, cfg.sigma)
    wide = ndi.gaussian_filter(img, 2.5 * cfg.sigma)
    lmax = ndi.maximum_filter(sm, size=5)

    peak = _sample(sm, xy)
    ring_m = _sample(ring_mean, xy)
    out[:, 0] = (_sample(dog, xy) - dmed) / dsd
    out[:, 1] = (peak - imed) / isd
    out[:, 2] = (peak - ring_m) / (_sample(ring_std, xy) + noise)
    out[:, 3] = peak / (np.abs(ring_m) + 1e-6)
    out[:, 4] = _sample(lap, xy) / (np.abs(peak - ring_m) + noise)
    out[:, 5] = peak / (_sample(lmax, xy) + 1e-6)
    out[:, 6] = (_sample(wide, xy) - ring_m) / (np.abs(peak - ring_m) + noise)

    if stack is not None and np.asarray(stack).ndim == 3 and stack.shape[0] > 1:
        st = np.asarray(stack, dtype=np.float32)
        xi = np.clip(np.round(xy[:, 0]).astype(int), 0, img.shape[1] - 1)
        yi = np.clip(np.round(xy[:, 1]).astype(int), 0, img.shape[0] - 1)
        sig = np.empty((st.shape[0], n), np.float32)
        for t in range(st.shape[0]):
            f = st[t]
            spot = ndi.uniform_filter(f, size=3)[yi, xi]
            bg = ndi.convolve(f, ring_k, mode="reflect")[yi, xi]
            sig[t] = spot - bg
        frame_noise = max(robust_stats(st[0] - ndi.gaussian_filter(st[0], 3.0))[1], 1e-6) / 3.0
        m = sig.mean(axis=0)
        s = sig.std(axis=0)
        out[:, 7] = m / frame_noise
        out[:, 8] = s / frame_noise
        out[:, 9] = s / (np.abs(m) + frame_noise)
        out[:, 10] = (sig > 2.0 * frame_noise).mean(axis=0)
        out[:, 11] = sig.max(axis=0) / frame_noise
    return np.nan_to_num(out, nan=0.0, posinf=1e3, neginf=-1e3).astype(np.float32)


# --------------------------------------------------------------------------- DINOv3
def resolve_device(device: str = "auto") -> str:
    import torch

    if device and device != "auto":
        return device
    if torch.cuda.is_available():
        return "cuda"
    if getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


class DinoBackbone:
    """Frozen DINOv3 ViT (via timm) producing dense features for 2-D images."""

    _cache: Dict[Tuple[str, str], "DinoBackbone"] = {}

    def __init__(self, name: str = DEFAULT_BACKBONE, device: str = "auto") -> None:
        import timm
        import torch

        self.name = name
        self.device = resolve_device(device)
        self.model = timm.create_model(name, pretrained=True, num_classes=0, dynamic_img_size=True)
        self.model.eval().to(self.device)
        self.half = self.device == "cuda"
        if self.half:
            self.model.half()
        cfg = self.model.pretrained_cfg
        self.mean = torch.tensor(cfg.get("mean", (0.485, 0.456, 0.406)), device=self.device).view(1, 3, 1, 1)
        self.std = torch.tensor(cfg.get("std", (0.229, 0.224, 0.225)), device=self.device).view(1, 3, 1, 1)
        self.patch = int(self.model.patch_embed.patch_size[0])
        self.dim = int(self.model.num_features)
        self.prefix = int(getattr(self.model, "num_prefix_tokens", 1))

    @classmethod
    def get(cls, name: str = DEFAULT_BACKBONE, device: str = "auto") -> "DinoBackbone":
        key = (name, resolve_device(device))
        if key not in cls._cache:
            cls._cache[key] = cls(name, device)
        return cls._cache[key]

    def dense_features(self, img01: np.ndarray, cfg: FeatureConfig, batch: int = 1):
        """Dense features ``(C, Hp/s, Wp/s)`` (float16 CPU tensor) and the stride ``s`` in image px."""
        import torch
        import torch.nn.functional as F

        u = int(cfg.upsample)
        if self.patch % u:
            raise ValueError(f"upsample {u} must divide the patch size {self.patch}")
        s = self.patch // u
        tile = int(math.ceil(cfg.tile_px / s) * s)
        ov = int(math.ceil(cfg.overlap_px / s) * s)
        h, w = img01.shape
        hp, wp = int(math.ceil(h / tile) * tile), int(math.ceil(w / tile) * tile)
        padded = np.pad(img01, ((ov, hp - h + ov), (ov, wp - w + ov)), mode="reflect")
        out = torch.zeros((self.dim, hp // s, wp // s), dtype=torch.float16)
        coords = [(ty, tx) for ty in range(0, hp, tile) for tx in range(0, wp, tile)]
        c0, c1 = ov // s, (ov + tile) // s
        g = (tile + 2 * ov) * u // self.patch
        with torch.no_grad():
            for i in range(0, len(coords), batch):
                chunk = coords[i : i + batch]
                crops = np.stack([padded[ty : ty + tile + 2 * ov, tx : tx + tile + 2 * ov] for ty, tx in chunk])
                x = torch.from_numpy(crops).to(self.device)[:, None].float()
                x = F.interpolate(x, scale_factor=u, mode="bilinear", align_corners=False).repeat(1, 3, 1, 1)
                x = (x - self.mean) / self.std
                if self.half:
                    x = x.half()
                tok = self.model.forward_features(x)[:, self.prefix :, :]
                fm = tok.transpose(1, 2).reshape(len(chunk), self.dim, g, g)[:, :, c0:c1, c0:c1]
                fm = fm.float().cpu().half()
                for (ty, tx), f in zip(chunk, fm):
                    out[:, ty // s : ty // s + tile // s, tx // s : tx // s + tile // s] = f
        return out, s, (hp, wp)

    def sample(self, fmap, stride: int, padded_hw: Tuple[int, int], xy: np.ndarray) -> np.ndarray:
        """Bilinearly sample ``fmap`` at image positions ``xy`` -> ``(N, C)`` float32."""
        import torch
        import torch.nn.functional as F

        if len(xy) == 0:
            return np.zeros((0, self.dim), np.float32)
        hp, wp = padded_hw
        gx = (np.asarray(xy[:, 0], np.float32) + 0.5) / wp * 2 - 1
        gy = (np.asarray(xy[:, 1], np.float32) + 0.5) / hp * 2 - 1
        grid = torch.from_numpy(np.stack([gx, gy], axis=1)).view(1, -1, 1, 2)
        v = F.grid_sample(fmap[None].float(), grid, mode="bilinear", align_corners=False)
        return v[0, :, :, 0].T.numpy().astype(np.float32)


def dino_features(
    img: np.ndarray,
    xy: np.ndarray,
    cfg: FeatureConfig,
    region: Optional[Tuple[int, int, int, int]] = None,
    device: str = "auto",
) -> np.ndarray:
    """DINOv3 features at ``xy``; only the bounding box of ``region`` (+ context) is encoded."""
    bb = DinoBackbone.get(cfg.backbone, device)
    h, w = img.shape
    pad = 32
    if region is not None:
        x0, y0 = max(0, region[0] - pad), max(0, region[1] - pad)
        x1, y1 = min(w, region[2] + pad), min(h, region[3] + pad)
    elif len(xy):
        x0, y0 = max(0, int(xy[:, 0].min()) - pad), max(0, int(xy[:, 1].min()) - pad)
        x1, y1 = min(w, int(xy[:, 0].max()) + pad + 1), min(h, int(xy[:, 1].max()) + pad + 1)
    else:
        return np.zeros((0, bb.dim), np.float32)
    sub = dino_input(img[y0:y1, x0:x1], cfg.zmax)
    fmap, stride, padded = bb.dense_features(sub, cfg)
    local = np.asarray(xy, np.float32) - np.array([x0, y0], np.float32)
    return bb.sample(fmap, stride, padded, local)


def normalize_dino(dino: np.ndarray, cfg: FeatureConfig) -> np.ndarray:
    """Per-image standardisation of DINO features (removes per-movie shifts from illumination/channel).

    Each feature is z-scored over the image's candidates; applied identically in
    training, fine-tuning and inference.
    """
    d = np.asarray(dino, np.float32)
    if cfg.dino_norm != "image" or d.ndim != 2 or len(d) < 2 or d.shape[1] == 0:
        return d
    return (d - d.mean(axis=0)) / (d.std(axis=0) + 1e-3)


@dataclass
class CandidateSet:
    """Candidates and their features for one image."""

    xy: np.ndarray
    hand: np.ndarray
    dino: np.ndarray
    meta: dict = field(default_factory=dict)


def extract(
    mean_img: np.ndarray,
    cfg: FeatureConfig,
    *,
    stack: Optional[np.ndarray] = None,
    region: Optional[Tuple[int, int, int, int]] = None,
    extra_xy: Optional[np.ndarray] = None,
    device: str = "auto",
) -> CandidateSet:
    """Detect candidates (plus optional ``extra_xy``) and compute all features."""
    xy = detect_candidates(mean_img, cfg, region)
    if extra_xy is not None and len(extra_xy):
        xy = np.concatenate([xy, np.round(np.asarray(extra_xy, float)).astype(np.int64)], axis=0)
    hand = handcrafted_features(mean_img, xy, cfg, stack)
    if cfg.use_dino:
        dino = normalize_dino(dino_features(mean_img, xy, cfg, region, device), cfg)
    else:
        dino = np.zeros((len(xy), 0), np.float32)
    return CandidateSet(xy=xy.astype(np.float32), hand=hand, dino=dino)


def match_points(pred_xy: np.ndarray, gt_xy: np.ndarray, radius: float = 3.0) -> Tuple[np.ndarray, np.ndarray]:
    """One-to-one matching within ``radius`` (Hungarian). Returns (pred_idx, gt_idx) of matches."""
    from scipy.optimize import linear_sum_assignment
    from scipy.spatial import cKDTree

    pred_xy = np.asarray(pred_xy, float).reshape(-1, 2)
    gt_xy = np.asarray(gt_xy, float).reshape(-1, 2)
    if not len(pred_xy) or not len(gt_xy):
        return np.zeros(0, int), np.zeros(0, int)
    tree = cKDTree(gt_xy)
    pairs = tree.query_ball_point(pred_xy, r=radius)
    rows = sorted({i for i, js in enumerate(pairs) if js})
    cols = sorted({j for js in pairs for j in js})
    if not rows:
        return np.zeros(0, int), np.zeros(0, int)
    ri = {r: k for k, r in enumerate(rows)}
    ci = {c: k for k, c in enumerate(cols)}
    cost = np.full((len(rows), len(cols)), 1e6)
    for i in rows:
        for j in pairs[i]:
            cost[ri[i], ci[j]] = np.hypot(*(pred_xy[i] - gt_xy[j]))
    r, c = linear_sum_assignment(cost)
    ok = cost[r, c] <= radius
    return np.array(rows)[r[ok]], np.array(cols)[c[ok]]


def detection_scores(pred_xy: np.ndarray, gt_xy: np.ndarray, radius: float = 3.0) -> Dict[str, float]:
    """Precision/recall/F1 with one-to-one matching."""
    pi, _ = match_points(pred_xy, gt_xy, radius)
    tp = len(pi)
    fp = len(pred_xy) - tp
    fn = len(gt_xy) - tp
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return {"tp": tp, "fp": fp, "fn": fn, "precision": p, "recall": r, "f1": f}
