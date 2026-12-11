"""MLP head over DINOv3 + handcrafted candidate features, and its model file."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np

from phage_annotator.spotnet.features import HAND_FEATURE_NAMES, FeatureConfig

MODEL_FORMAT = "phage-spotnet-v1"


def build_mlp(in_dim: int, hidden: Sequence[int] = (64,), dropout: float = 0.5):
    """LayerNorm -> [Linear -> GELU -> Dropout]* -> Linear(1) (logit). Defaults chosen by grouped CV."""
    import torch.nn as nn

    layers: List[nn.Module] = [nn.LayerNorm(in_dim)]
    d = in_dim
    for h in hidden:
        layers += [nn.Linear(d, h), nn.GELU(), nn.Dropout(dropout)]
        d = h
    layers.append(nn.Linear(d, 1))
    return nn.Sequential(*layers)


@dataclass
class SpotNet:
    """Trained classifier: feature config, input standardisation and MLP weights."""

    config: FeatureConfig
    hand_mean: np.ndarray
    hand_std: np.ndarray
    state_dict: dict
    hidden: tuple = (64,)
    dropout: float = 0.5
    threshold: float = 0.5
    metrics: dict = field(default_factory=dict)
    info: dict = field(default_factory=dict)
    _net: object = None
    _device: str = "cpu"

    @property
    def in_dim(self) -> int:
        dino = 0 if not self.config.use_dino else int(self.info.get("dino_dim", 384))
        return dino + len(HAND_FEATURE_NAMES)

    def inputs(self, hand: np.ndarray, dino: np.ndarray) -> np.ndarray:
        h = (np.asarray(hand, np.float32) - self.hand_mean) / self.hand_std
        h = np.clip(h, -10, 10)
        if self.config.use_dino:
            return np.concatenate([np.asarray(dino, np.float32), h], axis=1)
        return h

    def network(self, device: str = "cpu"):
        import torch

        if self._net is None or self._device != device:
            net = build_mlp(self.in_dim, self.hidden, self.dropout)
            net.load_state_dict({k: torch.as_tensor(v) for k, v in self.state_dict.items()})
            self._net = net.to(device).eval()
            self._device = device
        return self._net

    def predict_proba(self, hand: np.ndarray, dino: np.ndarray, device: str = "cpu") -> np.ndarray:
        import torch

        x = self.inputs(hand, dino)
        if len(x) == 0:
            return np.zeros(0, np.float32)
        net = self.network(device)
        with torch.no_grad():
            logits = net(torch.from_numpy(x).to(device)).squeeze(1)
        return torch.sigmoid(logits).cpu().numpy().astype(np.float32)

    # ------------------------------------------------------------------ io
    def save(self, path: str | Path) -> Path:
        """Write a ``.pt`` file loadable with ``torch.load(weights_only=True)``."""
        import torch

        path = Path(path)
        payload = {
            "format": MODEL_FORMAT,
            "config": json.dumps(self.config.to_dict()),
            "hand_features": json.dumps(HAND_FEATURE_NAMES),
            "hand_mean": torch.as_tensor(self.hand_mean, dtype=torch.float32),
            "hand_std": torch.as_tensor(self.hand_std, dtype=torch.float32),
            "state_dict": {k: torch.as_tensor(v).cpu() for k, v in self.state_dict.items()},
            "hidden": json.dumps(list(self.hidden)),
            "dropout": float(self.dropout),
            "threshold": float(self.threshold),
            "metrics": json.dumps(self.metrics),
            "info": json.dumps(self.info),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        torch.save(payload, path)
        return path

    @classmethod
    def load(cls, path: str | Path) -> "SpotNet":
        import torch

        payload = torch.load(str(path), map_location="cpu", weights_only=True)
        if payload.get("format") != MODEL_FORMAT:
            raise ValueError(f"{path}: not a {MODEL_FORMAT} model file")
        names = json.loads(payload["hand_features"])
        if names != HAND_FEATURE_NAMES:
            raise ValueError(f"{path}: model was trained with different handcrafted features")
        return cls(
            config=FeatureConfig.from_dict(json.loads(payload["config"])),
            hand_mean=payload["hand_mean"].numpy(),
            hand_std=payload["hand_std"].numpy(),
            state_dict=dict(payload["state_dict"]),
            hidden=tuple(json.loads(payload["hidden"])),
            dropout=float(payload["dropout"]),
            threshold=float(payload["threshold"]),
            metrics=json.loads(payload["metrics"]),
            info=json.loads(payload["info"]),
        )


def train_spotnet(
    hand: np.ndarray,
    dino: np.ndarray,
    labels: np.ndarray,
    config: FeatureConfig,
    *,
    val: Optional[tuple] = None,
    init: Optional[SpotNet] = None,
    epochs: int = 30,
    lr: float = 1e-3,
    weight_decay: float = 1e-2,
    batch_size: int = 512,
    hidden: Sequence[int] = (64,),
    dropout: float = 0.5,
    device: str = "auto",
    seed: int = 0,
    progress=None,
    is_cancelled=None,
) -> SpotNet:
    """Fit the MLP with class-balanced BCE; keep the epoch with the best validation AUPRC.

    ``val`` is ``(hand, dino, labels)``; without it the last epoch is kept.
    ``init`` fine-tunes an existing model (its input standardisation is reused).
    """
    import torch
    import torch.nn as nn

    from phage_annotator.spotnet.features import resolve_device

    dev = resolve_device(device)
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    y = np.asarray(labels, np.float32)
    if init is not None:
        hmean, hstd = init.hand_mean, init.hand_std
        hidden, dropout = init.hidden, init.dropout
    else:
        hmean = np.asarray(hand, np.float32).mean(axis=0)
        hstd = np.asarray(hand, np.float32).std(axis=0) + 1e-6
    model = SpotNet(config=config, hand_mean=hmean, hand_std=hstd, state_dict={}, hidden=tuple(hidden),
                    dropout=float(dropout), info={"dino_dim": int(dino.shape[1]) if config.use_dino else 0})
    x = model.inputs(hand, dino)
    net = build_mlp(x.shape[1], hidden, dropout).to(dev)
    if init is not None:
        net.load_state_dict({k: torch.as_tensor(v) for k, v in init.state_dict.items()})
    pos = max(1.0, float(y.sum()))
    neg = max(1.0, float(len(y) - y.sum()))
    loss_fn = nn.BCEWithLogitsLoss(pos_weight=torch.tensor(neg / pos, device=dev))
    opt = torch.optim.AdamW(net.parameters(), lr=lr, weight_decay=weight_decay)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(1, epochs))
    xt = torch.from_numpy(x).to(dev)
    yt = torch.from_numpy(y).to(dev)
    if val is not None:
        xv = torch.from_numpy(model.inputs(val[0], val[1])).to(dev)
        yv = np.asarray(val[2], np.float32)
    best = (-1.0, None, 0)
    history = []
    for ep in range(epochs):
        if is_cancelled is not None and is_cancelled():
            break
        net.train()
        order = torch.from_numpy(rng.permutation(len(xt))).to(dev)
        total = 0.0
        for i in range(0, len(order), batch_size):
            idx = order[i : i + batch_size]
            xb = xt[idx] + 0.02 * torch.randn_like(xt[idx])  # light feature noise
            loss = loss_fn(net(xb).squeeze(1), yt[idx])
            opt.zero_grad()
            loss.backward()
            opt.step()
            total += float(loss) * len(idx)
        sched.step()
        rec = {"epoch": ep + 1, "train_loss": total / max(1, len(xt))}
        if val is not None and len(yv):
            net.eval()
            with torch.no_grad():
                pv = torch.sigmoid(net(xv).squeeze(1)).cpu().numpy()
            rec["val_auprc"] = average_precision(yv, pv)
            if rec["val_auprc"] > best[0]:
                best = (rec["val_auprc"], {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}, ep + 1)
        history.append(rec)
        if progress is not None:
            progress(int(100 * (ep + 1) / epochs))
    state = best[1] if best[1] is not None else {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}
    model.state_dict = state
    model.info.update({"epochs": epochs, "best_epoch": best[2] or len(history), "history": history[-5:],
                       "n_train": int(len(y)), "n_pos": int(y.sum())})
    return model


def average_precision(y: np.ndarray, p: np.ndarray) -> float:
    """Area under the precision-recall curve (step interpolation)."""
    y = np.asarray(y, float)
    if y.sum() == 0:
        return 0.0
    order = np.argsort(-np.asarray(p, float), kind="stable")
    ys = y[order]
    tp = np.cumsum(ys)
    prec = tp / np.arange(1, len(ys) + 1)
    return float(np.sum(prec * ys) / ys.sum())
