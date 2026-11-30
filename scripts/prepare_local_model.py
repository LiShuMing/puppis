"""Explicit download of the pinned PUBLIC BGE model; never accepts source text."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path
from urllib.parse import quote

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from analysis.artifacts import write_json
from analysis.local_embeddings import verify_model


def prepare(spec_path: Path, output: Path) -> None:
    """Download a fixed model into a new directory and verify every file digest.

    Uses no authentication or corpus input. Partial files remain for diagnosis;
    the final manifest is published only after all expected bytes are present.
    """
    if spec_path.stat().st_size > 65536:
        raise ValueError("model specification exceeds 64 KiB")
    spec = json.loads(spec_path.read_text())
    if (
        spec.get("model_id") != "BAAI/bge-small-zh-v1.5"
        or spec.get("origin") != "https://modelscope.cn/AI-ModelScope/bge-small-zh-v1.5"
    ):
        raise ValueError("only the pinned public BGE source is supported")
    if (
        spec.get("revision") != "b7b841ce366cce9454e10934fd8ad91dd4e5913d"
        or not 1 <= len(spec["files"]) <= 32
    ):
        raise ValueError("unsupported public model revision")
    output = output.resolve()
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    deadline = time.monotonic() + 600
    total = 0
    with httpx.Client(
        transport=httpx.HTTPTransport(local_address="0.0.0.0"),
        timeout=45,
        follow_redirects=True,
        trust_env=False,
    ) as client:
        for entry in spec["files"]:
            dest = (output / entry["path"]).resolve()
            if not dest.is_relative_to(output) or entry["size"] > 128 * 1024**2:
                raise ValueError("invalid public model path or size")
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            url = f"{spec['origin'].replace('https://modelscope.cn/', 'https://modelscope.cn/api/v1/models/')}/repo?Revision={spec['revision']}&FilePath={quote(entry['path'])}"
            digest, size = hashlib.sha256(), 0
            with client.stream("GET", url) as response, dest.open("xb") as stream:
                dest.chmod(0o600)
                response.raise_for_status()
                for block in response.iter_bytes(1024 * 1024):
                    size += len(block)
                    total += len(block)
                    if (
                        size > entry["size"]
                        or total > 128 * 1024**2
                        or time.monotonic() > deadline
                    ):
                        raise ValueError("public model download bound exceeded")
                    digest.update(block)
                    stream.write(block)
            if size != entry["size"] or digest.hexdigest() != entry["sha256"]:
                raise ValueError("public model digest mismatch")
            print(
                json.dumps({"file": entry["path"], "verified_bytes": size}), flush=True
            )
    write_json(output / "manifest.json", spec)
    _, identity = verify_model(output)
    print(json.dumps({"status": "verified", "identity": identity}))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--spec",
        type=Path,
        default=Path(__file__).resolve().parents[1]
        / "config/models/bge-small-zh-v1.5.json",
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    prepare(args.spec, args.output)


if __name__ == "__main__":
    main()
