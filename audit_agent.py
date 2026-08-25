"""
Stage 2 of the Article Audit Tool pipeline:
    ... --> Vector Search --> Audit Agent --> Structured Report

Takes the features extracted in Stage 1 (extracted_features.json, produced
by parse_patch_notes.py) plus the cached KB embeddings (kb_embeddings.json,
produced by kb_embeddings.py), retrieves the most relevant existing KB
articles for each new/changed feature, and asks Gemini 3.7 Flash to
recommend what should happen to each candidate article: leave it alone,
update it, flag it for removal, or note that a new article is needed.
Gemini 3.7 Flash is the single model used across the whole pipeline now —
Stage 1 (parse_patch_notes.py) and Stage 2 (this file) both run on it.

Output is forced into a fixed JSON shape via response_schema (Gemini's
structured-output mechanism — same approach parse_patch_notes.py uses for
Stage 1), not free-text parsing.

Usage:
    python audit_agent.py --features extracted_features.json \
        --kb-embeddings kb_embeddings.json --out audit_report.json
"""

import argparse
import json
import os
from typing import Literal

import numpy as np
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel

load_dotenv()

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.7-flash")
EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "gemini-embedding-001")
TOP_K = int(os.environ.get("AUDIT_TOP_K", "5"))


class Finding(BaseModel):
    """One audit outcome for a single candidate article against one feature."""

    article_id: str | None
    article_title: str
    recommended_action: Literal["no_change", "update", "flag_for_removal", "create_new_article"]
    reasoning: str
    suggested_edit: str | None = None


class AuditResult(BaseModel):
    """Record the audit outcome for one released feature against the
    knowledge base articles it might affect."""

    feature_name: str
    feature_flagged: bool = False
    findings: list[Finding]


SYSTEM_PROMPT = """You are auditing a customer-facing knowledge base against \
a product's release notes. For each feature you're given, and the candidate \
KB articles retrieved as possibly related to it, decide per-article whether \
the article needs no_change, an update, should be flagged for removal \
(e.g. it describes behavior the feature just replaced or removed), or \
whether none of the candidates cover this feature and a new article should \
be created (create_new_article, with article_id set to null).

Only recommend flag_for_removal when the release notes clearly state the \
old behavior no longer applies — do not guess. Ground every recommendation \
in the specific text of the feature and the article; do not invent details \
that aren't present in either. If a feature is Internal Only, still record \
a finding but lean toward no_change unless internal process docs are \
clearly affected — internal-only features should not trigger client-facing \
KB edits.

If the feature is marked as behind a feature flag, say so explicitly in \
the reasoning for every finding on that feature, and lean toward no_change \
or a cautious/conditional update rather than a full public-facing rewrite \
— the KB shouldn't describe functionality most clients can't actually see \
yet.
"""


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    a_norm = a / np.linalg.norm(a, axis=1, keepdims=True)
    b_norm = b / np.linalg.norm(b)
    return a_norm @ b_norm


def embed_query(client: genai.Client, text: str) -> np.ndarray:
    response = client.models.embed_content(
        model=EMBEDDING_MODEL,
        contents=text,
        config=types.EmbedContentConfig(task_type="RETRIEVAL_QUERY"),
    )
    return np.array(response.embeddings[0].values)


def retrieve_candidates(query_vec: np.ndarray, kb_entries: list[dict], top_k: int) -> list[dict]:
    matrix = np.array([e["embedding"] for e in kb_entries])
    scores = cosine_similarity(matrix, query_vec)
    ranked = sorted(zip(kb_entries, scores), key=lambda pair: pair[1], reverse=True)
    return [entry for entry, _score in ranked[:top_k]]


def audit_feature(client: genai.Client, feature: dict, candidates: list[dict]) -> dict:
    candidate_text = "\n\n".join(
        f"[article_id: {c['article_id']}] {c['title']}\n{c['text'][:2000]}" for c in candidates
    )
    # Pulled straight from Stage 1's deterministic keyword match, not
    # re-derived here - just surfaced to the model as context so its
    # reasoning can reference it.
    feature_flagged = bool(feature.get("feature_flagged", False))
    flag_note = (
        "\n\nNote: this feature is behind a feature flag / feature-flagged "
        "per the release notes — call this out explicitly in your reasoning "
        "for every finding on this feature."
        if feature_flagged
        else ""
    )
    user_message = (
        f"Feature from release notes:\n{json.dumps(feature, indent=2)}\n\n"
        f"Candidate KB articles (top {len(candidates)} by similarity):\n{candidate_text}"
        f"{flag_note}"
    )

    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=user_message,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            response_mime_type="application/json",
            response_schema=AuditResult,
        ),
    )

    # response.parsed is an AuditResult instance when response_schema is a
    # Pydantic model; fall back to manual parsing just in case.
    if response.parsed is not None:
        result = response.parsed.model_dump()
    else:
        result = json.loads(response.text)

    # Override rather than trust the model to echo it back correctly -
    # same deterministic pass-through as Stage 1.
    result["feature_flagged"] = feature_flagged
    return result


def main(features_path: str, kb_embeddings_path: str, out_path: str) -> None:
    with open(features_path, "r", encoding="utf-8") as f:
        features = json.load(f)
    with open(kb_embeddings_path, "r", encoding="utf-8") as f:
        kb_entries = json.load(f)

    if not kb_entries:
        raise SystemExit("kb_embeddings.json is empty — run kb_embeddings.py first")

    # One client for both the embedding calls and the audit reasoning calls —
    # both are Gemini on Vertex AI now, configured entirely from environment
    # variables (GOOGLE_CLOUD_PROJECT, GOOGLE_CLOUD_LOCATION,
    # GOOGLE_GENAI_USE_VERTEXAI), same as parse_patch_notes.py's get_client().
    client = genai.Client()

    report = []
    for i, feature in enumerate(features, start=1):
        print(f"[{i}/{len(features)}] auditing '{feature.get('feature_name')}'...")
        query_text = f"{feature.get('feature_name')}: {feature.get('description')}"
        query_vec = embed_query(client, query_text)
        candidates = retrieve_candidates(query_vec, kb_entries, TOP_K)
        try:
            finding = audit_feature(client, feature, candidates)
            report.append(finding)
        except Exception as exc:  # noqa: BLE001 - log and keep going
            print(f"  FAILED: {exc}")

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)

    print(f"Wrote audit findings for {len(report)} feature(s) to {out_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--features", required=True)
    parser.add_argument("--kb-embeddings", required=True)
    parser.add_argument("--out", default="audit_report.json")
    args = parser.parse_args()
    main(args.features, args.kb_embeddings, args.out)
