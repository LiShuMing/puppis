"""Explicit offline BGE encoding, isolated from Lake and network access.

The subprocess boundary gives callers a real deadline and keeps optional torch
dependencies out of the default application environment. No model is global.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path


def verify_model(root: Path) -> tuple[dict, str]:
    """Verify a bounded local model manifest and every declared file."""
    root = root.resolve(strict=True)
    manifest = root / "manifest.json"
    if manifest.stat().st_size > 65536:
        raise ValueError("model manifest exceeds 64 KiB")
    spec = json.loads(manifest.read_text())
    if not isinstance(spec, dict):
        raise ValueError("model manifest must be an object")  # noqa: TRY004 -- invalid serialized manifest
    if (
        spec.get("model_id") != "BAAI/bge-small-zh-v1.5"
        or not isinstance(spec.get("revision"), str)
        or not re.fullmatch(r"[0-9a-f]{40}", spec["revision"])
        or spec.get("dimension") != 512
        or not isinstance(spec.get("query_prefix"), str)
        or len(spec["query_prefix"]) > 100
        or not isinstance(spec.get("files"), list)
        or not 1 <= len(spec["files"]) <= 32
    ):
        raise ValueError("unsupported local embedding model manifest")
    names = set()
    for entry in spec["files"]:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("path"), str)
            or type(entry.get("size")) is not int
            or not 0 <= entry["size"] <= 128 * 1024**2
            or not isinstance(entry.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
        ):
            raise ValueError("invalid model file metadata")
        path = (root / entry["path"]).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("model file escapes model directory")
        if path.stat().st_size != entry["size"] or entry["size"] > 128 * 1024**2:
            raise ValueError("model file size mismatch")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != entry["sha256"] or entry["path"] in names:
            raise ValueError("model file hash mismatch or duplicate")
        names.add(entry["path"])
    required = {
        "config.json",
        "model.safetensors",
        "tokenizer.json",
        "tokenizer_config.json",
        "special_tokens_map.json",
        "vocab.txt",
    }
    if not required <= names:
        raise ValueError("incomplete model manifest")
    # Auto classes may inspect configuration, but may never execute repository code.
    for name in ("config.json", "tokenizer_config.json"):
        config = json.loads((root / name).read_text())
        if not isinstance(config, dict) or "auto_map" in config:
            raise ValueError("custom model code is unsupported")
    identity = hashlib.sha256(
        json.dumps(spec, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    return spec, identity


class LocalEncoder:
    """An explicit CPU-only encoder with bounded private subprocess input."""

    def __init__(
        self, model_dir: Path, *, python: Path | None = None, timeout: float = 60
    ) -> None:
        if not 1 <= timeout <= 600:
            raise ValueError("encoder timeout must be 1..600 seconds")
        self.model_dir = model_dir.resolve()
        self.python = python or Path(sys.executable)
        self.timeout = timeout
        self.spec, self.identity = verify_model(self.model_dir)

    def encode(self, texts: list[str], *, query: bool = False) -> list[list[float]]:
        """Encode at most 256 texts; reject token overflow instead of truncating."""
        if not 1 <= len(texts) <= 256 or any(
            not isinstance(t, str) or len(t) > 2000 for t in texts
        ):
            raise ValueError("encoder accepts 1..256 texts of at most 2000 characters")
        env = dict(
            os.environ,
            HF_HUB_OFFLINE="1",
            TRANSFORMERS_OFFLINE="1",
            HF_HUB_DISABLE_TELEMETRY="1",
            HF_HUB_DISABLE_IMPLICIT_TOKEN="1",
            TOKENIZERS_PARALLELISM="false",
            OMP_NUM_THREADS="2",
            MKL_NUM_THREADS="2",
            HF_HOME=str(self.model_dir.parent / ".offline-cache"),
            TRANSFORMERS_CACHE=str(self.model_dir.parent / ".offline-cache"),
        )
        result = subprocess.run(
            [str(self.python), "-m", "analysis.local_embeddings", str(self.model_dir)],
            input=json.dumps(
                {"texts": texts, "query": query, "identity": self.identity}
            ),
            capture_output=True,
            text=True,
            timeout=self.timeout,
            env=env,
            check=False,
        )
        if result.returncode:
            # Optional dependency errors and tokenizer diagnostics may contain
            # private input; retain only the failure category at this boundary.
            raise ValueError("local_encoder_failed")
        if len(result.stdout) > 8 * 1024**2:
            raise ValueError("encoder output exceeds limit")
        vectors = json.loads(result.stdout)
        if len(vectors) != len(texts):
            raise ValueError("encoder returned wrong batch size")
        return vectors


def worker(model_dir: Path, payload: dict) -> list[list[float]]:
    """Load verified safetensors locally and apply BGE CLS pooling on CPU."""
    spec, identity = verify_model(model_dir)
    if payload["identity"] != identity:
        raise ValueError("model changed before encoding")
    # These are optional runtime dependencies, deliberately loaded only inside
    # the isolated worker; they do not conceal a project dependency cycle.
    transformers = importlib.import_module("transformers")
    torch = importlib.import_module("torch")
    torch.set_num_threads(2)
    tokenizer = transformers.AutoTokenizer.from_pretrained(
        str(model_dir), local_files_only=True, trust_remote_code=False
    )
    model = transformers.AutoModel.from_pretrained(
        str(model_dir),
        local_files_only=True,
        trust_remote_code=False,
        use_safetensors=True,
    ).eval()
    texts = [
        (spec["query_prefix"] if payload["query"] else "") + t for t in payload["texts"]
    ]
    result = []
    with torch.inference_mode():
        for start in range(0, len(texts), 16):
            tokens = tokenizer(
                texts[start : start + 16],
                padding=True,
                truncation=False,
                return_tensors="pt",
            )
            if tokens["input_ids"].shape[1] > 512:
                raise ValueError("embedding text exceeds 512 tokens")
            vectors = torch.nn.functional.normalize(
                model(**tokens).last_hidden_state[:, 0], p=2, dim=1
            )
            if vectors.shape[1] != spec["dimension"]:
                raise ValueError("model output dimension mismatch")
            result.extend(vectors.tolist())
    return result


if __name__ == "__main__":
    data = sys.stdin.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError("worker input exceeds limit")
    print(json.dumps(worker(Path(sys.argv[1]), json.loads(data))))
