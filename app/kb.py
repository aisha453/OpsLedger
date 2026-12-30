"""Knowledge base loader and search (BM25 keyword + optional hybrid RRF)."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path

KB_DIR = Path(__file__).resolve().parent.parent / "kb"
_TOKEN_RE = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class PolicyChunk:
    chunk_id: str
    doc_title: str
    section: str
    effective_date: str
    text: str

    @property
    def citation(self) -> str:
        return f"[{self.doc_title} {self.section}]"


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def load_kb(kb_dir: Path = KB_DIR) -> list[PolicyChunk]:
    """Parse markdown policy files into section-level chunks."""
    chunks: list[PolicyChunk] = []
    for path in sorted(kb_dir.glob("*.md")):
        raw = path.read_text(encoding="utf-8")
        lines = raw.splitlines()
        doc_title = path.stem
        effective_date = ""
        for line in lines[:5]:
            if line.startswith("# "):
                doc_title = line[2:].strip()
            elif line.lower().startswith("effective:"):
                effective_date = line.split(":", 1)[1].strip()

        current_section = "§0"
        current_title = ""
        buf: list[str] = []

        def flush() -> None:
            body = "\n".join(buf).strip()
            if body:
                sec_label = current_section.split()[0]
                chunks.append(
                    PolicyChunk(
                        chunk_id=f"{path.stem}:{sec_label}",
                        doc_title=doc_title,
                        section=sec_label,
                        effective_date=effective_date,
                        text=f"{doc_title} {current_section} {current_title}\n{body}".strip(),
                    )
                )

        for line in lines:
            if line.startswith("## "):
                flush()
                buf = []
                header = line[3:].strip()
                parts = header.split(" ", 1)
                current_section = parts[0] if parts[0].startswith("§") else "§0"
                current_title = parts[1] if len(parts) > 1 else header
            elif not line.startswith("# ") and not line.lower().startswith("effective:"):
                buf.append(line)
        flush()
    return chunks


class PolicyIndex:
    """In-memory BM25 + TF-IDF cosine index over the 10 policy documents."""

    def __init__(self, chunks: list[PolicyChunk] | None = None) -> None:
        self.chunks = chunks if chunks is not None else load_kb()
        self._tokens = [_tokenize(c.text) for c in self.chunks]
        self._n = len(self.chunks)
        self._avgdl = sum(len(t) for t in self._tokens) / max(self._n, 1)
        self._df: dict[str, int] = {}
        for doc_tokens in self._tokens:
            for tok in set(doc_tokens):
                self._df[tok] = self._df.get(tok, 0) + 1

    def _bm25_scores(self, q_tokens: list[str], k1: float = 1.5, b: float = 0.75) -> list[float]:
        scores = [0.0] * self._n
        for idx, doc_tokens in enumerate(self._tokens):
            if not doc_tokens:
                continue
            tf_map: dict[str, int] = {}
            for t in doc_tokens:
                tf_map[t] = tf_map.get(t, 0) + 1
            dl = len(doc_tokens)
            score = 0.0
            for qt in q_tokens:
                df = self._df.get(qt, 0)
                if df == 0:
                    continue
                idf = math.log((self._n - df + 0.5) / (df + 0.5) + 1.0)
                tf = tf_map.get(qt, 0)
                denom = tf + k1 * (1.0 - b + b * dl / max(self._avgdl, 1.0))
                score += idf * (tf * (k1 + 1.0)) / max(denom, 1e-9)
            scores[idx] = score
        return scores

    def _tfidf_cosine_scores(self, q_tokens: list[str]) -> list[float]:
        """Dense-style TF-IDF cosine similarity over character trigrams + tokens."""
        def vec(tokens: list[str]) -> dict[str, float]:
            counts: dict[str, int] = {}
            for t in tokens:
                counts[t] = counts.get(t, 0) + 1
                if len(t) >= 3:
                    for i in range(len(t) - 2):
                        tri = f"~{t[i:i+3]}"
                        counts[tri] = counts.get(tri, 0) + 1
            return {k: 1.0 + math.log(v) for k, v in counts.items()}

        q_vec = vec(q_tokens)
        q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0
        scores: list[float] = []
        for doc_tokens in self._tokens:
            d_vec = vec(doc_tokens)
            d_norm = math.sqrt(sum(v * v for v in d_vec.values())) or 1.0
            dot = sum(q_vec[k] * d_vec.get(k, 0.0) for k in q_vec)
            scores.append(dot / (q_norm * d_norm))
        return scores

    def search(self, query: str, top_k: int = 5, mode: str = "hybrid") -> list[dict]:
        """Search policy chunks using 'bm25' or 'hybrid' (BM25 + TF-IDF RRF)."""
        q_tokens = _tokenize(query)
        if not q_tokens or not self.chunks:
            return []

        bm25 = self._bm25_scores(q_tokens)
        if mode == "bm25":
            ranked = sorted(range(self._n), key=lambda i: bm25[i], reverse=True)
            final_scores = bm25
        else:
            cos = self._tfidf_cosine_scores(q_tokens)
            bm25_rank = {idx: r for r, idx in enumerate(sorted(range(self._n), key=lambda i: bm25[i], reverse=True), 1)}
            cos_rank = {idx: r for r, idx in enumerate(sorted(range(self._n), key=lambda i: cos[i], reverse=True), 1)}
            rrf_k = 60.0
            final_scores = [
                (1.0 / (rrf_k + bm25_rank[i]) + 1.0 / (rrf_k + cos_rank[i]))
                if (bm25[i] > 0 or cos[i] > 0.02)
                else 0.0
                for i in range(self._n)
            ]
            ranked = sorted(range(self._n), key=lambda i: final_scores[i], reverse=True)

        results: list[dict] = []
        for idx in ranked[:top_k]:
            if final_scores[idx] <= 0:
                continue
            chunk = self.chunks[idx]
            results.append(
                {
                    "chunk_id": chunk.chunk_id,
                    "citation": chunk.citation,
                    "doc_title": chunk.doc_title,
                    "section": chunk.section,
                    "effective_date": chunk.effective_date,
                    "score": round(final_scores[idx], 4),
                    "text": chunk.text,
                }
            )
        return results
