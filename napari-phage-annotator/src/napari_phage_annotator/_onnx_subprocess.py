"""Run ONNX Runtime outside the napari process.

On Windows, PyQt5 bundles an older MSVC runtime than onnxruntime needs; once
Qt has loaded it, ``import onnxruntime`` can crash the whole process. This
module runs density inference, provider listing and metadata reads in a
separate interpreter that never imports Qt.

CLI (used by :func:`run`)::

    python path/to/_onnx_subprocess.py <job.json>

``job.json`` holds ``{"mode": ..., "input": npz, "output": npz|json, "options": {...}}``.
This module must not import Qt or napari.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np


def needs_subprocess() -> bool:
    """True when importing onnxruntime in-process is unsafe (Windows, not yet imported)."""
    return sys.platform == "win32" and "onnxruntime" not in sys.modules


def _child_env() -> Dict[str, str]:
    env = dict(os.environ)
    paths = [p for p in sys.path if p and Path(p).exists()]
    env["PYTHONPATH"] = os.pathsep.join(paths + [env.get("PYTHONPATH", "")]).strip(os.pathsep)
    env.pop("QT_API", None)
    return env


def run(mode: str, options: Dict[str, Any], frames: Optional[np.ndarray] = None,
        roi_mask: Optional[np.ndarray] = None, is_cancelled: Optional[Callable[[], bool]] = None,
        timeout: float = 3600.0) -> Any:
    """Run ``mode`` (``density`` | ``providers`` | ``metadata``) in a child interpreter."""
    with tempfile.TemporaryDirectory(prefix="phage_onnx_") as tmp:
        tmp_path = Path(tmp)
        job = {"mode": mode, "options": options, "output": str(tmp_path / "out.npz")}
        if frames is not None:
            payload = {"frames": np.asarray(frames, dtype=np.float32)}
            if roi_mask is not None:
                payload["roi_mask"] = np.asarray(roi_mask, dtype=bool)
            np.savez(tmp_path / "in.npz", **payload)
            job["input"] = str(tmp_path / "in.npz")
        job_path = tmp_path / "job.json"
        job_path.write_text(json.dumps(job), encoding="utf-8")
        proc = subprocess.Popen(
            # Run by path (not -m) so the plugin package __init__, which imports Qt, is not executed.
            [sys.executable, str(Path(__file__).resolve()), str(job_path)],
            env=_child_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        waited = 0.0
        while proc.poll() is None:
            try:
                proc.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                waited += 0.25
                if (is_cancelled is not None and is_cancelled()) or waited > timeout:
                    proc.kill()
                    proc.wait()
                    return None
        _out, err = proc.communicate()
        if proc.returncode != 0:
            tail = (err or "").strip().splitlines()[-1:] or [f"exit code {proc.returncode}"]
            raise RuntimeError(f"ONNX subprocess failed: {tail[0]}")
        # Read fully and close before the temp dir is removed (Windows file locks).
        with np.load(job["output"], allow_pickle=False) as result:
            meta = json.loads(str(result["meta"]))
            maps = np.array(result["maps"]) if mode == "density" else None
        if mode == "density":
            return maps, meta["rows"]
        return meta["value"]


# ----------------------------------------------------------------- child side


def _density(job: Dict[str, Any]) -> None:
    from phage_annotator.algorithms.onnx_infer import OnnxDensityOptions, load_onnx_session, run_onnx_density

    with np.load(job["input"]) as data:
        frames = np.array(data["frames"])
        roi = np.array(data["roi_mask"]) if "roi_mask" in data.files else None
    opts = OnnxDensityOptions(**job["options"])
    session = load_onnx_session(opts.model_path, opts.execution_provider)
    maps, rows = [], []
    for frame in frames:
        res = run_onnx_density(frame, opts, session=session, roi_mask=roi)
        maps.append(np.asarray(res.density_map, dtype=np.float32))
        rows.append([float(res.count_total), None if res.count_roi is None else float(res.count_roi),
                     int(res.tiles_processed), float(res.runtime_ms)])
    np.savez(job["output"], maps=np.stack(maps), meta=json.dumps({"rows": rows}))


def _simple(job: Dict[str, Any]) -> None:
    from phage_annotator.algorithms import onnx_infer

    if job["mode"] == "providers":
        value: Any = list(onnx_infer.list_available_providers())
    else:
        opts = job["options"]
        session = onnx_infer.load_onnx_session(opts["model_path"], opts.get("execution_provider", "auto"))
        value = onnx_infer.get_model_metadata(session)
    np.savez(job["output"], meta=json.dumps({"value": value}, default=str))


def main(argv: Sequence[str]) -> int:
    job = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    if job["mode"] == "density":
        _density(job)
    else:
        _simple(job)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
