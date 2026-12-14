"""Download and verify the pinned Timestral checkpoints for offline inference.

For example, run `python scripts/prepare_ev_timestral.py 123 --weights-dir /srv/timestral`.
The worker then uses `EV_TIMESTRAL_WEIGHTS_DIR=/srv/timestral` with size 123.
Install Timestral v1.0.0 in the worker environment with the pinned requirement
`timestral @ git+https://github.com/mistralai/timestral.git@a534bdbd244d64f3d9d743f46c7bf6fc330ed4ff`.
"""

import argparse
import hashlib
import os
import shutil
import tempfile
from pathlib import Path
from urllib.request import urlopen


# Revisions and model digests from the benchmark's Hugging Face model metadata.
_CHECKPOINTS = {
    123: (
        "5a147287addda85f6acd8da3fb8858fe9af7e8f7",
        "7bb4c042fb2d2ed6469b6758ba380dfeda3ab32df47690a87aec1527bdae79bf",
        "599fafa73cadbbc800b5a346ca900fa741ee3e5fd22e3b4a4430e151e74f4bc2",
    ),
    209: (
        "9874d252ab0aae16f7f7c999f98f98d6ad7d8365",
        "1764139bb6d37ee5ff543f470495c086cfa6c373f7134fc61c7e3d844538bfd8",
        "1456effb9927e3daa8c7234f10497e3424233869245a9c72b8ecebaf7ad2b7fa",
    ),
}
_LICENSE_SHA256 = "648194727930df730890e9f9affdbcc5c930d406d6829559b25ca3d5a973fc8c"


def _verify(path: Path, expected_sha256: str) -> None:
    with path.open("rb") as file:
        actual_sha256 = hashlib.file_digest(file, "sha256").hexdigest()
    if actual_sha256 != expected_sha256:
        raise ValueError(f"SHA-256 mismatch for {path}")


def prepare(size: int, root: Path) -> Path:
    revision, config_sha256, weights_sha256 = _CHECKPOINTS[size]
    files = {
        "config.json": config_sha256,
        "model.safetensors": weights_sha256,
        "LICENSE": _LICENSE_SHA256,
    }
    root.mkdir(parents=True, exist_ok=True)
    destination = root / str(size)
    if destination.exists():
        for filename, digest in files.items():
            _verify(destination / filename, digest)
        return destination

    base_url = f"https://huggingface.co/mistralai/Timestral-{size}M/resolve/{revision}"
    with tempfile.TemporaryDirectory(dir=root) as temp_dir:
        staging = Path(temp_dir) / str(size)
        staging.mkdir()
        for filename, digest in files.items():
            path = staging / filename
            with urlopen(f"{base_url}/{filename}", timeout=60) as response, path.open("wb") as output:
                shutil.copyfileobj(response, output, length=1024 * 1024)
            _verify(path, digest)
        staging.rename(destination)
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("size", type=int, choices=_CHECKPOINTS)
    parser.add_argument("--weights-dir", default=os.environ.get("EV_TIMESTRAL_WEIGHTS_DIR"))
    args = parser.parse_args()
    if not args.weights_dir:
        parser.error("set EV_TIMESTRAL_WEIGHTS_DIR or pass --weights-dir")
    print(prepare(args.size, Path(args.weights_dir).expanduser().resolve()))
