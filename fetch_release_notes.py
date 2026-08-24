"""
Fetches the most recently modified Google Doc from a specific Drive folder
(the biweekly internal release notes doc) and exports it as Markdown,
ready for parse_patch_notes.py.

Same "ID is the real key, never silently delete" philosophy as the rest of
the pipeline: keeps a small manifest (_release_notes_manifest.json) of the
last doc id + modifiedTime it successfully processed, so re-running this
before a new doc has actually landed is a safe no-op instead of re-auditing
the same release notes twice.

Auth: same service account used everywhere else in this pipeline (Drive
API scope) - just needs Viewer access to the folder this doc lives in.

Usage:
    python fetch_release_notes.py --folder-id <drive_folder_id> --out release_notes.md

Exit codes:
    0 - fetched a genuinely new doc, wrote --out and updated the manifest
    3 - nothing new since the last run (deliberate no-op, not an error -
        the caller/workflow should treat this as "skip the rest of the
        pipeline", not "something broke")
    1 - a real error (auth failure, no docs in the folder, network error, etc.)
"""

import argparse
import json
import os
import sys
from pathlib import Path

from google.oauth2 import service_account
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/drive"]
GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
MANIFEST_NAME = "_release_notes_manifest.json"


def get_service():
    creds_path = os.environ["GOOGLE_APPLICATION_CREDENTIALS"]
    creds = service_account.Credentials.from_service_account_file(creds_path, scopes=SCOPES)
    return build("drive", "v3", credentials=creds)


def find_latest_doc(service, folder_id: str) -> dict:
    # corpora="allDrives" is required for the search to look inside Shared
    # Drive content at all - supportsAllDrives/includeItemsFromAllDrives
    # alone only control whether Shared Drive items are allowed in the
    # response, not whether they're searched (same distinction that broke
    # drive_upload.py's Shared Drive lookup earlier). allDrives also still
    # covers a plain folder or a folder shared directly with the service
    # account, so this works regardless of which kind folder_id turns out
    # to be.
    resp = service.files().list(
        q=f"'{folder_id}' in parents and mimeType = '{GOOGLE_DOC_MIME}' and trashed = false",
        orderBy="modifiedTime desc",
        pageSize=1,
        corpora="allDrives",
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
        fields="files(id, name, modifiedTime)",
    ).execute()
    files = resp.get("files", [])
    if not files:
        raise SystemExit(f"No Google Docs found in folder {folder_id!r} - check the folder ID and sharing.")
    return files[0]


def main(folder_id: str, out_path: str) -> None:
    service = get_service()
    latest = find_latest_doc(service, folder_id)

    manifest_path = Path(MANIFEST_NAME)
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}

    if manifest.get("doc_id") == latest["id"] and manifest.get("modified_time") == latest["modifiedTime"]:
        print(f"'{latest['name']}' hasn't changed since the last run — nothing new to audit.")
        sys.exit(3)

    print(f"Fetching '{latest['name']}' (modified {latest['modifiedTime']})...")
    # Google Docs -> Markdown export (text/markdown) is a native Drive API
    # export format - no HTML scraping or docx conversion needed.
    content = service.files().export(fileId=latest["id"], mimeType="text/markdown").execute()

    Path(out_path).write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    manifest_path.write_text(
        json.dumps(
            {"doc_id": latest["id"], "doc_name": latest["name"], "modified_time": latest["modifiedTime"]},
            indent=2,
        )
    )
    print(f"Wrote {out_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--folder-id", required=True, help="Drive folder ID containing the release notes Google Doc")
    parser.add_argument("--out", default="release_notes.md")
    args = parser.parse_args()
    main(args.folder_id, args.out)
