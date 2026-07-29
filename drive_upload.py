"""
Uploads the .docx files in docs_export/ (from export_kb_to_docx.py) into a
Google Drive Shared Drive, run right after that export step.

Auth: a GCP service account with the Drive API enabled, added as a member
(Content Manager or higher) of the destination Shared Drive. No OAuth
consent screen, no domain-wide delegation, no Workspace admin approval
beyond that one membership — much simpler than the live-Google-Docs path
this project didn't go with.

Same "ID is the real key, never silently delete" philosophy as the rest of
the pipeline:
  - Keeps its own manifest (docs_export/_drive_manifest.json) mapping
    article_id -> Drive file ID, so a title rename updates the existing
    Drive file in place instead of creating a duplicate.
  - Only uploads articles whose content_hash (from export_kb_to_docx.py's
    manifest) changed since the last successful upload — skips everything
    else, so a routine run costs a handful of API calls, not hundreds.
  - Articles removed from docs_export/ (i.e. moved to docs_export/_removed/
    by export_kb_to_docx.py) get moved to a "_removed" folder inside the
    Shared Drive too, never deleted outright.

The target ID here (0AH8zpIi6nJW3Uk9PVA) is a Shared Drive ID, not a plain
folder ID — Shared Drive IDs are always 19 characters starting with "0A".
That's why every API call below passes supportsAllDrives=True and list
calls also pass includeItemsFromAllDrives / corpora="drive" / driveId.

Usage:
    python drive_upload.py --docs-dir ./docs_export --drive-folder-id 0AH8zpIi6nJW3Uk9PVA
"""

import argparse
import json
import os
from pathlib import Path

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

SCOPES = ["https://www.googleapis.com/auth/drive"]
DOC_MANIFEST_NAME = "_doc_manifest.json"
DRIVE_MANIFEST_NAME = "_drive_manifest.json"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
FOLDER_MIME = "application/vnd.google-apps.folder"


def get_service():
    creds_path = os.environ["GOOGLE_APPLICATION_CREDENTIALS"]
    creds = service_account.Credentials.from_service_account_file(creds_path, scopes=SCOPES)
    return build("drive", "v3", credentials=creds)


def load_json(path: Path) -> dict:
    return json.loads(path.read_text()) if path.exists() else {}


def save_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2))


def ensure_removed_folder(service, drive_id: str) -> str:
    resp = (
        service.files()
        .list(
            q=f"name = '_removed' and '{drive_id}' in parents and mimeType = '{FOLDER_MIME}' and trashed = false",
            corpora="drive",
            driveId=drive_id,
            includeItemsFromAllDrives=True,
            supportsAllDrives=True,
            fields="files(id, name)",
        )
        .execute()
    )
    files = resp.get("files", [])
    if files:
        return files[0]["id"]

    folder = (
        service.files()
        .create(
            body={"name": "_removed", "mimeType": FOLDER_MIME, "parents": [drive_id]},
            supportsAllDrives=True,
            fields="id",
        )
        .execute()
    )
    return folder["id"]


def upload_or_update(service, drive_id: str, filename: str, local_path: Path, existing_file_id: str | None) -> str:
    media = MediaFileUpload(str(local_path), mimetype=DOCX_MIME, resumable=True)

    if existing_file_id:
        try:
            result = (
                service.files()
                .update(
                    fileId=existing_file_id,
                    body={"name": filename},
                    media_body=media,
                    supportsAllDrives=True,
                    fields="id",
                )
                .execute()
            )
            return result["id"]
        except HttpError as exc:
            if exc.resp.status != 404:
                raise
            # Someone deleted/trashed it manually in Drive — fall through and recreate.

    result = (
        service.files()
        .create(
            body={"name": filename, "parents": [drive_id]},
            media_body=media,
            supportsAllDrives=True,
            fields="id",
        )
        .execute()
    )
    return result["id"]


def move_to_removed(service, drive_id: str, removed_folder_id: str, file_id: str) -> None:
    try:
        service.files().update(
            fileId=file_id,
            addParents=removed_folder_id,
            removeParents=drive_id,
            supportsAllDrives=True,
            fields="id, parents",
        ).execute()
    except HttpError as exc:
        if exc.resp.status != 404:
            raise
        # Already gone from Drive — nothing to move.


def main(docs_dir_str: str, drive_id: str) -> None:
    docs_dir = Path(docs_dir_str)
    doc_manifest = load_json(docs_dir / DOC_MANIFEST_NAME)
    drive_manifest = load_json(docs_dir / DRIVE_MANIFEST_NAME)

    service = get_service()
    uploaded, skipped, moved = 0, 0, 0

    for article_id, entry in doc_manifest.items():
        prior = drive_manifest.get(article_id)
        if prior and prior.get("content_hash") == entry["content_hash"]:
            skipped += 1
            continue

        local_path = docs_dir / entry["filename"]
        file_id = upload_or_update(
            service, drive_id, entry["filename"], local_path, prior["drive_file_id"] if prior else None
        )
        drive_manifest[article_id] = {"drive_file_id": file_id, "content_hash": entry["content_hash"]}
        uploaded += 1

    # Articles export_kb_to_docx.py archived locally (dropped from
    # _doc_manifest.json) — move their Drive copy to _removed/ too.
    removed_folder_id = None
    for article_id in list(drive_manifest.keys()):
        if article_id not in doc_manifest:
            if removed_folder_id is None:
                removed_folder_id = ensure_removed_folder(service, drive_id)
            move_to_removed(service, drive_id, removed_folder_id, drive_manifest[article_id]["drive_file_id"])
            del drive_manifest[article_id]
            moved += 1

    save_json(docs_dir / DRIVE_MANIFEST_NAME, drive_manifest)
    print(f"{uploaded} uploaded/updated, {skipped} unchanged (skipped), {moved} moved to Drive _removed/")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--docs-dir", default="./docs_export")
    parser.add_argument("--drive-folder-id", required=True)
    args = parser.parse_args()
    main(args.docs_dir, args.drive_folder_id)
