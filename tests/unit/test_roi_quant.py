"""Ground-truth checks of the physics-based ROI quantification and the Eq. 4.39 kinetics fit."""

import numpy as np
import pytest

from phage_annotator.analysis import kinetics_fit as KF
from phage_annotator.analysis.roi_quant import ROI, als_background_2d, bleach_correct, bleaching_fit, detect_spots


def _scene(seed=0, n=60, amp=60.0, sigma=1.5, noise=2.0, size=256):
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[:size, :size]
    bg = 20 + 15 * np.exp(-((xx - size / 2) ** 2 + (yy - size / 2) ** 2) / (2 * 120.0 ** 2))  # illumination profile
    pts = rng.uniform(12, size - 12, (n, 2))
    img = bg.copy()
    for x, y in pts:
        img += amp * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * sigma ** 2))
    return img + rng.normal(0, noise, img.shape), bg, pts, amp * 2 * np.pi * sigma ** 2


def test_als_runs_under_the_spots():
    img, bg, _, _ = _scene()
    est = als_background_2d(img)
    inner = (slice(16, -16), slice(16, -16))
    assert np.median(np.abs(est - bg)[inner]) < 2.0  # within the pixel noise
    assert np.percentile(est - bg, 99) < 6.0  # not pulled up by the phage spots


def test_bleaching_rate_is_recovered_and_corrected():
    k = 0.01
    rng = np.random.default_rng(1)
    frames = np.stack([100 + 400 * np.exp(-k * t) + rng.normal(0, 1, (32, 32)) for t in range(20)])
    fit = bleaching_fit(frames.mean(axis=(1, 2)) - 100)
    assert fit["k"] == pytest.approx(k, rel=0.05)
    out, info = bleach_correct(frames, np.ones((32, 32), bool), offset=100)
    assert info["applied"]
    m = out.mean(axis=(1, 2))
    assert np.ptp(m) / m.mean() < 0.01


def test_spots_found_with_correct_photometry():
    img, bg, pts, I_true = _scene(seed=3)
    sp = detect_spots(img - als_background_2d(img), k_snr=5)
    d = np.hypot(sp.xy[:, None, 0] - pts[None, :, 0], sp.xy[:, None, 1] - pts[None, :, 1])
    found = (d.min(axis=0) < 2).sum()
    assert found >= 0.9 * len(pts)
    assert len(sp) <= 1.1 * len(pts)
    # aperture r = 3 px holds 1 - exp(-9 / (2 sigma^2)) of a Gaussian spot
    expected = I_true * (1 - np.exp(-9 / (2 * 1.5 ** 2)))
    assert np.median(sp.intensity) == pytest.approx(expected, rel=0.15)


def test_square_and_circle_roi_masks():
    sq = ROI(10, 20, 30, 40).mask((100, 100))
    assert sq.sum() == 1200 and sq[20, 10] and not sq[19, 10]
    c = ROI(0, 0, 50, 50, "circle").mask((100, 100))
    assert c.sum() == pytest.approx(np.pi * 25 ** 2, rel=0.02)


def test_global_langmuir_fit_recovers_rates():
    kon, koff, smax = 2e5, 2e-4, 3.0
    rng = np.random.default_rng(0)
    t = np.repeat([30, 100, 300, 1000, 3000, 1e4, 3e4, 7e4], 3).astype(float)
    ser = []
    for ab in (0.02, 0.1, 0.4, 2.0):
        c = 0.2 * ab * 1e-9
        y = KF.langmuir(t, smax, kon, koff, c, 60)
        e = 0.05 * y + 1e-3
        ser.append(KF.Series(f"{ab}", t, y + rng.normal(0, e), e, c, "g"))
    f = KF.fit_global(ser, t_dead=60)
    assert f["ok"]
    assert f["kon"] == pytest.approx(kon, rel=0.15)
    assert f["koff"] == pytest.approx(koff, rel=0.3)
    assert f["smax"]["g"] == pytest.approx(smax, rel=0.1)


def test_heterogeneity_from_replicates():
    rng = np.random.default_rng(2)
    groups = []
    for mu in (1.0, 5.0, 20.0):
        for _ in range(10):
            rho = mu * (1 + 0.2 * rng.normal(size=4))
            groups.append((rho, np.full(4, 1e-6)))
    assert KF.heterogeneity(groups)["c"] == pytest.approx(0.2, abs=0.06)
