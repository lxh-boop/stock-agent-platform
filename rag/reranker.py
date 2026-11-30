from __future__ import annotations

import os
from typing import Any

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

from rag.schemas import RetrievalResult


DEFAULT_RERANKER_MODEL = "BAAI/bge-reranker-base"
DEFAULT_RERANKER_MAX_LENGTH = 256
DEFAULT_FINAL_RERANK_RESULTS = 5


class Reranker:
    def __init__(
        self,
        model_name: str = DEFAULT_RERANKER_MODEL,
        *,
        max_length: int = DEFAULT_RERANKER_MAX_LENGTH,
    ):
        self.model_name = model_name
        self.max_length = max(64, int(max_length))
        self.model = None
        self.available = False
        self.last_mode = "not_run"
        self.last_error = ""
        self._load_model()

    def _load_model(self) -> None:
        try:
            from sentence_transformers import CrossEncoder

            self.model = CrossEncoder(self.model_name, max_length=self.max_length, local_files_only=True)
            self.available = True
        except Exception:
            self.model = None
            self.available = False

    def rerank(
        self,
        query: str,
        candidate_chunks: list[RetrievalResult | dict[str, Any]],
        top_k: int = DEFAULT_FINAL_RERANK_RESULTS,
    ) -> list[RetrievalResult]:
        candidates = [
            item
            if isinstance(item, RetrievalResult)
            else RetrievalResult(
                chunk_id=item["chunk_id"],
                news_id=item.get("news_id", ""),
                chunk_text=item.get("chunk_text", ""),
                bm25_score=float(item.get("bm25_score", 0.0) or 0.0),
                dense_score=float(item.get("dense_score", 0.0) or 0.0),
                hybrid_score=float(item.get("hybrid_score", 0.0) or 0.0),
                metadata=dict(item.get("metadata") or {}),
            )
            for item in candidate_chunks
        ]
        self.last_mode = "empty"
        self.last_error = ""
        if not candidates:
            return []

        scores = None
        if self.available and self.model is not None:
            try:
                scores = self.model.predict([(query, item.chunk_text) for item in candidates])
                if len(scores) != len(candidates):
                    raise ValueError("reranker_score_count_mismatch")
            except Exception as exc:
                self.last_error = type(exc).__name__
                scores = None
        if scores is not None:
            self.last_mode = "cross_encoder"
            rows = [
                RetrievalResult(
                    **{
                        **item.to_dict(),
                        "rerank_score": float(score),
                    }
                )
                for item, score in zip(candidates, scores)
            ]
            rows.sort(key=lambda item: item.rerank_score, reverse=True)
        else:
            self.last_mode = "hybrid_score_fallback"
            rows = sorted(candidates, key=lambda item: item.hybrid_score, reverse=True)
            rows = [
                RetrievalResult(
                    **{
                        **item.to_dict(),
                        "rerank_score": float(item.hybrid_score),
                    }
                )
                for item in rows
            ]

        final_limit = min(
            DEFAULT_FINAL_RERANK_RESULTS,
            max(1, int(top_k or DEFAULT_FINAL_RERANK_RESULTS)),
        )
        ranked = []
        seen_documents: set[str] = set()
        for item in rows:
            metadata = dict(item.metadata or {})
            document_key = str(
                metadata.get("event_id")
                or metadata.get("document_id")
                or item.news_id
                or item.chunk_id
            )
            if document_key in seen_documents:
                continue
            seen_documents.add(document_key)
            ranked.append(
                RetrievalResult(
                    **{
                        **item.to_dict(),
                        "metadata": {
                            **metadata,
                            "graph_evidence_key": str(
                                metadata.get("graph_evidence_key")
                                or metadata.get("event_id")
                                or metadata.get("document_id")
                                or item.news_id
                                or item.chunk_id
                            ),
                        },
                        "final_rank": len(ranked) + 1,
                    }
                )
            )
            if len(ranked) >= final_limit:
                break
        return ranked
