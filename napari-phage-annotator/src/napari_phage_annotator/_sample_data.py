"""Synthetic sample data so every widget can be tried without real files."""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

import numpy as np


def _spots(shape: Tuple[int, int], yx: np.ndarray, amp: np.ndarray, sigma: float) -> np.ndarray:
    img = np.zeros(shape, dtype=np.float32)
    r = int(np.ceil(3 * sigma))
    for (y, x), a in zip(yx, amp):
        y0, y1 = max(0, int(y) - r), min(shape[0], int(y) + r + 1)
        x0, x1 = max(0, int(x) - r), min(shape[1], int(x) + r + 1)
        yy, xx = np.mgrid[y0:y1, x0:x1]
        img[y0:y1, x0:x1] += a * np.exp(-((yy - y) ** 2 + (xx - x) ** 2) / (2 * sigma**2))
    return img


def make_phage_timelapse(seed: int = 7) -> List[Tuple[Any, Dict[str, Any], str]]:
    """Time-lapse (T=12, 256x256) of diffraction-limited particles with bleaching, drift-free."""
    rng = np.random.default_rng(seed)
    t_len, h, w = 12, 256, 256
    n = 60
    yx = rng.uniform(12, h - 12, size=(n, 2))
    amp = rng.uniform(250, 600, size=n)
    yy, xx = np.mgrid[:h, :w]
    background = 120 + 40 * np.exp(-(((yy - h / 2) ** 2 + (xx - w / 2) ** 2) / (2 * (0.6 * h) ** 2)))
    frames = []
    for t in range(t_len):
        bleach = np.exp(-0.06 * t)
        img = background + _spots((h, w), yx, amp * bleach, 1.6)
        img = rng.poisson(np.clip(img, 0, None)).astype(np.float32)
        frames.append(img)
    stack = np.stack(frames).astype(np.uint16)
    meta = {
        "name": "phage_timelapse",
        "axis_labels": ("t", "y", "x"),
        "metadata": {"phage_has_time": True, "phage_has_z": False, "phage_sample": True},
        "contrast_limits": (100, 700),
    }
    return [(stack, meta, "image")]


def make_smlm_blinking(seed: int = 11) -> List[Tuple[Any, Dict[str, Any], str]]:
    """Blinking single-molecule movie (T=80, 128x128) for the SMLM widgets."""
    rng = np.random.default_rng(seed)
    t_len, h, w = 80, 128, 128
    n = 300
    # Emitters along a few curved filaments.
    s = rng.uniform(0, 1, n)
    k = rng.integers(0, 3, n)
    y = 20 + k * 35 + 10 * np.sin(6 * s + k)
    x = 10 + s * (w - 20)
    yx = np.stack([y, x], axis=1) + rng.normal(0, 0.3, (n, 2))
    frames = []
    for _ in range(t_len):
        on = rng.random(n) < 0.04
        img = 100 + _spots((h, w), yx[on], rng.uniform(300, 900, on.sum()), 1.3)
        frames.append(rng.poisson(img).astype(np.uint16))
    meta = {
        "name": "smlm_blinking",
        "axis_labels": ("t", "y", "x"),
        "metadata": {"phage_has_time": True, "phage_has_z": False, "phage_sample": True},
    }
    return [(np.stack(frames), meta, "image")]
