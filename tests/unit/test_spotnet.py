"""Learned spot picker (DINOv3 + MLP), sidecar import and threshold fixes."""

from __future__ import annotations

import pickle
from pathlib import Path

import numpy as np
import pytest

from phage_annotator.analysis.threshold import AUTO_METHODS, compute_threshold
from phage_annotator.io.readers.annotations import detect_format, parse_xy_px_csv, xy_px_offset
from phage_annotator.spotnet import data as D
from phage_annotator.spotnet import features as F


def _movie(rng, n_spots=30, size=200, frames=8, crop=100):
    """Synthetic movie with Gaussian spots inside a centred crop; returns stack and absolute spot xy."""
    yy, xx = np.mgrid[:size, :size]
    off = (size - crop) // 2
    pts = []
    while len(pts) < n_spots:  # well-separated spots (>= 8 px apart)
        p = rng.uniform(off + 6, off + crop - 6, 2)
        if all(np.hypot(*(p - q)) >= 8 for q in pts):
            pts.append(p)
    pts = np.array(pts)
    img = np.zeros((size, size), np.float32)
    for x, y in pts:
        img += 60 * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * 1.4**2))
    # decoys outside the crop and a few dim blobs inside
    for x, y in rng.uniform(5, size - 5, (15, 2)):
        img += 25 * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * 3.5**2))
    stack = np.stack([rng.poisson(img + 100).astype(np.float32) for _ in range(frames)])
    return stack, pts


def test_all_threshold_methods_work():
    rng = np.random.default_rng(0)
    img = np.concatenate([rng.normal(100, 10, 20000), rng.normal(200, 15, 4000)])
    for method in AUTO_METHODS:
        thr = compute_threshold(img, method)
        assert np.isfinite(thr), method
        assert img.min() <= thr <= img.max(), method
    assert compute_threshold(img, "Otsu") == pytest.approx(150, abs=15)


def test_offset_estimation_recovers_crop(tmp_path: Path):
    rng = np.random.default_rng(1)
    stack, pts = _movie(rng)
    off = 50
    csv = tmp_path / "movie.csv"
    rel = pts - off
    csv.write_text(",x px,y px\n" + "\n".join(f"{i},{int(round(x))},{int(round(y))}" for i, (x, y) in enumerate(rel)) + "\n0,1,0\n")
    import tifffile

    tifffile.imwrite(tmp_path / "movie.tif", stack.astype(np.uint16))
    assert detect_format(csv) == "xy_px"
    ox, oy, ev = xy_px_offset(csv)  # finds movie.tif next to the CSV
    assert abs(ox - off) <= 1 and abs(oy - off) <= 1 and ev > 5
    kps = parse_xy_px_csv(csv, "movie", offset_xy=(ox, oy))
    assert len(kps) == len(pts)  # the (1, 0) placeholder is dropped
    assert all(k.t == -1 and k.z == -1 for k in kps)
    mv = D.annotate_movie(str(tmp_path / "movie.tif"), str(csv), crop=100)
    assert mv.meta["aligned"]
    assert np.allclose(mv.region, (off, off, off + 100, off + 100), atol=2)


def test_patch_record_layouts_and_safe_loader(tmp_path: Path):
    patch = np.random.default_rng(2).random((64, 64, 20))
    rec12 = [patch, np.zeros((64, 64)), 2.0, 0.02, 0.1, 100.0, [-10, -60], [-5, -40], (305, 236), "a.tif", "cond", [1]]
    rec10 = [patch.astype(np.uint16), np.zeros((64, 64)), 2.0, 0, 1, [3, 41], [8, 18], 0, 0, "cond"]
    rec8 = [np.ones((128, 128), np.uint16), np.zeros((128, 128)), 2.0, [1, 52], [4, 91], 0, 0, "cond"]
    img, pts, origin, src = D.decode_patch_record(rec12)
    assert img.shape == (64, 64) and origin == (305, 236) and src == "a.tif"
    assert pts.tolist() == [[54.0, 59.0], [4.0, 24.0]]  # x = dx + 64, y = dy + 64
    assert D.decode_patch_record(rec10)[1].tolist() == [[3.0, 8.0], [41.0, 18.0]]
    assert D.decode_patch_record(rec8)[1].tolist() == [[1.0, 4.0], [52.0, 91.0]]

    arr = np.empty(3, dtype=object)
    arr[0], arr[1], arr[2] = [rec10, rec10], [rec10], []
    np.save(tmp_path / "ds.npy", arr, allow_pickle=True)
    samples = list(D.iter_patch_dataset(tmp_path / "ds.npy"))
    assert len(samples) == 3 and [s.split for s in samples] == [0, 0, 1]

    class Evil:
        def __reduce__(self):
            return (print, ("pwned",))

    bad = np.empty(1, dtype=object)
    bad[0] = Evil()
    np.save(tmp_path / "bad.npy", bad, allow_pickle=True)
    with pytest.raises(pickle.UnpicklingError):
        D.safe_load_npy(tmp_path / "bad.npy")


def test_candidates_and_matching():
    rng = np.random.default_rng(3)
    stack, pts = _movie(rng)
    cfg = F.FeatureConfig(use_dino=False)
    cand = F.detect_candidates(stack.mean(0), cfg, region=(50, 50, 150, 150))
    pi, gi = F.match_points(cand, pts, 3.0)
    assert len(gi) / len(pts) > 0.9  # high-recall proposals
    s = F.detection_scores(pts + 0.5, pts)
    assert s["f1"] == 1.0
    hand = F.handcrafted_features(stack.mean(0), cand, cfg, stack)
    assert hand.shape == (len(cand), len(F.HAND_FEATURE_NAMES)) and np.isfinite(hand).all()


def test_train_save_load_predict_handcrafted(tmp_path: Path):
    """End-to-end without the DINO backbone (fast, offline)."""
    from phage_annotator.spotnet.model import SpotNet
    from phage_annotator.spotnet.predictor import DinoMLPSuggestionModel
    from phage_annotator.spotnet.train import features_for_image, finetune_on_image
    from phage_annotator.spotnet.model import train_spotnet

    pytest.importorskip("torch")
    rng = np.random.default_rng(4)
    cfg = F.FeatureConfig(use_dino=False)
    feats = []
    for _ in range(3):
        stack, pts = _movie(rng)
        feats.append(features_for_image(stack.mean(0), stack, pts, (50, 50, 150, 150), cfg, "cpu"))
    h = np.concatenate([f.hand for f in feats])
    y = np.concatenate([f.label for f in feats])
    net = train_spotnet(h, np.zeros((len(h), 0), np.float32), y, cfg, epochs=30, device="cpu")
    from phage_annotator.spotnet.train import best_threshold

    scores = [net.predict_proba(f.hand[f.detected], np.zeros((int(f.detected.sum()), 0), np.float32)) for f in feats]
    net.threshold = best_threshold(feats, scores, [f.xy[f.detected] for f in feats])
    path = net.save(tmp_path / "m.pt")
    loaded = SpotNet.load(path)
    model = DinoMLPSuggestionModel(net=loaded, device="cpu")

    stack, pts = _movie(rng)
    rows = model.predict_from_stack(stack, image_id=0, image_name="m", label="phage", roi_shape="box",
                                    roi_rect=(50, 50, 100, 100), threshold_min_score=loaded.threshold)
    xy = np.array([[r.x, r.y] for r in rows])
    s = F.detection_scores(xy, pts)
    assert s["recall"] > 0.8 and s["precision"] > 0.8, s
    assert rows[0].source_model == "dinov3_mlp" and "p_phage" in rows[0].score_components

    tuned, stats = finetune_on_image(loaded, stack.mean(0), stack, pts, (50, 50, 150, 150), epochs=5, device="cpu")
    assert stats["positives"] >= len(pts) * 0.9 and tuned.info["finetuned"] == 1


def test_dino_features_shape():
    """DINOv3 dense features (skipped when timm or the weights are unavailable)."""
    pytest.importorskip("timm")
    pytest.importorskip("torch")
    try:
        bb = F.DinoBackbone.get(F.DEFAULT_BACKBONE, "cpu")
    except Exception as exc:  # no network / no cached weights
        pytest.skip(f"DINOv3 weights unavailable: {exc}")
    rng = np.random.default_rng(5)
    stack, pts = _movie(rng, size=160, crop=96)
    cfg = F.FeatureConfig()
    d = F.dino_features(stack.mean(0), pts, cfg, region=(32, 32, 128, 128), device="cpu")
    assert d.shape == (len(pts), bb.dim) and np.isfinite(d).all()
