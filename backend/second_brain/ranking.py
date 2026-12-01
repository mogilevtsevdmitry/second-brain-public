"""Optional offline cross-encoder; provisioning is separate from private-text inference."""

import json
import threading
from pathlib import Path

import numpy as np

MODEL = "BAAI/bge-reranker-v2-m3-int8"


class LocalReranker:
    def __init__(self, settings):
        self.settings = settings
        self.model = None
        self.lock = threading.Lock()

    def rank(self, query, documents):
        with self.lock:
            self.settings.check_storage()
            if self.model is None:
                directory = self.settings.data_dir / "models/rerank"
                marker = directory / "ready.json"
                if not marker.is_file():
                    return None
                info = json.loads(marker.read_text())
                path = Path(info.get("path") or "").resolve()
                if (
                    info.get("model") != MODEL
                    or not path.is_dir()
                    or not path.is_relative_to(directory.resolve())
                ):
                    return None
                from fastembed.rerank.cross_encoder import TextCrossEncoder

                self.model = TextCrossEncoder(
                    MODEL,
                    cache_dir=str(directory),
                    threads=4,
                    specific_model_path=str(path),
                    local_files_only=True,
                )
            scores = list(self.model.rerank(query=query, documents=documents, batch_size=4))
            if len(scores) != len(documents) or not np.isfinite(scores).all():
                return None
            return [float(score) for score in scores]
