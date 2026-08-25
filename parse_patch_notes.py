"""
Stage 1 of the Article Audit Tool pipeline:
    Patch Notes --> Chunker --> Feature Extractor --> (Vector Search / Audit Agent later)

This script takes the raw "Internal Release Notes" doc, splits it into one
chunk per feature (each feature is a "## Feature Name" section in the doc),
and uses Gemini on Vertex AI to pull out normalized, structured fields from
each chunk. Gemini 3.7 Flash is the single model used across the whole
pipeline now — this stage just does fast, high-volume, low-complexity
extraction; the audit reasoning (Stage 2, comparing extracted features
against the KB) is a separate step with a different job, not a different
model — don't do that here.

Usage:
    python parse_patch_notes.py path/to/release_notes.md
Writes:
    extracted_features.json
"""

import json
import os
import re
import sys
from typing import Literal

from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

load_dotenv()

# Matches "behind feature flag", "behind a feature flag", "feature flagged",
# "feature-flagged", case-insensitively. Checked directly against the raw
# release notes text rather than left to the model to notice and report -
# a keyword match is more reliable here than relying on LLM judgment for
# something this mechanical.
FEATURE_FLAG_PATTERN = re.compile(r"behind\s+(?:a\s+)?feature\s*flag|feature[\s-]?flagged", re.IGNORECASE)


class Feature(BaseModel):
    """Normalized shape for one feature entry pulled out of the patch notes."""

    feature_name: str
    module: str = Field(description="Product module, e.g. 'Disclosure Studio'")
    change_type: Literal["New Feature", "Update to Existing Feature"]
    audience: Literal["Internal Only", "External - Share with Clients"]
    impact_tier: str = Field(description="e.g. 'Pebble', 'Rock', 'Shiny Rock'")
    description: str
    pain_points_solved: list[str]
    benefits: list[str]
    external_description: str | None = Field(
        default=None, description="Client-facing summary, if one exists"
    )
    feature_flagged: bool = Field(
        default=False,
        description="True if the release notes text says this feature is behind a feature flag / feature-flagged.",
    )


def get_client() -> genai.Client:
    """Vertex AI client, configured entirely from environment variables
    (GOOGLE_CLOUD_PROJECT, GOOGLE_CLOUD_LOCATION, GOOGLE_GENAI_USE_VERTEXAI)."""
    return genai.Client()


def chunk_patch_notes(raw_text: str) -> list[str]:
    """Split the release-notes doc into one chunk per '## Feature Name' section."""
    # Keep the "## " delimiter attached to each chunk so the model still
    # sees the feature name as a heading.
    parts = re.split(r"\n(?=## )", raw_text)
    return [p.strip() for p in parts if p.strip().startswith("##")]


def extract_feature(client: genai.Client, model: str, chunk: str) -> dict:
    response = client.models.generate_content(
        model=model,
        contents=(
            "Extract the fields below from this product release-notes "
            "section. Use only information present in the text — do not "
            "infer or invent values.\n\n"
            f"{chunk}"
        ),
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=Feature,
            temperature=0,  # deterministic extraction, not creative writing
        ),
    )

    # response.parsed is a Feature instance when response_schema is a
    # Pydantic model; fall back to manual parsing just in case.
    if response.parsed is not None:
        result = response.parsed.model_dump()
    else:
        result = json.loads(response.text)

    # Override rather than trust the model's own guess - deterministic
    # keyword match against the actual source text.
    result["feature_flagged"] = bool(FEATURE_FLAG_PATTERN.search(chunk))
    return result


def main(path: str) -> None:
    model = os.environ.get("GEMINI_MODEL", "gemini-3.7-flash")
    client = get_client()

    with open(path, "r", encoding="utf-8") as f:
        raw_text = f.read()

    chunks = chunk_patch_notes(raw_text)
    print(f"Found {len(chunks)} feature section(s) in {path}")

    results = []
    for i, chunk in enumerate(chunks, start=1):
        print(f"  [{i}/{len(chunks)}] extracting...")
        try:
            results.append(extract_feature(client, model, chunk))
        except Exception as exc:  # noqa: BLE001 - log and keep going
            print(f"  [{i}/{len(chunks)}] FAILED: {exc}")

    out_path = "extracted_features.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)

    print(f"Wrote {len(results)} extracted feature(s) to {out_path}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python parse_patch_notes.py path/to/release_notes.md")
        sys.exit(1)
    main(sys.argv[1])
