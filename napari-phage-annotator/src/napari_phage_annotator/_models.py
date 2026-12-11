"""The two supported simple-mode counters and portable bundled model lookup."""
import os
from pathlib import Path
from types import SimpleNamespace

import numpy as np

MODEL_NAMES = {"dino_mlp": "DINOv3 + MLP", "unet": "U-Net density counter"}


def model_path(kind):
    import phage_annotator
    name = "spotnet_dinov3_vits16.pt" if kind == "dino_mlp" else "unet_counter.pt"
    env = os.environ.get("PHAGE_SPOTNET_MODEL" if kind == "dino_mlp" else "PHAGE_UNET_MODEL", "")
    if env and Path(env).is_file():
        return Path(env)
    package = Path(phage_annotator.__file__).resolve().parent
    for folder in [package / "bundled_models", *[p / "models" for p in package.parents]]:
        if (folder / name).is_file():
            return folder / name
    return None


class DinoROIPredictor:
    model_kind = "dino_mlp"

    def __init__(self, path, device="cpu"):
        from phage_annotator.spotnet.predictor import DinoMLPSuggestionModel
        self.picker = DinoMLPSuggestionModel.from_file(path, device=device)

    def predict_mask(self, stack, mask, progress=None, cancelled=None):
        if cancelled and cancelled():
            raise InterruptedError("cancelled")
        yy, xx = np.nonzero(mask)
        region = (int(xx.min()), int(yy.min()), int(xx.max())+1, int(yy.max())+1)
        if progress:
            progress(0, 1)
        xy, probabilities, _ = self.picker.score_image(stack.mean(0), stack, region)
        if cancelled and cancelled():
            raise InterruptedError("cancelled")
        from ._simple_workflow import inside
        keep = inside(xy, mask) & (probabilities >= self.picker.threshold)
        points, mass = xy[keep], probabilities[keep]
        density = np.zeros(mask.shape, np.float32)
        if len(points):
            ij = np.floor(points[:, ::-1]+.5).astype(int)
            np.add.at(density, (ij[:, 0], ij[:, 1]), 1)
        cx, cy = (xx.min()+xx.max())/2, (yy.min()+yy.max())/2
        if progress:
            progress(1, 1)
        return SimpleNamespace(count=int(len(points)), points_xy=points, point_mass=mass, density=density,
                               roi=(cx, cy, max(xx.max()-cx, yy.max()-cy)),
                               info={"model_kind": "dino_mlp", "threshold": self.picker.threshold,
                                     "count_method": "accepted spot positions"})


def load_predictor(kind, path, device="cpu"):
    if kind == "dino_mlp":
        return DinoROIPredictor(path, device)
    from phage_annotator.unet.predict import UNetPredictor
    return UNetPredictor.from_file(path, device=device)
