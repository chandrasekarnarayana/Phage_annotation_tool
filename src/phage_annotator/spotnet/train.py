"""Train and evaluate the DINOv3 + MLP spot picker.

Example::

    phage-annotator-train-spotnet --raw-root "D:/path/to/raw_data" --out spotnet.pt \
        --cache cache_dir --report report.json

Steps:

1. Find ``movie.tif`` + ``movie.csv`` (``x px``/``y px``) pairs, estimate each
   CSV's crop offset from the image and drop movies whose clicks do not land
   on spots (see :func:`phage_annotator.spotnet.data.annotate_movie`).
2. Per movie: DoG candidates inside the annotated crop, labels by one-to-one
   matching to the clicks (3 px), DINOv3 + handcrafted features. Cached.
3. Grouped cross-validation (folds = acquisition folders, so no movie of a
   test folder is seen in training) comparing: the rule-based
   ``LocalPeakSuggestionModel``, an MLP on handcrafted features only, and the
   DINOv3 + MLP model. Thresholds are tuned on training folds only.
4. Fit the final model on all movies and save it with the CV report.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np

from phage_annotator.spotnet import data as D
from phage_annotator.spotnet import features as F
from phage_annotator.spotnet.model import SpotNet, average_precision, train_spotnet

MATCH_RADIUS = 3.0


@dataclass
class MovieFeatures:
    name: str
    group: str
    xy: np.ndarray  # candidates + (training only) injected missed clicks
    hand: np.ndarray
    dino: np.ndarray
    label: np.ndarray  # 1 = matched to a click
    injected: np.ndarray  # True for clicks the detector missed (training positives only)
    gt_xy: np.ndarray
    region: tuple
    baseline_xy: np.ndarray
    baseline_score: np.ndarray

    @property
    def detected(self) -> np.ndarray:
        return ~self.injected


def _cache_key(movie: D.AnnotatedMovie, cfg: F.FeatureConfig, version: str = "v1") -> str:
    st = [os.stat(movie.tif).st_mtime_ns, os.stat(movie.csv).st_mtime_ns]
    raw_cfg = {k: v for k, v in cfg.to_dict().items() if k != "dino_norm"}  # cache holds raw features
    payload = json.dumps([movie.tif, movie.csv, st, movie.offset, raw_cfg, version], sort_keys=True)
    return hashlib.sha1(payload.encode()).hexdigest()[:16]


def baseline_predictions(stack: np.ndarray, region: tuple) -> tuple:
    """Rule-based LocalPeakSuggestionModel on the stack (its default 'mean projection' mode)."""
    from phage_annotator.analysis.suggestion_model import LocalPeakSuggestionModel

    x0, y0, x1, y1 = region
    model = LocalPeakSuggestionModel()
    rows = model.predict_from_stack(stack, image_id=0, image_name="eval", label="phage", roi_shape="box",
                                    roi_rect=(float(x0), float(y0), float(x1 - x0), float(y1 - y0)))
    xy = np.array([[s.x, s.y] for s in rows], np.float32).reshape(-1, 2)
    sc = np.array([s.score for s in rows], np.float32)
    inside = (xy[:, 0] >= x0) & (xy[:, 0] < x1) & (xy[:, 1] >= y0) & (xy[:, 1] < y1) if len(xy) else np.zeros(0, bool)
    return xy[inside], sc[inside]


def features_for_image(
    mean: np.ndarray,
    stack: Optional[np.ndarray],
    points_xy: np.ndarray,
    region: tuple,
    cfg: F.FeatureConfig,
    device: str = "auto",
    *,
    name: str = "",
    group: str = "",
    negatives_xy: Optional[np.ndarray] = None,
    normalize: bool = True,
) -> MovieFeatures:
    """Label DoG candidates inside ``region`` against ``points_xy`` and compute their features.

    Candidates within 3 px of a click (one-to-one) are positives, the rest
    negatives; clicks the detector missed are added as extra positives
    (``injected``). ``negatives_xy`` (e.g. rejected suggestions) are added as
    extra negatives when no candidate lies on them.
    """
    x0, y0, x1, y1 = region
    gt = np.asarray(points_xy, float).reshape(-1, 2)
    gt = gt[(gt[:, 0] >= x0) & (gt[:, 0] < x1) & (gt[:, 1] >= y0) & (gt[:, 1] < y1)]
    cand = F.detect_candidates(mean, cfg, region).astype(np.float32)
    pi, gi = F.match_points(cand, gt, MATCH_RADIUS)
    label = np.zeros(len(cand), np.float32)
    label[pi] = 1.0
    missed = np.setdiff1d(np.arange(len(gt)), gi)
    extra = np.round(gt[missed]).astype(np.float32).reshape(-1, 2)
    xy = np.concatenate([cand, extra], axis=0)
    label = np.concatenate([label, np.ones(len(extra), np.float32)])
    injected = np.concatenate([np.zeros(len(cand), bool), np.ones(len(extra), bool)])
    if negatives_xy is not None and len(negatives_xy):
        neg = np.asarray(negatives_xy, np.float32).reshape(-1, 2)
        if len(cand):
            from scipy.spatial import cKDTree

            d, _ = cKDTree(cand).query(neg)
            neg = neg[d > 1.5]
        xy = np.concatenate([xy, np.round(neg)], axis=0)
        label = np.concatenate([label, np.zeros(len(neg), np.float32)])
        injected = np.concatenate([injected, np.ones(len(neg), bool)])
    hand = F.handcrafted_features(mean, xy, cfg, stack)
    dino = F.dino_features(mean, xy, cfg, region, device) if cfg.use_dino else np.zeros((len(xy), 0), np.float32)
    if normalize:
        dino = F.normalize_dino(dino, cfg)
    return MovieFeatures(name=name, group=group, xy=xy, hand=hand, dino=dino.astype(np.float16), label=label,
                         injected=injected, gt_xy=gt.astype(np.float32), region=tuple(region),
                         baseline_xy=np.zeros((0, 2), np.float32), baseline_score=np.zeros(0, np.float32))


def patch_dataset_features(path: str, cfg: F.FeatureConfig, cache_dir: Optional[Path], device: str,
                           max_records: int = 400, seed: int = 0) -> List[MovieFeatures]:
    """Features for annotated patches from an old ``.npy`` training set (training-only data).

    Each file becomes one group ``npy:<file name>``; these groups are never used
    as test folds because their source movies are unknown.
    """
    key = hashlib.sha1(json.dumps([str(path), os.stat(path).st_mtime_ns, cfg.to_dict(), max_records, seed,
                                   "npy-v2"]).encode()).hexdigest()[:16]
    cpath = cache_dir / f"npy_{key}.npz" if cache_dir else None
    group = f"npy:{Path(path).name}"
    if cpath is not None and cpath.exists():
        z = np.load(cpath, allow_pickle=False)
        return [MovieFeatures(name=group, group=group, xy=z["xy"], hand=z["hand"], dino=z["dino"], label=z["label"],
                              injected=z["injected"], gt_xy=z["gt_xy"], region=tuple(z["region"]),
                              baseline_xy=np.zeros((0, 2), np.float32), baseline_score=np.zeros(0, np.float32))]
    samples = list(D.iter_patch_dataset(path))
    rng = np.random.default_rng(seed)
    if len(samples) > max_records:
        samples = [samples[i] for i in sorted(rng.choice(len(samples), max_records, replace=False))]
    parts = []
    for smp in samples:
        h, w = smp.image.shape
        parts.append(features_for_image(smp.image, smp.stack, smp.points_xy, (0, 0, w, h), cfg, device,
                                        name=group, group=group))
    cat = lambda k: np.concatenate([getattr(m, k) for m in parts])  # noqa: E731
    mf = MovieFeatures(name=group, group=group, xy=cat("xy"), hand=cat("hand"), dino=cat("dino"), label=cat("label"),
                       injected=cat("injected"), gt_xy=cat("gt_xy"), region=(0, 0, 0, 0),
                       baseline_xy=np.zeros((0, 2), np.float32), baseline_score=np.zeros(0, np.float32))
    if cpath is not None:
        cpath.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(cpath, xy=mf.xy, hand=mf.hand, dino=mf.dino, label=mf.label, injected=mf.injected,
                            gt_xy=mf.gt_xy, region=np.array(mf.region))
    return [mf]


def movie_features(movie: D.AnnotatedMovie, cfg: F.FeatureConfig, cache_dir: Optional[Path], device: str,
                   with_baseline: bool = True) -> MovieFeatures:
    """Candidates, labels and features for one annotated movie (cached as .npz)."""
    path = cache_dir / f"{_cache_key(movie, cfg)}.npz" if cache_dir else None
    if path is not None and path.exists():
        z = np.load(path, allow_pickle=False)
        return MovieFeatures(name=movie.name, group=movie.group, xy=z["xy"], hand=z["hand"],
                             dino=F.normalize_dino(z["dino"], cfg).astype(np.float16),
                             label=z["label"], injected=z["injected"], gt_xy=z["gt_xy"], region=tuple(z["region"]),
                             baseline_xy=z["baseline_xy"], baseline_score=z["baseline_score"])
    stack = D.load_stack(movie.tif)
    mean = stack.mean(axis=0)
    mf = features_for_image(mean, stack, movie.points_xy, movie.region, cfg, device, name=movie.name, group=movie.group,
                            normalize=False)
    if with_baseline:
        bxy, bsc = baseline_predictions(stack, movie.region)
    else:
        bxy, bsc = np.zeros((0, 2), np.float32), np.zeros(0, np.float32)
    mf.baseline_xy, mf.baseline_score = bxy, bsc
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(path, xy=mf.xy, hand=mf.hand, dino=mf.dino, label=mf.label, injected=mf.injected,
                            gt_xy=mf.gt_xy, region=np.array(mf.region), baseline_xy=mf.baseline_xy,
                            baseline_score=mf.baseline_score)
    mf.dino = F.normalize_dino(mf.dino, cfg).astype(np.float16)
    return mf


# --------------------------------------------------------------------------- evaluation
def _pooled(movies: Sequence[MovieFeatures], train: bool):
    sel = [(m.hand if train else m.hand[m.detected], m.dino if train else m.dino[m.detected],
            m.label if train else m.label[m.detected]) for m in movies]
    if not sel:
        return np.zeros((0, len(F.HAND_FEATURE_NAMES)), np.float32), np.zeros((0, 384), np.float32), np.zeros(0)
    return (np.concatenate([s[0] for s in sel]), np.concatenate([s[1] for s in sel]).astype(np.float32),
            np.concatenate([s[2] for s in sel]))


def evaluate_points(movies: Sequence[MovieFeatures], preds: Sequence[np.ndarray]) -> Dict[str, float]:
    """Micro-averaged detection scores and per-movie counting error."""
    tp = fp = fn = 0
    counts = []
    for m, xy in zip(movies, preds):
        s = F.detection_scores(xy, m.gt_xy, MATCH_RADIUS)
        tp, fp, fn = tp + s["tp"], fp + s["fp"], fn + s["fn"]
        counts.append((len(m.gt_xy), len(xy)))
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    c = np.array(counts, float).reshape(-1, 2)
    mae = float(np.mean(np.abs(c[:, 0] - c[:, 1]))) if len(c) else float("nan")
    rel = float(np.mean(np.abs(c[:, 0] - c[:, 1]) / np.maximum(c[:, 0], 1))) if len(c) else float("nan")
    corr = float(np.corrcoef(c[:, 0], c[:, 1])[0, 1]) if len(c) > 2 and c[:, 1].std() > 0 else float("nan")
    return {"precision": p, "recall": r, "f1": 2 * p * r / (p + r) if p + r else 0.0, "tp": tp, "fp": fp, "fn": fn,
            "count_mae": mae, "count_rel_err": rel, "count_r": corr, "movies": len(c)}


def best_threshold(movies: Sequence[MovieFeatures], scores: Sequence[np.ndarray], xys: Sequence[np.ndarray]) -> float:
    """Score threshold maximising pooled F1 on the given movies."""
    grid = np.unique(np.quantile(np.concatenate([s for s in scores if len(s)] or [np.zeros(1)]), np.linspace(0, 0.999, 200)))
    best = (-1.0, 0.5)
    for thr in grid:
        f1 = evaluate_points(movies, [xy[s >= thr] for xy, s in zip(xys, scores)])["f1"]
        if f1 > best[0]:
            best = (f1, float(thr))
    return best[1]


def group_folds(groups: Sequence[str], k: int, seed: int = 0) -> List[List[str]]:
    """Split unique groups into ``k`` folds, balancing the number of movies per fold."""
    from collections import Counter

    cnt = Counter(groups)
    order = sorted(cnt, key=lambda g: (-cnt[g], g))
    rng = np.random.default_rng(seed)
    folds: List[List[str]] = [[] for _ in range(k)]
    sizes = np.zeros(k)
    for g in order:
        i = int(np.argmin(sizes + rng.random(k) * 1e-3))
        folds[i].append(g)
        sizes[i] += cnt[g]
    return [f for f in folds if f]


def cross_validate(movies: List[MovieFeatures], cfg: F.FeatureConfig, k: int, epochs: int, device: str,
                   log=print) -> Dict[str, dict]:
    folds = group_folds([m.group for m in movies if not m.group.startswith("npy:")], k)
    results: Dict[str, List] = {"rule_based": [], "mlp_handcrafted": [], "dinov3_mlp": []}
    per_fold = []
    for fi, test_groups in enumerate(folds):
        test = [m for m in movies if m.group in test_groups]
        train = [m for m in movies if m.group not in test_groups]
        if not test or not train:
            continue
        tune = [m for m in train if not m.group.startswith("npy:")]  # thresholds are tuned on real movies only
        # rule-based baseline: threshold tuned on the training folds
        thr_b = best_threshold(tune, [m.baseline_score for m in tune], [m.baseline_xy for m in tune])
        results["rule_based"].append((test, [m.baseline_xy[m.baseline_score >= thr_b] for m in test]))
        fold = {"fold": fi, "test_groups": test_groups, "n_test_movies": len(test), "rule_threshold": thr_b}
        for name, use_dino in (("mlp_handcrafted", False), ("dinov3_mlp", True)):
            c = replace(cfg, use_dino=use_dino)
            h, d, y = _pooled(train, train=True)
            if not use_dino:
                d = np.zeros((len(h), 0), np.float32)
            net = train_spotnet(h, d, y, c, epochs=epochs, device=device, seed=fi)
            dev = F.resolve_device(device)
            tr_scores = [net.predict_proba(m.hand[m.detected], m.dino[m.detected].astype(np.float32) if use_dino else
                                           np.zeros((int(m.detected.sum()), 0), np.float32), dev) for m in tune]
            thr = best_threshold(tune, tr_scores, [m.xy[m.detected] for m in tune])
            preds = []
            for m in test:
                p = net.predict_proba(m.hand[m.detected], m.dino[m.detected].astype(np.float32) if use_dino else
                                      np.zeros((int(m.detected.sum()), 0), np.float32), dev)
                preds.append(m.xy[m.detected][p >= thr])
            results[name].append((test, preds))
            fold[f"{name}_threshold"] = thr
        for name in results:
            t, pr = results[name][-1]
            fold[name] = evaluate_points(t, pr)
        per_fold.append(fold)
        log(f"fold {fi}: test={test_groups} " + "  ".join(f"{n}: F1={fold[n]['f1']:.3f}" for n in results))
    summary = {}
    for name, rows in results.items():
        all_m = [m for t, _ in rows for m in t]
        all_p = [p for _, pr in rows for p in pr]
        summary[name] = evaluate_points(all_m, all_p)
    real = [m for m in movies if not m.group.startswith("npy:")]
    cand_recall = sum(int(m.label[m.detected].sum()) for m in real) / max(1, sum(len(m.gt_xy) for m in real))
    return {"summary": summary, "folds": per_fold, "candidate_recall": cand_recall}


def fit_final(movies: List[MovieFeatures], cfg: F.FeatureConfig, epochs: int, device: str) -> SpotNet:
    """Train on all movies; threshold = best pooled F1 on held-out 15% of groups, then refit on all."""
    groups = sorted({m.group for m in movies if not m.group.startswith("npy:")})
    rng = np.random.default_rng(0)
    val_groups = set(rng.choice(groups, size=max(1, len(groups) // 6), replace=False)) if len(groups) > 2 else set()
    tr = [m for m in movies if m.group not in val_groups] or movies
    va = [m for m in movies if m.group in val_groups]
    h, d, y = _pooled(tr, train=True)
    vh, vd, vy = _pooled(va, train=False) if va else (None, None, None)
    net = train_spotnet(h, d, y, cfg, val=(vh, vd, vy) if va else None, epochs=epochs, device=device)
    dev = F.resolve_device(device)
    tune = va or [m for m in tr if not m.group.startswith("npy:")] or tr
    scores = [net.predict_proba(m.hand[m.detected], m.dino[m.detected].astype(np.float32), dev) for m in tune]
    net.threshold = best_threshold(tune, scores, [m.xy[m.detected] for m in tune])
    # refit on everything with the chosen epoch budget, keep the tuned threshold
    best_epoch = int(net.info.get("best_epoch", epochs))
    h, d, y = _pooled(movies, train=True)
    final = train_spotnet(h, d, y, cfg, epochs=max(5, best_epoch), device=device)
    final.threshold = net.threshold
    final.info["val_groups"] = sorted(val_groups)
    return final


def finetune_on_image(
    net: SpotNet,
    mean: np.ndarray,
    stack: Optional[np.ndarray],
    points_xy: np.ndarray,
    region: tuple,
    *,
    negatives_xy: Optional[np.ndarray] = None,
    epochs: int = 30,
    lr: float = 3e-4,
    device: str = "auto",
    progress=None,
    is_cancelled=None,
) -> tuple:
    """Adapt ``net`` to one fully annotated image (inside ``region``).

    Every DoG candidate in ``region`` that is not within 3 px of a point in
    ``points_xy`` is treated as a negative, so the region must be completely
    annotated. Returns ``(new_model, stats)``; the decision threshold is kept.
    """
    mf = features_for_image(mean, stack, points_xy, region, net.config, device, negatives_xy=negatives_xy)
    if mf.label.sum() < 1:
        raise ValueError("No annotated points inside the region - nothing to learn from.")
    before = net.predict_proba(mf.hand, mf.dino.astype(np.float32), F.resolve_device(device))
    new = train_spotnet(mf.hand, mf.dino.astype(np.float32), mf.label, net.config, init=net, epochs=epochs, lr=lr,
                        device=device, progress=progress, is_cancelled=is_cancelled)
    new.threshold = net.threshold
    new.metrics = dict(net.metrics)
    new.info = {**net.info, "finetuned": int(net.info.get("finetuned", 0)) + 1,
                "last_finetune": {"positives": int(mf.label.sum()), "candidates": int(len(mf.label))}}
    after = new.predict_proba(mf.hand, mf.dino.astype(np.float32), F.resolve_device(device))
    det = mf.detected
    stats = {
        "positives": int(mf.label.sum()),
        "candidates": int(det.sum()),
        "before": F.detection_scores(mf.xy[det][before[det] >= net.threshold], mf.gt_xy, MATCH_RADIUS),
        "after": F.detection_scores(mf.xy[det][after[det] >= new.threshold], mf.gt_xy, MATCH_RADIUS),
    }
    return new, stats


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--raw-root", required=True, help="Folder with movie.tif + movie.csv (x px, y px) pairs")
    ap.add_argument("--out", required=True, help="Output model file (.pt)")
    ap.add_argument("--cache", default=None, help="Feature cache folder (speeds up re-runs)")
    ap.add_argument("--report", default=None, help="Write the evaluation report (JSON) here")
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--epochs", type=int, default=30)
    ap.add_argument("--device", default="auto")
    ap.add_argument("--backbone", default=F.DEFAULT_BACKBONE)
    ap.add_argument("--min-points", type=int, default=3, help="Skip movies with fewer clicks")
    ap.add_argument("--max-movies", type=int, default=0)
    ap.add_argument("--skip-cv", action="store_true")
    ap.add_argument("--npy", action="append", default=[], help="Extra training-only patch dataset (.npy); repeatable")
    ap.add_argument("--npy-max", type=int, default=400, help="Patches sampled per .npy file")
    args = ap.parse_args(argv)

    cfg = F.FeatureConfig(backbone=args.backbone)
    cache = Path(args.cache) if args.cache else None
    t0 = time.time()
    pairs = D.discover_sidecar_pairs(args.raw_root)
    print(f"{len(pairs)} movie/CSV pairs under {args.raw_root}")
    movies: List[MovieFeatures] = []
    skipped = []
    used: List[dict] = []
    for i, (tif, csv) in enumerate(pairs):
        if args.max_movies and len(movies) >= args.max_movies:
            break
        try:
            n = len(D.drop_placeholders(D.read_xy_csv(csv)))
            if n < args.min_points:
                skipped.append((csv, f"{n} clicks"))
                continue
            for attempt in range(2):  # retry once after freeing memory
                try:
                    mv = D.annotate_movie(tif, csv, group=D.movie_group(tif, args.raw_root))
                    if not mv.meta.get("aligned", True):
                        break
                    mf = movie_features(mv, cfg, cache, args.device)
                    break
                except MemoryError:
                    import gc

                    gc.collect()
                    if attempt:
                        raise
            if not mv.meta.get("aligned", True):
                skipped.append((csv, f"clicks not aligned to spots (evidence {mv.offset_score:.1f}, "
                                     f"{100 * mv.meta.get('inside_crop', 0):.0f}% inside implied crop)"))
                continue
            movies.append(mf)
            used.append({"csv": csv, "offset": list(mv.offset), "evidence": round(mv.offset_score, 2),
                         "region": list(mv.region), "clicks": int(len(mf.gt_xy)), "group": mv.group})
            print(f"[{i + 1}/{len(pairs)}] {mv.name}: {len(mf.gt_xy)} clicks, {int(mf.detected.sum())} candidates, "
                  f"offset {mv.offset}, {time.time() - t0:.0f}s", flush=True)
        except Exception as exc:  # keep going; report at the end
            skipped.append((csv, f"error: {exc}"))
            print(f"[{i + 1}/{len(pairs)}] skipped {csv}: {exc}", file=sys.stderr, flush=True)
    if not movies:
        print("No usable annotated movies.", file=sys.stderr)
        return 1
    n_movies = len(movies)
    for npy in args.npy:
        try:
            extra = patch_dataset_features(npy, cfg, cache, args.device, max_records=args.npy_max)
            movies.extend(extra)
            print(f"+ {npy}: {sum(len(m.gt_xy) for m in extra)} clicks in patches (training only)", flush=True)
        except Exception as exc:
            skipped.append((npy, f"error: {exc}"))
            print(f"skipped {npy}: {exc}", file=sys.stderr, flush=True)
    report: dict = {"n_movies": n_movies, "n_clicks": int(sum(len(m.gt_xy) for m in movies[:n_movies])),
                    "npy_extra": [{"file": m.group, "clicks": int(len(m.gt_xy))} for m in movies[n_movies:]],
                    "groups": sorted({m.group for m in movies}), "movies": used, "skipped": skipped,
                    "config": cfg.to_dict(),
                    "match_radius_px": MATCH_RADIUS}
    if not args.skip_cv:
        cv = cross_validate(movies, cfg, args.folds, args.epochs, args.device)
        report["cross_validation"] = cv
        print(json.dumps(cv["summary"], indent=1))
        print(f"candidate recall: {cv['candidate_recall']:.3f}")
    model = fit_final(movies, cfg, args.epochs, args.device)
    model.metrics = report.get("cross_validation", {}).get("summary", {})
    model.info.update({"trained_on": report["n_movies"], "clicks": report["n_clicks"], "groups": report["groups"]})
    model.save(args.out)
    print(f"saved {args.out} (threshold {model.threshold:.3f}) in {time.time() - t0:.0f}s")
    if args.report:
        Path(args.report).write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
