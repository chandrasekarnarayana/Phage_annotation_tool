"""Thesis U-Net: phage density maps and counts with a count-based loss (Subramani Narayana 2025, ch. 4).

Torch is imported lazily, so importing this package is cheap.

* :mod:`.model` - 2D / 2.5D / 3D U-Net with a ReLU density head and a summed count output, and the ``.pt`` file
* :mod:`.data` - image-level normalisation, ROI patching, density targets and the patch bank
* :mod:`.train` - cross-validated training (``phage-annotator-train-unet``)
* :mod:`.predict` - whole-movie counts, density maps and phage positions
"""

from phage_annotator.unet.data import NormConfig, normalize_stack, roi_geometry

__all__ = ["NormConfig", "normalize_stack", "roi_geometry"]
