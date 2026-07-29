"""
Builds and maintains the "KB Embeddings" box in the architecture diagram:
    ... --> Vector Search --> Audit Agent --> ...
                 ^
            KB Embeddings (built once, updated when articles change)

Reads a local snapshot of the knowledge base (one .md/.txt file per article
in --kb-dir — this should be the automated snapshot/backup discussed
earlier, not a live/editable copy) and produces a cache of embeddings,
re-embedding only articles whose content changed since the last run
(tracked via a content hash) so a biweekly refresh doesn't re-embed the
whole KB every cycle.

Usage:
    python kb_embeddings.py --kb-dir ./kb_snapshot --out kb_embeddings.json
"""

import argparse
import hashlib
import json
import os
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()

EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "gemini-embedding-001")


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_existing_cache(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        entries = json.load(f)
    return {e["article_id"]: e for e in entries}


def embed_texts(client: genai.Client, texts: list[str]) -> list[list[float]]:
    """Batch-embed a list of article bodies as retrieval documents."""
    response = client.models.embed_content(
        model=EMBEDDING_MODEL,
        contents=texts,
        config=types.EmbedContentConfig(task_type="RETRIEVAL_DOCUMENT"),
    )
    return [e.values for e in response.embeddings]


def build_embeddings(kb_dir: str, out_path: str, batch_size: int = 16) -> None:
    client = genai.Client()
    existing = load_existing_cache(out_path)

    articles = []
    for file_path in sorted(Path(kb_dir).glob("*")):
        if not file_path.is_file():
            continue
        text = file_path.read_text(encoding="utf-8")
        article_id = file_path.stem
        articles.append(
            {
                "article_id": article_id,
                "title": text.splitlines()[0].lstrip("# ").strip() if text else article_id,
                "text": text,
                "hash": content_hash(text),
            }
        )

    to_embed = [
        a for a in articles if existing.get(a["article_id"], {}).get("hash") != a["hash"]
    ]
    print(f"{len(articles)} article(s) in snapshot, {len(to_embed)} need (re)embedding")

    for i in range(0, len(to_embed), batch_size):
        batch = to_embed[i : i + batch_size]
        vectors = embed_texts(client, [a["text"] for a in batch])
        for article, vector in zip(batch, vectors):
            article["embedding"] = vector
        print(f"  embedded {min(i + batch_size, len(to_embed))}/{len(to_embed)}")

    # Merge: reused cached embeddings for unchanged articles, new ones for changed articles.
    by_id = {a["article_id"]: a for a in to_embed}
    final = []
    for a in articles:
        if a["article_id"] in by_id:
            final.append(by_id[a["article_id"]])
        else:
            cached = existing[a["article_id"]]
            final.append(cached)

    # Drop anything removed from the snapshot since the last run.
    removed = set(existing) - {a["article_id"] for a in articles}
    if removed:
        print(f"  {len(removed)} article(s) removed from snapshot, dropping from cache: {removed}")

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(final, f)

    print(f"Wrote {len(final)} embedding(s) to {out_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--kb-dir", required=True, help="Directory of KB snapshot files")
    parser.add_argument("--out", default="kb_embeddings.json")
    args = parser.parse_args()
    build_embeddings(args.kb_dir, args.out)
