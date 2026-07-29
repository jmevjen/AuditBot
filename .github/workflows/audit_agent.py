"""
Stage 2 of the Article Audit Tool pipeline:
    ... --> Vector Search --> Audit Agent --> Structured Report

Takes the features extracted in Stage 1 (extracted_features.json, produced
by parse_patch_notes.py) plus the cached KB embeddings (kb_embeddings.json,
produced by kb_embeddings.py), retrieves the most relevant existing KB
articles for each new/changed feature, and asks Claude (Sonnet 5, on
Vertex AI) to recommend what should happen to each candidate article:
leave it alone, update it, flag it for removal, or note that a new article
is needed. Claude does the reasoning here — Gemini already did the cheap
parsing in Stage 1.

Output is forced into a fixed JSON shape via tool use (Claude's most
reliable structured-output mechanism today), not free-text parsing.

Usage:
    python audit_agent.py --features extracted_features.json \
        --kb-embeddings kb_embeddings.json --out audit_report.json
"""

import argparse
import json
import os

import numpy as np
from anthropic import AnthropicVertex
from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()

CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5")
EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "gemini-embedding-001")
TOP_K = int(os.environ.get("AUDIT_TOP_K", "5"))

AUDIT_TOOL = {
    "name": "record_audit_finding",
    "description": (
        "Record the audit outcome for one released feature against the "
        "knowledge base articles it might affect."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "feature_name": {"type": "string"},
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "article_id": {
                            "type": ["string", "null"],
                            "description": "Existing KB article id, or null if recommending a new article.",
                        },
                        "article_title": {"type": "string"},
                        "recommended_action": {
                            "type": "string",
                            "enum": [
                                "no_change",
                                "update",
                                "flag_for_removal",
                                "create_new_article",
                            ],
                        },
                        "reasoning": {
                            "type": "string",
                            "description": "Why this action, citing specifics from the feature and the article.",
                        },
                        "suggested_edit": {
                            "type": ["string", "null"],
                            "description": "Concrete edit text if recommended_action is 'update' or 'create_new_article'.",
                        },
                    },
                    "required": ["article_id", "article_title", "recommended_action", "reasoning"],
                },
            },
        },
        "required": ["feature_name", "findings"],
    },
}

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


def audit_feature(claude: AnthropicVertex, feature: dict, candidates: list[dict]) -> dict:
    candidate_text = "\n\n".join(
        f"[article_id: {c['article_id']}] {c['title']}\n{c['text'][:2000]}" for c in candidates
    )
    user_message = (
        f"Feature from release notes:\n{json.dumps(feature, indent=2)}\n\n"
        f"Candidate KB articles (top {len(candidates)} by similarity):\n{candidate_text}"
    )

    response = claude.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=2048,
        system=SYSTEM_PROMPT,
        tools=[AUDIT_TOOL],
        tool_choice={"type": "tool", "name": "record_audit_finding"},
        messages=[{"role": "user", "content": user_message}],
    )

    for block in response.content:
        if block.type == "tool_use" and block.name == "record_audit_finding":
            return block.input
    raise RuntimeError(f"Claude did not return the expected tool call: {response.content}")


def main(features_path: str, kb_embeddings_path: str, out_path: str) -> None:
    with open(features_path, "r", encoding="utf-8") as f:
        features = json.load(f)
    with open(kb_embeddings_path, "r", encoding="utf-8") as f:
        kb_entries = json.load(f)

    if not kb_entries:
        raise SystemExit("kb_embeddings.json is empty — run kb_embeddings.py first")

    gemini_client = genai.Client()  # for embedding the query text
    claude = AnthropicVertex(
        project_id=os.environ["GOOGLE_CLOUD_PROJECT"],
        region=os.environ.get("CLAUDE_VERTEX_REGION", "global"),
    )

    report = []
    for i, feature in enumerate(features, start=1):
        print(f"[{i}/{len(features)}] auditing '{feature.get('feature_name')}'...")
        query_text = f"{feature.get('feature_name')}: {feature.get('description')}"
        query_vec = embed_query(gemini_client, query_text)
        candidates = retrieve_candidates(query_vec, kb_entries, TOP_K)
        try:
            finding = audit_feature(claude, feature, candidates)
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
