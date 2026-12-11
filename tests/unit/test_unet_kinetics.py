"""Thesis U-Net counter (pre-processing, network, tiled inference) and the binding-kinetics fits."""

from __future__ import annotations

import os
from datetime import datetime

import numpy as np
import pytest

from phage_annotator.analysis import binding_kinetics as BK
from phage_annotator.unet.data import density_map, normalize_stack, roi_geometry, roi_mask
from phage_annotator.unet.predict import find_peaks


def test_normalisation_uses_roi_min_and_p9999():
    rng = np.random.default_rng(0)
    s = rng.normal(500, 50, (5, 200, 200)).astype(np.float32)
    s[:, 0, 0] = 1e6  # outside the circle: must not set the scale
    cx, cy, r = roi_geometry(s.shape[-2:], 300)
    assert (cx, cy, r) == (100.0, 100.0, 100.0)
    out, (lo, hi) = normalize_stack(s, 300)
    vals = out[:, roi_mask(s.shape[-2:], cx, cy, r)]
    assert vals.min() == pytest.approx(0.0, abs=1e-6)
    assert np.percentile(vals, 99.99) == pytest.approx(1.0, abs=1e-5)
    assert lo < hi < 1e6
    same, _ = normalize_stack(s.copy(), 300, inplace=True)
    np.testing.assert_allclose(same, out)


def test_density_map_sums_to_count_and_peaks_recovered():
    pts = np.array([[20, 20], [40, 25], [60, 60]], float)
    d = density_map(pts, (80, 80), sigma=2.0)
    assert d.sum() == pytest.approx(3.0, rel=1e-4)
    assert d.max() == pytest.approx(1 / (2 * np.pi * 4), rel=0.02)  # thesis maps peak at 0.0398
    xy, mass = find_peaks(d, threshold=0.3)
    assert len(xy) == 3
    assert {tuple(p) for p in xy.astype(int)} == {(20, 20), (40, 25), (60, 60)}
    assert np.all(mass > 0.8)


@pytest.mark.parametrize("mode", ["3d", "2.5d", "2.5d-ms", "2d"])
def test_network_shapes_and_counts(mode):
    torch = pytest.importorskip("torch")
    from phage_annotator.unet.model import UNetConfig, build_unet, counts_from_map, model_input

    cfg = UNetConfig(mode=mode, features=4)
    net = build_unet(cfg).eval()
    x = model_input(np.random.rand(2, 20, 64, 64).astype(np.float32), mode)
    with torch.no_grad():
        m = net(torch.from_numpy(x))
    assert m.shape == ((2, 1, 20, 64, 64) if mode == "3d" else (2, 1, 64, 64))
    assert (m >= 0).all()  # ReLU density head
    c = counts_from_map(m, cfg.alpha)
    assert c.shape == ((2, 20) if mode == "3d" else (2, 1))


def test_predictor_counts_whole_movie_and_roundtrip(tmp_path):
    torch = pytest.importorskip("torch")
    from phage_annotator.unet.model import UNetConfig, UNetCounter, build_unet
    from phage_annotator.unet.predict import UNetPredictor

    cfg = UNetConfig(mode="2.5d", features=4)
    net = build_unet(cfg)
    # make the head output a constant: density alpha/px**2... -> count == ROI area / 1e4 per pixel weight
    with torch.no_grad():
        for p in net.parameters():
            p.zero_()
        net.head.bias.fill_(1.0)  # map == 1 everywhere -> 1/alpha phages per pixel
    model = UNetCounter(config=cfg, state_dict={k: v.clone() for k, v in net.state_dict().items()})
    path = model.save(tmp_path / "m.pt")
    assert UNetCounter.is_unet_file(path)
    pred = UNetPredictor.from_file(path, device="cpu", stride=32, roi_radius=50)
    movie = np.random.default_rng(1).random((20, 150, 170)).astype(np.float32)
    res = pred.count_movie(movie)
    n_px = roi_mask((150, 170), *res.roi).sum()
    assert res.count == pytest.approx(n_px / cfg.alpha, rel=1e-4)
    assert res.density.shape == (150, 170)
    assert res.roi == (85.0, 75.0, 50.0)


def test_3d_predictor_preserves_per_frame_counts_across_tiles():
    torch = pytest.importorskip("torch")
    from phage_annotator.unet.model import UNetConfig, UNetCounter, build_unet
    from phage_annotator.unet.predict import UNetPredictor

    cfg = UNetConfig(mode="3d", features=2)
    net = build_unet(cfg)
    with torch.no_grad():
        for p in net.parameters():
            p.zero_()
        net.head.bias.fill_(1.0)
    model = UNetCounter(config=cfg, state_dict={k: v.clone() for k, v in net.state_dict().items()})
    pred = UNetPredictor(model, device="cpu", stride=32, roi_radius=35)
    movie = np.random.default_rng(2).random((20, 96, 96)).astype(np.float32)

    res = pred.count_movie(movie, roi=(48, 48, 35), normalized=True)

    expected = roi_mask((96, 96), *res.roi).sum() / cfg.alpha
    assert res.count == pytest.approx(expected, rel=1e-4)
    assert res.count_per_frame.shape == (cfg.frames,)
    np.testing.assert_allclose(res.count_per_frame, expected, rtol=1e-4)
    assert res.density.shape == (96, 96)


def test_langmuir_global_fit_recovers_constants():
    kon, koff, smax = 2e6, 5e-5, 0.15
    series = []
    rng = np.random.default_rng(0)
    for ab_nM in (0.0215, 0.215):
        t = np.logspace(2, 5.2, 25)
        c = 0.2 * ab_nM * 1e-9
        y = BK.langmuir(t, smax, kon, koff, c)
        err = 0.03 * y + 1e-5
        series.append({"t": t, "rho": y + rng.normal(0, 1, len(t)) * err * 0.3, "err": err, "c_M": c})
    fit = BK.fit_langmuir_global(series)
    assert fit["ok"]
    assert fit["kon"] == pytest.approx(kon, rel=0.15)
    assert fit["koff"] == pytest.approx(koff, rel=0.3)
    assert fit["KD"] == pytest.approx(koff / kon, rel=0.35)


def test_control_pairing_and_times(tmp_path):
    conds = [
        BK.Condition(folder="a", antigen="Nef", antigen_nM=0.1, antibody="Nef19", antibody_nM=0.0215, label="Rho"),
        BK.Condition(folder="b", antigen="Nef", antigen_nM=0.0, antibody="Nef19", antibody_nM=0.0215, label="Rho"),
        BK.Condition(folder="c", antigen="Nef", antigen_nM=0.0, antibody="Nef19", antibody_nM=0.0215, label="D488"),
        BK.Condition(folder="d", antigen="CD16", antigen_nM=0.1, antibody="C28", antibody_nM=0.21, label="Rho",
                     injection="2022-06-27 10:00:00"),
    ]
    assert BK.matching_control(conds, 0) == 1
    assert BK.matching_control(conds, 3) is None
    f = tmp_path / "Phage-Nef19_Rho_100nm_200ms_2022-06-22_19h42.tif"
    f.write_bytes(b"not a tiff")
    stamp, src = BK.acquisition_time(f)
    assert src == "filename" and stamp == datetime(2022, 6, 22, 19, 42)
    res = [BK.MovieResult(condition=0, path="x1", acquired="2022-06-22 19:42:00"),
           BK.MovieResult(condition=0, path="x2", acquired="2022-06-22 20:42:00"),
           BK.MovieResult(condition=3, path="x3", acquired="2022-06-27 11:00:00")]
    BK.assign_times(conds, res)
    assert [r.t_s for r in res] == [60.0, 3660.0, 3600.0]


def test_analyse_end_to_end_with_controls():
    from datetime import timedelta

    base = datetime(2022, 1, 1)
    inj = base.isoformat(sep=" ")
    conds = [BK.Condition(folder="p", antigen="Nef", antigen_nM=0.1, antibody="Nef19", antibody_nM=0.0215, injection=inj),
             BK.Condition(folder="n", antigen="Nef", antigen_nM=0.0, antibody="Nef19", antibody_nM=0.0215, injection=inj)]
    results = []
    for ci, scale in ((0, 1.0), (1, 0.05)):
        for k, tt in enumerate(np.logspace(2.5, 5, 12)):
            r = BK.MovieResult(condition=ci, path=f"{ci}_{k}", acquired=(base + timedelta(seconds=float(tt))).isoformat(sep=" "))
            BK.set_density(r, 2000 * scale * (1 - np.exp(-tt / 2e4)), 300)
            results.append(r)
    rep = BK.analyse(conds, results)
    assert rep.pairing == {0: 1}
    assert rep.controls[1]["ok"]
    area = np.pi * (300 * 0.069) ** 2
    assert rep.controls[1]["A"] == pytest.approx(100 / area, rel=0.2)
    spec = rep.specific[0]
    assert np.all(spec["rho"] <= rep.series(0)["rho"] + 1e-12)
    assert rep.systems["Nef–Nef19"]["ok"]
    import matplotlib

    matplotlib.use("Agg")
    fig = BK.plot_report(rep)
    assert len(fig.axes) == 2


def test_tables_roundtrip_without_recount(tmp_path):
    from datetime import timedelta

    base = datetime(2022, 1, 1)
    inj = base.isoformat(sep=" ")
    conds = [BK.Condition(folder=str(tmp_path / "p"), antigen="Nef", antigen_nM=0.1, antibody="Nef19", antibody_nM=0.0215,
                          injection=inj),
             BK.Condition(folder=str(tmp_path / "n"), antigen="Nef", antigen_nM=0.0, antibody="Nef19", antibody_nM=0.0215,
                          injection=inj)]
    results = []
    for ci, scale in ((0, 1.0), (1, 0.05)):
        for k, tt in enumerate(np.logspace(2.5, 5, 10)):
            r = BK.MovieResult(condition=ci, path=os.path.join(conds[ci].folder, f"m{k}.tif"),
                               acquired=(base + timedelta(seconds=float(tt))).isoformat(sep=" "))
            BK.set_density(r, 2000 * scale * (1 - np.exp(-tt / 2e4)), 300)
            results.append(r)
    rep = BK.analyse(conds, results)
    BK.write_tables(rep, str(tmp_path / "out"))
    conds2, results2, frac = BK.read_tables(str(tmp_path / "out"))
    assert [c.name for c in conds2] == [c.name for c in conds] and frac == pytest.approx(0.2)
    assert sorted(r.count for r in results2) == pytest.approx(sorted(r.count for r in results))
    rep2 = BK.analyse(conds2, results2)
    assert rep2.systems["Nef–Nef19"]["kon"] == pytest.approx(rep.systems["Nef–Nef19"]["kon"], rel=1e-6)
    assert BK.list_movies(BK.Condition(folder=str(tmp_path))) == []
    (tmp_path / "Predicted_map_x.tif").write_bytes(b"")
    (tmp_path / "movie.tif").write_bytes(b"")
    assert [os.path.basename(f) for f in BK.list_movies(BK.Condition(folder=str(tmp_path)))] == ["movie.tif"]
