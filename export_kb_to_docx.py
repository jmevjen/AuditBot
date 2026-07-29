"""
Exports the KB snapshot (kb_snapshot/*.md, maintained by zendesk_kb_backup.py)
into one .docx file per article, in a separate directory. Intended to run
right after zendesk_kb_backup.py on the same schedule, so the .docx set
stays in sync with whatever changed in Zendesk that cycle.

No Zendesk or Google API calls happen here — this only reads the local
snapshot, so it costs nothing beyond the KB backup step you already pay for.

Why article ID, not title, is the real key:
    Titles change (someone renames an article) in a way IDs never do. If
    this script matched purely on title text, a rename would silently leave
    a stale orphaned .docx under the old title AND create a new one under
    the new title, instead of updating the same document. So this keeps a
    small manifest (docs_export/_doc_manifest.json) mapping article_id to
    whatever filename that title currently sanitizes to. The .docx is still
    named after the title (as asked for) — the manifest is just what makes
    renames update the same file instead of forking it.

Content is fully replaced every run — regenerated from scratch from the
current snapshot text, not diffed/patched. Put docs_export/ under the same
git repo as kb_snapshot/ if you want week-over-week history on the .docx
files too; zendesk_kb_backup.py's auto-commit will pick them up for free.

Usage:
    python export_kb_to_docx.py --kb-dir ./kb_snapshot --out-dir ./docs_export
"""

import argparse
import hashlib
import json
import re
from pathlib import Path

from docx import Document

MANIFEST_NAME = "_doc_manifest.json"
MAX_FILENAME_LEN = 120


def content_hash(title: str, body: str) -> str:
    return hashlib.sha256(f"{title}\n{body}".encode("utf-8")).hexdigest()


def sanitize_filename(title: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]', "", title).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        cleaned = "untitled"
    return cleaned[:MAX_FILENAME_LEN] + ".docx"


def parse_snapshot_article(file_path: Path) -> tuple[str, str]:
    """kb_embeddings.py's convention: first line is '# Title', rest is body."""
    text = file_path.read_text(encoding="utf-8")
    lines = text.splitlines()
    title = lines[0].lstrip("# ").strip() if lines else file_path.stem
    body = "\n".join(lines[1:]).strip()
    return title, body


def write_docx(path: Path, title: str, body: str) -> None:
    doc = Document()
    doc.add_heading(title, level=1)
    for block in body.split("\n\n"):
        block = block.strip()
        if block:
            doc.add_paragraph(block)
    doc.save(path)


def load_manifest(out_dir: Path) -> dict:
    manifest_path = out_dir / MANIFEST_NAME
    if manifest_path.exists():
        return json.loads(manifest_path.read_text())
    return {}


def save_manifest(out_dir: Path, manifest: dict) -> None:
    (out_dir / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2))


def main(kb_dir_str: str, out_dir_str: str) -> None:
    kb_dir = Path(kb_dir_str)
    out_dir = Path(out_dir_str)
    out_dir.mkdir(parents=True, exist_ok=True)
    removed_dir = out_dir / "_removed"

    manifest = load_manifest(out_dir)
    seen_ids = set()
    written, renamed, skipped = 0, 0, 0

    for file_path in sorted(kb_dir.glob("*.md")):
        article_id = file_path.stem
        seen_ids.add(article_id)
        title, body = parse_snapshot_article(file_path)
        new_filename = sanitize_filename(title)
        new_hash = content_hash(title, body)

        prior = manifest.get(article_id)

        if prior and prior["filename"] != new_filename:
            old_path = out_dir / prior["filename"]
            if old_path.exists():
                old_path.unlink()
            renamed += 1

        # Skip the (cheap, but not free-in-Drive-revision-history) rewrite
        # if nothing about this article actually changed since last run.
        if prior and prior.get("content_hash") == new_hash and (out_dir / new_filename).exists():
            skipped += 1
            continue

        write_docx(out_dir / new_filename, title, body)
        manifest[article_id] = {
            "title": title,
            "filename": new_filename,
            "content_hash": new_hash,
        }
        written += 1

    # Articles no longer in the snapshot (deleted upstream) — archive, don't
    # silently delete, same philosophy as zendesk_kb_backup.py's _removed/.
    archived = 0
    for article_id in list(manifest.keys()):
        if article_id not in seen_ids:
            entry = manifest.pop(article_id)
            old_path = out_dir / entry["filename"]
            if old_path.exists():
                removed_dir.mkdir(exist_ok=True)
                old_path.rename(removed_dir / entry["filename"])
                archived += 1

    save_manifest(out_dir, manifest)
    print(
        f"{written} article(s) written, {skipped} unchanged (skipped), "
        f"{renamed} renamed in place, {archived} archived to _removed/"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--kb-dir", default="./kb_snapshot")
    parser.add_argument("--out-dir", default="./docs_export")
    args = parser.parse_args()
    main(args.kb_dir, args.out_dir)
