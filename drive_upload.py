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

The target ID here (0AH8zpIi6nJW3Uk9PVA) looks like a Shared Drive ID but
is actually a regular Drive folder ("Zendesk Knowledge Base Backups")
shared with the service account — confirmed via drives().get() 404ing
("Shared drive not found") while files().get() resolves it fine as an
application/vnd.google-apps.folder. Every call below passes
supportsAllDrives=True / includeItemsFromAllDrives=True since those are
harmless no-ops for a plain shared folder and keep this working if it's
ever migrated to a real Shared Drive — but corpora="drive" and driveId=
are deliberately NOT used, since those require a genuine Shared Drive
resource and will 404 against a plain folder like this one.

Usage:
    python drive_upload.py --docs-dir ./docs_export --drive-folder-id 0AH8zpIi6nJW3Uk9PVA
"""

import argparse
import json
import os
import ssl
import time
from pathlib import Path

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError, ResumableUploadError
from googleapiclient.http import MediaFileUpload

# Resumable media uploads (used here since every .docx goes through
# media_body=...) raise ResumableUploadError from inside next_chunk() when
# the initiating request 404s — e.g. updating a fileId that no longer
# exists. That's a distinct path from the HttpError a normal (non-media)
# request raises, and needs to be caught explicitly alongside it.
DRIVE_ERRORS = (HttpError, ResumableUploadError)

# Dropped connections / SSL resets during a resumable upload's PUT don't
# come through as HttpError at all — they're raw transport-level errors.
# At ~2,000 API calls in one run (the size of this KB), a handful of these
# and the occasional 503 are just normal noise, not a real problem — worth
# retrying automatically rather than failing the article and waiting for
# the next scheduled run to pick it up.
TRANSIENT_NETWORK_ERRORS = (ssl.SSLError, ConnectionError, TimeoutError)


def status_of(exc: Exception) -> int | None:
    return getattr(getattr(exc, "resp", None), "status", None)


def execute_with_retries(request, max_attempts: int = 3, base_delay: float = 2.0):
    """Retry transient failures (5xx, dropped connections) with backoff.
    Non-transient errors (4xx, including 404) are re-raised immediately so
    callers' own fallback logic (e.g. upload_or_update's create-on-404) can
    handle them instead of wasting time retrying something that won't
    change on its own."""
    for attempt in range(1, max_attempts + 1):
        try:
            return request.execute()
        except DRIVE_ERRORS as exc:
            status = status_of(exc)
            if status is not None and status < 500:
                raise
            if attempt == max_attempts:
                raise
            print(f"    transient Drive error (attempt {attempt}/{max_attempts}), retrying: {exc}")
        except TRANSIENT_NETWORK_ERRORS as exc:
            if attempt == max_attempts:
                raise
            print(f"    connection error (attempt {attempt}/{max_attempts}), retrying: {exc}")
        time.sleep(base_delay * attempt)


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
    # drive_id here is a regular Drive folder shared with the service
    # account (confirmed via drives().get() 404ing while files().get()
    # succeeds) - not a genuine Shared Drive. So this must NOT pass
    # corpora="drive"/driveId=, which require a real Shared Drive resource
    # and 404 with "Shared drive not found" otherwise. supportsAllDrives /
    # includeItemsFromAllDrives are left in place - harmless no-ops for a
    # plain folder, and keep this working automatically if the folder is
    # ever migrated to a real Shared Drive later.
    resp = execute_with_retries(
        service.files().list(
            q=f"name = '_removed' and '{drive_id}' in parents and mimeType = '{FOLDER_MIME}' and trashed = false",
            includeItemsFromAllDrives=True,
            supportsAllDrives=True,
            fields="files(id, name)",
        )
    )
    files = resp.get("files", [])
    if files:
        return files[0]["id"]

    folder = execute_with_retries(
        service.files().create(
            body={"name": "_removed", "mimeType": FOLDER_MIME, "parents": [drive_id]},
            supportsAllDrives=True,
            fields="id",
        )
    )
    return folder["id"]


def upload_or_update(service, drive_id: str, filename: str, local_path: Path, existing_file_id: str | None) -> str:
    media = MediaFileUpload(str(local_path), mimetype=DOCX_MIME, resumable=True)

    if existing_file_id:
        try:
            result = execute_with_retries(
                service.files().update(
                    fileId=existing_file_id,
                    body={"name": filename},
                    media_body=media,
                    supportsAllDrives=True,
                    fields="id",
                )
            )
            return result["id"]
        except DRIVE_ERRORS as exc:
            if status_of(exc) != 404:
                raise
            print(f"  fileId {existing_file_id} for {filename!r} not found in Drive — recreating")
            # Someone deleted/trashed it manually in Drive — fall through and recreate.

    result = execute_with_retries(
        service.files().create(
            body={"name": filename, "parents": [drive_id]},
            media_body=media,
            supportsAllDrives=True,
            fields="id",
        )
    )
    return result["id"]


def move_to_removed(service, drive_id: str, removed_folder_id: str, file_id: str) -> None:
    try:
        execute_with_retries(
            service.files().update(
                fileId=file_id,
                addParents=removed_folder_id,
                removeParents=drive_id,
                supportsAllDrives=True,
                fields="id, parents",
            )
        )
    except DRIVE_ERRORS as exc:
        if status_of(exc) != 404:
            raise
        # Already gone from Drive — nothing to move.


def main(docs_dir_str: str, drive_id: str) -> None:
    docs_dir = Path(docs_dir_str)
    doc_manifest = load_json(docs_dir / DOC_MANIFEST_NAME)
    drive_manifest = load_json(docs_dir / DRIVE_MANIFEST_NAME)

    service = get_service()
    uploaded, skipped, failed = 0, 0, 0

    for article_id, entry in doc_manifest.items():
        prior = drive_manifest.get(article_id)
        if prior and prior.get("content_hash") == entry["content_hash"]:
            skipped += 1
            continue

        local_path = docs_dir / entry["filename"]
        try:
            file_id = upload_or_update(
                service, drive_id, entry["filename"], local_path, prior["drive_file_id"] if prior else None
            )
        except Exception as exc:  # noqa: BLE001 - one bad file shouldn't fail the whole run
            print(f"  FAILED to upload {entry['filename']!r} (article {article_id}): {exc}")
            failed += 1
            continue
        drive_manifest[article_id] = {"drive_file_id": file_id, "content_hash": entry["content_hash"]}
        uploaded += 1

    # Articles export_kb_to_docx.py archived locally (dropped from
    # _doc_manifest.json) — move their Drive copy to _removed/ too.
    removed_folder_id = None
    moved = 0
    for article_id in list(drive_manifest.keys()):
        if article_id not in doc_manifest:
            try:
                if removed_folder_id is None:
                    removed_folder_id = ensure_removed_folder(service, drive_id)
                move_to_removed(service, drive_id, removed_folder_id, drive_manifest[article_id]["drive_file_id"])
            except Exception as exc:  # noqa: BLE001 - same rule: don't fail the whole run
                print(f"  FAILED to archive article {article_id} in Drive: {exc}")
                failed += 1
                continue
            del drive_manifest[article_id]
            moved += 1

    save_json(docs_dir / DRIVE_MANIFEST_NAME, drive_manifest)
    print(
        f"{uploaded} uploaded/updated, {skipped} unchanged (skipped), "
        f"{moved} moved to Drive _removed/, {failed} failed"
    )
    if failed:
        # Still exit non-zero so the Actions run shows red and you notice —
        # partial progress is saved to the manifest either way, so a retry
        # only has to redo the ones that actually failed.
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--docs-dir", default="./docs_export")
    parser.add_argument("--drive-folder-id", required=True)
    args = parser.parse_args()
    main(args.docs_dir, args.drive_folder_id)
