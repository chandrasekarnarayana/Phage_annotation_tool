"""Train and cross-validate the thesis U-Net counter.

Protocols
---------
``thesis``  - the original patch-level 5-fold splits (``Dataset_*_crossfold.npy``): train, validation and
              test patches come from the same movies. Comparable with tables 4.1/4.2 of the thesis.
``folders`` - leave-folder-out on movies with sidecar CSVs: whole acquisition folders are held out and each
              test movie is counted end-to-end (normalise, tile, sum density in the r = 300 px circle).
              This is the setting of the batch-kinetics panel.

Example::

    phage-annotator-train-unet --store unet_store --bank unet_bank --protocol folders --mode 3d --loss count
    phage-annotator-train-unet --store unet_store --bank unet_bank --final --mode 3d --loss count \\
        --out models/unet3d_counter.pt
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np

from phage_annotator.unet.data import MovieStore, PatchBank, window_positions
from phage_annotator.unet.model import UNetConfig, UNetCounter, build_unet, counts_from_map, model_input

LOSSES = ("count", "loc", "alt", "sum")


@dataclass
class TrainConfig:
    mode: str = "3d"
    features: int = 32
    loss: str = "count"  # count | loc | alt (alternate per epoch) | sum (count + lam * loc)
    lam: float = 1.0
    epochs: int = 150
    patience: int = 30
    samples_per_epoch: int = 2048
    batch: int = 0  # 0: 8 for 3d, 32 otherwise
    lr_enc: float = 1e-4
    lr_dec: float = 1.5e-4
    l2: float = 1e-4  # Keras-style kernel L2 (added to the loss)
    bank_frac: float = 0.3  # share of samples drawn from the thesis patch bank
    intensity_aug: float = 0.0  # random gain (1 +- a) and offset (+- a/4) on the normalised input
    seed: int = 0
    device: str = "auto"

    def batch_size(self) -> int:
        return self.batch or (8 if self.mode == "3d" else 32)


# --------------------------------------------------------------------------- sampling
_D4 = [lambda a: a, lambda a: np.rot90(a, 1, (-2, -1)), lambda a: np.rot90(a, 2, (-2, -1)),
       lambda a: np.rot90(a, 3, (-2, -1)), lambda a: a[..., ::-1, :], lambda a: a[..., :, ::-1],
       lambda a: np.rot90(a[..., ::-1, :], 1, (-2, -1)), lambda a: np.rot90(a[..., :, ::-1], 1, (-2, -1))]


class Sampler:
    """Random 64 x 64 windows from stored movies (inside the ROI) and thesis bank patches, D4-augmented."""

    def __init__(self, store: Optional[MovieStore], movie_ids: Sequence[int], bank: Optional[PatchBank],
                 bank_ids: Sequence[int], cfg: UNetConfig, bank_frac: float, seed: int = 0, intensity_aug: float = 0.0):
        self.store, self.bank, self.cfg = store, bank, cfg
        self.intensity_aug = float(intensity_aug)
        self.movie_ids = list(movie_ids)
        self.bank_ids = list(bank_ids)
        self.pos = {i: window_positions(store.movies[i], cfg.patch) for i in self.movie_ids} if store else {}
        self.bank_frac = bank_frac if self.bank_ids else 0.0
        if not self.movie_ids:
            self.bank_frac = 1.0
        self.rng = np.random.default_rng(seed)

    def sample(self, n: int):
        P = self.cfg.patch
        xs, ds = [], []
        for _ in range(n):
            if self.rng.random() < self.bank_frac:
                j = self.bank_ids[self.rng.integers(len(self.bank_ids))]
                st = np.asarray(self.bank.X[j], np.float32)
                d = np.asarray(self.bank.D[j], np.float32)
            else:
                i = self.movie_ids[self.rng.integers(len(self.movie_ids))]
                y, x = self.pos[i][self.rng.integers(len(self.pos[i]))]
                st = np.asarray(self.store.S[i, :, y : y + P, x : x + P], np.float32)
                d = np.asarray(self.store.G[i, y : y + P, x : x + P], np.float32)
            k = int(self.rng.integers(8))
            if self.intensity_aug > 0:
                a = self.intensity_aug
                st = st * self.rng.uniform(1 - a, 1 + a) + self.rng.uniform(-a / 4, a / 4)
            xs.append(np.ascontiguousarray(_D4[k](st)))
            ds.append(np.ascontiguousarray(_D4[k](d)))
        x = model_input(np.stack(xs), self.cfg.mode)
        return x.astype(np.float32), np.stack(ds).astype(np.float32)


def fixed_windows(store: MovieStore, movie_ids: Sequence[int], patch: int = 64):
    """Non-overlapping windows inside the ROI of each movie (deterministic validation set)."""
    out = []
    for i in movie_ids:
        pos = window_positions(store.movies[i], patch)
        if not len(pos):
            continue
        y0, x0 = pos[:, 0].min(), pos[:, 1].min()
        sel = pos[((pos[:, 0] - y0) % patch == 0) & ((pos[:, 1] - x0) % patch == 0)]
        out += [(i, int(y), int(x)) for y, x in sel]
    return out


# --------------------------------------------------------------------------- metrics
def count_metrics(pred: Sequence[float], true: Sequence[float]) -> Dict[str, float]:
    p, t = np.asarray(pred, float), np.asarray(true, float)
    if not len(p):
        return {}
    out = {"n": int(len(p)), "mae": float(np.mean(np.abs(p - t))), "mre": float(np.mean(np.abs(p - t) / (t + 1.0))),
           "bias": float(np.mean(p - t))}
    pos = t > 0
    if pos.any():
        out["rel_err"] = float(np.mean(np.abs(p[pos] - t[pos]) / t[pos]))
    if len(p) > 2 and np.std(p) > 0 and np.std(t) > 0:
        out["r"] = float(np.corrcoef(p, t)[0, 1])
    return out


# --------------------------------------------------------------------------- training
def _retry_mem(fn, attempts: int = 8, wait: float = 5.0):
    """Retry ``fn`` after a pause on ``MemoryError`` (long runs on a busy machine)."""
    import gc

    for k in range(attempts):
        try:
            return fn()
        except MemoryError:
            gc.collect()
            if k == attempts - 1:
                raise
            time.sleep(wait * (k + 1))


def _l2_penalty(net):
    import torch

    return sum((m.weight ** 2).sum() for m in net.modules() if isinstance(m, (torch.nn.Conv2d, torch.nn.Conv3d)))


def _predict_batches(net, x: np.ndarray, cfg: UNetConfig, dev: str, bs: int) -> np.ndarray:
    """Patch counts (mean over frames) for an array of network inputs."""
    import torch

    out = []
    net.eval()
    with torch.no_grad(), torch.autocast("cuda", dtype=torch.float16, enabled=dev.startswith("cuda")):
        for b in range(0, len(x), bs):
            m = net(torch.from_numpy(np.asarray(x[b : b + bs], np.float32)).to(dev)).float()
            out.append(counts_from_map(m, cfg.alpha).mean(dim=1).cpu().numpy())
    return np.concatenate(out) if out else np.zeros(0)


def train_unet(sampler: Sampler, val_x: Optional[np.ndarray], val_y: Optional[np.ndarray], ucfg: UNetConfig,
               tcfg: TrainConfig, log=print, init: Optional[UNetCounter] = None, progress=None,
               is_cancelled=None) -> UNetCounter:
    """Fit the network; keep the epoch with the lowest validation MRE (thesis early stopping)."""
    import torch

    from phage_annotator.unet.predict import resolve_device

    dev = resolve_device(tcfg.device)
    torch.manual_seed(tcfg.seed)
    net = build_unet(ucfg).to(dev)
    if init is not None:
        net.load_state_dict({k: torch.as_tensor(v) for k, v in init.state_dict.items()})
    opt = torch.optim.Adam([{"params": net.encoder_parameters(), "lr": tcfg.lr_enc},
                            {"params": net.decoder_parameters(), "lr": tcfg.lr_dec}])
    sched = torch.optim.lr_scheduler.ReduceLROnPlateau(opt, factor=0.5, patience=max(5, tcfg.patience // 3), min_lr=1e-6)
    use_amp = dev.startswith("cuda")
    scaler = torch.amp.GradScaler(enabled=use_amp)
    bs = tcfg.batch_size()
    steps = max(1, tcfg.samples_per_epoch // bs)
    best = (math.inf, None, 0)
    history = []
    for ep in range(tcfg.epochs):
        if is_cancelled is not None and is_cancelled():
            break
        net.train()
        t0 = time.time()
        use_loc = tcfg.loss == "loc" or (tcfg.loss == "alt" and ep % 2 == 0)
        tot = 0.0
        for _ in range(steps):
            xb, db = _retry_mem(lambda: sampler.sample(bs))
            xb = torch.from_numpy(xb).to(dev, non_blocking=True)
            db = torch.from_numpy(db).to(dev, non_blocking=True)
            with torch.autocast("cuda", dtype=torch.float16, enabled=use_amp):
                m = net(xb)
            m = m.float()
            c_true = db.sum(dim=(-1, -2))[:, None]
            c_pred = counts_from_map(m, ucfg.alpha)
            l_count = ((c_pred - c_true) ** 2).mean()
            target = (db * ucfg.alpha)[:, None]
            if m.dim() == 5:
                target = target[:, :, None].expand_as(m)
            l_loc = ((m - target) ** 2).mean()
            if tcfg.loss == "sum":
                loss = l_count + tcfg.lam * l_loc
            else:
                loss = l_loc if use_loc else l_count
            loss = loss + tcfg.l2 * _l2_penalty(net)
            opt.zero_grad(set_to_none=True)
            scaler.scale(loss).backward()
            scaler.step(opt)
            scaler.update()
            tot += float(loss)
        rec = {"epoch": ep + 1, "loss": tot / steps, "s": round(time.time() - t0, 1)}
        if val_x is not None and len(val_x):
            pv = _retry_mem(lambda: _predict_batches(net, val_x, ucfg, dev, bs))
            vm = count_metrics(pv, val_y)
            rec.update({"val_mre": vm["mre"], "val_mae": vm["mae"]})
            sched.step(vm["mre"])
            if vm["mre"] < best[0]:
                best = (vm["mre"], {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}, ep + 1)
        history.append(rec)
        log(json.dumps(rec))
        if progress is not None:
            progress(int(100 * (ep + 1) / tcfg.epochs))
        if best[1] is not None and ep + 1 - best[2] >= tcfg.patience:
            break
    state = best[1] if best[1] is not None else {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}
    return UNetCounter(config=ucfg, state_dict=state,
                       info={"train": asdict(tcfg), "best_epoch": best[2] or len(history), "epochs_run": len(history),
                             "history": history[-10:]})


def window_arrays(store: MovieStore, wins, cfg: UNetConfig, max_windows: int = 800, seed: int = 0):
    """Network inputs (float16, to keep 3-D validation sets small) and true counts of fixed windows."""
    P = cfg.patch
    if len(wins) > max_windows:
        keep = np.random.default_rng(seed).choice(len(wins), max_windows, replace=False)
        wins = [wins[k] for k in sorted(keep)]
    x = np.stack([model_input(np.asarray(store.S[i, :, y : y + P, x0 : x0 + P], np.float32), cfg.mode).astype(np.float16)
                  for i, y, x0 in wins])
    c = np.array([float(store.G[i, y : y + P, x0 : x0 + P].sum()) for i, y, x0 in wins])
    return x, c


def bank_arrays(bank: PatchBank, ids, cfg: UNetConfig):
    x = np.stack([model_input(np.asarray(bank.X[j], np.float32), cfg.mode).astype(np.float16) for j in ids])
    return x, np.array([float(np.asarray(bank.D[j]).sum()) for j in ids])


# --------------------------------------------------------------------------- whole-movie evaluation
def evaluate_movies(model: UNetCounter, store: MovieStore, movie_ids: Sequence[int], device: str = "auto",
                    stride: int = 32, thresholds: Sequence[float] = (0.2, 0.3, 0.4, 0.5, 0.6, 0.7)) -> dict:
    """Count each held-out movie end-to-end and match density peaks to the clicks (3 px)."""
    from phage_annotator.spotnet.features import match_points
    from phage_annotator.unet.data import roi_mask
    from phage_annotator.unet.predict import UNetPredictor, find_peaks

    pred = UNetPredictor(model, device=device, stride=stride)
    rows = []
    for i in movie_ids:
        m = store.movies[i]
        h, w = m["valid_hw"]
        s = np.asarray(store.S[i, :, :h, :w], np.float32)
        res = pred.count_movie(s, roi=tuple(m["roi"]), normalized=True)
        pts = np.asarray(m["points"], float).reshape(-1, 2)
        cx, cy, r = m["roi"]
        gt = pts[np.hypot(pts[:, 0] - cx, pts[:, 1] - cy) <= r] if len(pts) else pts
        mask = roi_mask(res.density.shape, cx, cy, r)
        det = {}
        for th in thresholds:
            xy, _ = find_peaks(res.density, mask, threshold=th)
            pi, _ = match_points(xy, gt, 3.0)
            det[str(th)] = [len(pi), len(xy) - len(pi), len(gt) - len(pi)]
        rows.append({"name": m["name"], "group": m["group"], "n_gt": int(len(gt)), "pred": res.count, "det": det,
                     "frame_cv": float(np.std(res.count_per_frame) / max(res.count, 1e-6))})
    out = {"movies": rows, "counts": count_metrics([r["pred"] for r in rows], [r["n_gt"] for r in rows])}
    out["detection"] = detection_by_threshold(rows)
    return out


def detection_by_threshold(rows) -> Dict[str, dict]:
    res = {}
    if not rows:
        return res
    for th in rows[0]["det"]:
        tp, fp, fn = (sum(r["det"][th][k] for r in rows) for k in range(3))
        p = tp / (tp + fp) if tp + fp else 0.0
        rc = tp / (tp + fn) if tp + fn else 0.0
        res[th] = {"precision": p, "recall": rc, "f1": 2 * p * rc / (p + rc) if p + rc else 0.0, "tp": tp, "fp": fp, "fn": fn}
    return res


# --------------------------------------------------------------------------- protocols
def run_thesis_protocol(bank: PatchBank, ucfg: UNetConfig, tcfg: TrainConfig, log=print) -> dict:
    """Patch-level 5-fold CV on the original crossfold splits (bank only)."""
    folds = []
    for name, (tr, va, te) in sorted(bank.splits.items()):
        log(f"== thesis split {name}: {len(tr)} train / {len(va)} valid / {len(te)} test patches")
        sampler = Sampler(None, [], bank, tr, ucfg, 1.0, seed=tcfg.seed)
        vx, vy = bank_arrays(bank, va, ucfg)
        model = train_unet(sampler, vx, vy, ucfg, tcfg, log=log)
        from phage_annotator.unet.predict import resolve_device

        dev = resolve_device(tcfg.device)
        tx, ty = bank_arrays(bank, te, ucfg)
        pt = _predict_batches(model.network(dev), tx, ucfg, dev, tcfg.batch_size())
        m = count_metrics(pt, ty)
        m.update({"split": name, "best_epoch": model.info["best_epoch"]})
        log(json.dumps(m))
        folds.append(m)
    return {"protocol": "thesis", "folds": folds, "summary": _summ(folds)}


def group_folds(groups: Sequence[str], k: int, seed: int = 0) -> List[List[str]]:
    from phage_annotator.spotnet.train import group_folds as gf

    return gf(groups, k, seed)


def _summ(folds: List[dict]) -> dict:
    keys = sorted({k for f in folds for k, v in f.items() if isinstance(v, float)})
    return {k: {"mean": float(np.mean([f[k] for f in folds if k in f])), "sd": float(np.std([f[k] for f in folds if k in f]))}
            for k in keys}


def movie_folds(groups: Sequence[str], k: int, seed: int = 0) -> List[List[int]]:
    """Movie indices in ``k`` folds, every folder spread over all folds (stratified, shuffled)."""
    rng = np.random.default_rng(seed)
    folds: List[List[int]] = [[] for _ in range(k)]
    start = 0
    for g in sorted(set(groups)):
        idx = [i for i, x in enumerate(groups) if x == g]
        rng.shuffle(idx)
        for j, i in enumerate(idx):
            folds[(start + j) % k].append(i)
        start += len(idx)
    return folds


def run_folder_protocol(store: MovieStore, bank: Optional[PatchBank], ucfg: UNetConfig, tcfg: TrainConfig, k: int = 5,
                        log=print, device_eval: str = "auto", only_folds: Optional[Sequence[int]] = None,
                        split: str = "folders") -> dict:
    """Cross-validation on whole movies.

    ``split="folders"``: leave-folder-out (new experimental conditions); ``split="movies"``: movies of every
    folder spread over the folds (new movies of known conditions, the batch-kinetics use). The thesis
    bank is used for training only and dropped when its source movies (or, for leave-folder-out, their
    folder) are held out."""
    groups = [m["group"] for m in store.movies]
    if split == "movies":
        mf = movie_folds(groups, k, tcfg.seed)
        fold_sets = [(sorted({groups[i] for i in f}), set(f)) for f in mf]
    else:
        fold_sets = [(fg, {i for i, g in enumerate(groups) if g in fg}) for fg in group_folds(groups, k)]
    all_rows, per_fold = [], []
    for fi, (test_groups, te_set) in enumerate(fold_sets):
        if only_folds is not None and fi not in only_folds:
            continue
        va_set = fold_sets[(fi + 1) % len(fold_sets)][1]
        te, va = sorted(te_set), sorted(va_set)
        tr = [i for i in range(len(groups)) if i not in te_set and i not in va_set]
        held = {store.movies[i]["name"] for i in te + va}
        held_groups = {groups[i] for i in te + va} if split == "folders" else set()
        bank_ids = []
        if bank is not None:
            bank_ids = [j for j, e in enumerate(bank.meta) if e["file"] not in held
                        and not any(g.startswith("2022-06-22/Nef") for g in held_groups)]
        log(f"== fold {fi}: test {test_groups} ({len(te)} movies), valid {len(va)} movies, train {len(tr)} movies"
            f" + {len(bank_ids)} bank patches")
        sampler = Sampler(store, tr, bank, bank_ids, ucfg, tcfg.bank_frac, seed=tcfg.seed + fi, intensity_aug=tcfg.intensity_aug)
        vx, vy = window_arrays(store, fixed_windows(store, va, ucfg.patch), ucfg)
        model = train_unet(sampler, vx, vy, ucfg, tcfg, log=log)
        ev = _retry_mem(lambda: evaluate_movies(model, store, te, device=device_eval))
        ev_val = _retry_mem(lambda: evaluate_movies(model, store, va, device=device_eval))
        for r in ev["movies"]:
            r["fold"] = fi
        all_rows += ev["movies"]
        f = {"fold": fi, "test_groups": test_groups if split == "folders" else f"{len(te)} movies", "best_epoch": model.info["best_epoch"], **ev["counts"],
             "val_detection": ev_val["detection"], "test_detection": ev["detection"]}
        log(json.dumps({k2: v for k2, v in f.items() if not isinstance(v, dict)}))
        per_fold.append(f)
    overall = count_metrics([r["pred"] for r in all_rows], [r["n_gt"] for r in all_rows])
    det = detection_by_threshold(all_rows)
    return {"protocol": split, "config": asdict(tcfg), "unet": ucfg.to_dict(), "folds": per_fold, "overall": overall,
            "detection": det, "movies": all_rows}


# --------------------------------------------------------------------------- CLI
def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--store", help="Movie store folder (build with --build-store)")
    ap.add_argument("--bank", help="Thesis patch bank folder (build with --convert-crossfold)")
    ap.add_argument("--build-store", metavar="RAW_ROOT", help="Build --store from movie.tif + movie.csv pairs under RAW_ROOT")
    ap.add_argument("--convert-crossfold", metavar="DIR", help="Build --bank from Dataset_*_crossfold.npy files in DIR")
    ap.add_argument("--crossfold-prefix", default="Dataset_percentile_negposdata")
    ap.add_argument("--protocol", choices=["thesis", "folders", "movies"], default="folders")
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--only-folds", type=str, default="", help="Comma-separated fold indices to run")
    ap.add_argument("--final", action="store_true", help="Train one model on all data (no test fold)")
    ap.add_argument("--out", default="unet_counter.pt")
    ap.add_argument("--report", default="", help="JSON report path")
    ap.add_argument("--mode", choices=["3d", "2.5d", "2.5d-ms", "2d"], default="3d")
    ap.add_argument("--features", type=int, default=32)
    ap.add_argument("--loss", choices=LOSSES, default="count")
    ap.add_argument("--lam", type=float, default=1.0)
    ap.add_argument("--epochs", type=int, default=150)
    ap.add_argument("--patience", type=int, default=30)
    ap.add_argument("--samples", type=int, default=2048, help="Training windows per epoch")
    ap.add_argument("--batch", type=int, default=0)
    ap.add_argument("--bank-frac", type=float, default=0.3)
    ap.add_argument("--intensity-aug", type=float, default=0.0, help="Random gain/offset strength on inputs (e.g. 0.3)")
    ap.add_argument("--peak-threshold", type=float, default=-1, help="Point threshold (default: best F1 in CV report)")
    ap.add_argument("--cv-report", default="", help="Folder-protocol report used to pick the point threshold")
    ap.add_argument("--device", default="auto")
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args(argv)

    def log(s):
        print(s, flush=True)

    if a.convert_crossfold:
        from phage_annotator.unet.data import convert_crossfold

        b = convert_crossfold(a.convert_crossfold, a.bank, a.crossfold_prefix)
        log(f"bank: {len(b['meta'])} patches, splits {list(b['splits'])}")
    if a.build_store:
        from phage_annotator.spotnet import data as SD
        from phage_annotator.unet.data import build_movie_store

        pairs = SD.discover_sidecar_pairs(a.build_store)
        st = build_movie_store(pairs, a.store, a.build_store, log=log)
        log(f"store: {len(st.movies)} movies")
    if not (a.final or a.report or a.protocol == "thesis"):
        if a.convert_crossfold or a.build_store:
            return 0
    ucfg = UNetConfig(mode=a.mode, features=a.features)
    tcfg = TrainConfig(mode=a.mode, features=a.features, loss=a.loss, lam=a.lam, epochs=a.epochs, patience=a.patience,
                       samples_per_epoch=a.samples, batch=a.batch, bank_frac=a.bank_frac, intensity_aug=a.intensity_aug, seed=a.seed,
                       device=a.device)
    store = MovieStore.load(a.store) if a.store else None
    bank = PatchBank.load(a.bank) if a.bank else None
    if a.final:
        if store is None:
            raise SystemExit("--final needs --store")
        groups = [m["group"] for m in store.movies]
        folds = group_folds(groups, a.folds)
        # a small validation fold only drives the learning-rate schedule / best-epoch choice
        val_groups = folds[-1]
        va = [i for i, g in enumerate(groups) if g in val_groups]
        tr = [i for i, g in enumerate(groups) if g not in val_groups]
        bank_ids = list(range(len(bank.meta))) if bank is not None else []
        log(f"final: train {len(tr)} movies + {len(bank_ids)} bank patches, valid {len(va)} movies {val_groups}")
        sampler = Sampler(store, tr, bank, bank_ids, ucfg, tcfg.bank_frac, seed=tcfg.seed, intensity_aug=tcfg.intensity_aug)
        vx, vy = window_arrays(store, fixed_windows(store, va, ucfg.patch), ucfg)
        model = train_unet(sampler, vx, vy, ucfg, tcfg, log=log)
        th = a.peak_threshold
        cv = json.load(open(a.cv_report)) if a.cv_report else None
        if th < 0 and cv:
            th = float(max(cv["detection"].items(), key=lambda kv: kv[1]["f1"])[0])
        model.peak_threshold = th if th >= 0 else 0.4
        if cv:
            model.metrics = {"cross_validation": {"protocol": cv.get("protocol", cv.get("split", "movies")), "overall": cv["overall"], "detection": cv["detection"],
                                                  "folds": [{k: v for k, v in f.items() if not isinstance(v, dict)} for f in cv["folds"]]}}
        model.info.update({"n_movies": len(store.movies), "bank_patches": len(bank_ids), "valid_groups": val_groups})
        model.save(a.out)
        log(f"saved {a.out} (peak threshold {model.peak_threshold})")
        return 0
    if a.protocol == "thesis":
        if bank is None:
            raise SystemExit("--protocol thesis needs --bank")
        rep = run_thesis_protocol(bank, ucfg, tcfg, log=log)
    else:
        if store is None:
            raise SystemExit(f"--protocol {a.protocol} needs --store")
        only = [int(v) for v in a.only_folds.split(",") if v.strip()] or None
        rep = run_folder_protocol(store, bank, ucfg, tcfg, k=a.folds, log=log, only_folds=only, split=a.protocol)
    rep["config"] = asdict(tcfg)
    if a.report:
        Path(a.report).parent.mkdir(parents=True, exist_ok=True)
        with open(a.report, "w") as fh:
            json.dump(rep, fh, indent=1)
    log(json.dumps(rep.get("summary") or rep.get("overall")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
