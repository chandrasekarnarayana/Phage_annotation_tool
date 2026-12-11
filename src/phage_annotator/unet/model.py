"""U-Net counter from the thesis (section 4.2), ported from the original Keras code to PyTorch.

Encoder: five double-convolution blocks (conv -> ReLU -> BatchNorm, twice) with
``f, 2f, 4f, 8f, 16f`` filters; pooling 2, 2, 4, 4 in space (and 2 along time in
the 3-D model). The decoder mirrors it with skip connections and ends in a
1x1(x1) convolution with ReLU: the density map ``D``. The count is
``sum(D) / alpha`` (``alpha = 100``), so the training target map is the
Gaussian ground truth multiplied by ``alpha``.

Input modes (section 4.2.1):

* ``3d``   - the whole stack ``(T, H, W)`` with 3-D convolutions; one map and count per frame
* ``2.5d`` - the temporal mean of the stack
* ``2.5d-ms`` - temporal mean and standard deviation as two channels (figure 4.8)
* ``2d``   - a single frame
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, Optional

import numpy as np

MODEL_FORMAT = "phage-unet-counter-v1"
MODES = ("3d", "2.5d", "2.5d-ms", "2d")


@dataclass
class UNetConfig:
    mode: str = "3d"
    features: int = 32
    alpha: float = 100.0
    patch: int = 64
    frames: int = 20  # frames per movie the 3-D model is trained on
    sigma: float = 2.0  # px, Gaussian of the ground-truth density
    norm: Dict = field(default_factory=lambda: {"method": "roi_min_p99.99", "p_high": 99.99, "roi_radius": 300})

    @property
    def in_channels(self) -> int:
        return 2 if self.mode == "2.5d-ms" else 1

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "UNetConfig":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


def model_input(stack: np.ndarray, mode: str, frame: Optional[int] = None) -> np.ndarray:
    """Turn a normalised ``(T, H, W)`` stack (or a batch ``(B, T, H, W)``) into network channels.

    Returns ``(C, H, W)`` for 2-D modes and ``(1, T, H, W)`` for ``3d`` (with a
    leading batch axis when the input had one).
    """
    a = np.asarray(stack, np.float32)
    batched = a.ndim == 4
    if not batched:
        a = a[None]
    if mode == "3d":
        out = a[:, None]
    elif mode == "2.5d":
        out = a.mean(axis=1, keepdims=True)
    elif mode == "2.5d-ms":
        out = np.concatenate([a.mean(axis=1, keepdims=True), a.std(axis=1, keepdims=True)], axis=1)
    elif mode == "2d":
        f = a.shape[1] // 2 if frame is None else int(frame)
        out = a[:, f : f + 1]
    else:
        raise ValueError(f"unknown mode {mode!r}; expected one of {MODES}")
    return out if batched else out[0]


def build_unet(cfg: UNetConfig):
    """The network as a ``torch.nn.Module`` (imports torch lazily)."""
    import torch
    import torch.nn as nn
    import torch.nn.functional as F

    three_d = cfg.mode == "3d"
    Conv = nn.Conv3d if three_d else nn.Conv2d
    BN = nn.BatchNorm3d if three_d else nn.BatchNorm2d
    Pool = nn.MaxPool3d if three_d else nn.MaxPool2d
    # (T, H, W) pool sizes of the Keras model: (2,2,2), (2,2,2), (2,4,4), (2,4,4)
    pools = [(2, 2, 2), (2, 2, 2), (2, 4, 4), (2, 4, 4)] if three_d else [2, 2, 4, 4]

    def block(cin, cout):
        k = 3
        return nn.Sequential(
            Conv(cin, cout, k, padding=1), nn.ReLU(inplace=True), BN(cout),
            Conv(cout, cout, k, padding=1), nn.ReLU(inplace=True), BN(cout),
        )

    class UNet(nn.Module):
        def __init__(self):
            super().__init__()
            f = cfg.features
            ch = [f, 2 * f, 4 * f, 8 * f, 16 * f]
            self.enc = nn.ModuleList([block(cfg.in_channels, ch[0])] + [block(ch[i], ch[i + 1]) for i in range(4)])
            self.pools = nn.ModuleList([Pool(p, ceil_mode=True) for p in pools])
            self.dec = nn.ModuleList([block(ch[i + 1] + ch[i], ch[i]) for i in (3, 2, 1, 0)])
            self.head = Conv(ch[0], 1, 1)
            for m in self.modules():
                if isinstance(m, (nn.Conv2d, nn.Conv3d)):
                    nn.init.kaiming_normal_(m.weight, nonlinearity="relu")
                    nn.init.zeros_(m.bias)

        def encoder_parameters(self):
            return list(self.enc.parameters())

        def decoder_parameters(self):
            return list(self.dec.parameters()) + list(self.head.parameters())

        def forward(self, x):
            skips = []
            for i, enc in enumerate(self.enc):
                x = enc(x)
                if i < 4:
                    skips.append(x)
                    x = self.pools[i](x)
            for dec, skip in zip(self.dec, reversed(skips)):
                x = F.interpolate(x, size=skip.shape[2:], mode="nearest")
                x = dec(torch.cat([x, skip], dim=1))
            return F.relu(self.head(x))  # density map * alpha

    return UNet()


def counts_from_map(dmap, alpha: float):
    """Per-frame counts ``(B, T)`` (3-D) or ``(B, 1)`` (2-D) from a network output map."""
    return dmap.sum(dim=(-1, -2)).flatten(1) / alpha


@dataclass
class UNetCounter:
    """A trained network: configuration, weights and evaluation record."""

    config: UNetConfig
    state_dict: dict
    metrics: dict = field(default_factory=dict)
    info: dict = field(default_factory=dict)
    peak_threshold: float = 0.3  # integrated density (phages) a local maximum needs to become a point
    _net: object = None
    _device: str = "cpu"

    def network(self, device: str = "cpu"):
        import torch

        if self._net is None or self._device != device:
            net = build_unet(self.config)
            net.load_state_dict({k: torch.as_tensor(v) for k, v in self.state_dict.items()})
            self._net = net.to(device).eval()
            self._device = device
        return self._net

    def save(self, path: str | Path) -> Path:
        """Write a ``.pt`` file loadable with ``torch.load(weights_only=True)``."""
        import torch

        path = Path(path)
        payload = {
            "format": MODEL_FORMAT,
            "config": json.dumps(self.config.to_dict()),
            "state_dict": {k: torch.as_tensor(v).cpu() for k, v in self.state_dict.items()},
            "peak_threshold": float(self.peak_threshold),
            "metrics": json.dumps(self.metrics),
            "info": json.dumps(self.info),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        torch.save(payload, path)
        return path

    @classmethod
    def load(cls, path: str | Path) -> "UNetCounter":
        import torch

        payload = torch.load(str(path), map_location="cpu", weights_only=True)
        if payload.get("format") != MODEL_FORMAT:
            raise ValueError(f"{path}: not a {MODEL_FORMAT} model file")
        return cls(
            config=UNetConfig.from_dict(json.loads(payload["config"])),
            state_dict=dict(payload["state_dict"]),
            peak_threshold=float(payload.get("peak_threshold", 0.3)),
            metrics=json.loads(payload["metrics"]),
            info=json.loads(payload["info"]),
        )

    @staticmethod
    def is_unet_file(path: str | Path) -> bool:
        """True when ``path`` is a U-Net counter model (cheap header check)."""
        try:
            import torch

            payload = torch.load(str(path), map_location="cpu", weights_only=True)
            return isinstance(payload, dict) and payload.get("format") == MODEL_FORMAT
        except Exception:
            return False
