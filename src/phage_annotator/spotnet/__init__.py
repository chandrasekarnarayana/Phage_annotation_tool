"""Learned spot picking: DINOv3 features + MLP head (replaces the rule-based scoring).

Torch and timm are imported lazily, so importing this package is cheap.

* :mod:`.data` - training data from sidecar CSVs and old ``.npy`` patch datasets
* :mod:`.features` - candidate proposals, handcrafted and DINOv3 features
* :mod:`.model` - the MLP head, training and the ``.pt`` model file
* :mod:`.predictor` - :class:`DinoMLPSuggestionModel` for the assist panel
* :mod:`.train` - ``phage-annotator-train-spotnet`` command line
"""

from phage_annotator.spotnet.features import FeatureConfig, detection_scores, match_points

__all__ = ["FeatureConfig", "detection_scores", "match_points"]
