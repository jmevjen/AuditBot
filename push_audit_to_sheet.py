"""
Pushes audit_report.json findings into a Google Sheet, overwriting the
target tab in place each run - the Sheet always reflects the latest audit
cycle's findings, not a running history. History instead lives in git, via
the dated copies under runs/ that the workflow commits each cycle.

Auth: same service account used everywhere else in this pipeline, shared
as Editor on the target spreadsheet (Sheets API must also be enabled on
the same GCP project the Drive API is already enabled on).

Usage:
    python push_audit_to_sheet.py --report audit_report.json --sheet-id <id> [--tab "Audit Report"]
"""

import argparse
import json
import os

from google.oauth2 import service_account
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
HEADER = [
    "feature_name",
    "feature_flagged",
    "article_id",
    "article_title",
    "recommended_action",
    "reasoning",
    "suggested_edit",
]


def get_service():
    creds_path = os.environ["GOOGLE_APPLICATION_CREDENTIALS"]
    creds = service_account.Credentials.from_service_account_file(creds_path, scopes=SCOPES)
    return build("sheets", "v4", credentials=creds)


def flatten(report: list[dict]) -> list[list[str]]:
    """One row per (feature, candidate article) finding - a feature with
    multiple candidate articles produces multiple rows sharing its name."""
    rows = [HEADER]
    for entry in report:
        feature_name = entry.get("feature_name", "")
        feature_flagged = "Yes" if entry.get("feature_flagged") else ""
        for finding in entry.get("findings", []):
            rows.append(
                [
                    feature_name,
                    feature_flagged,
                    finding.get("article_id") or "",
                    finding.get("article_title", ""),
                    finding.get("recommended_action", ""),
                    finding.get("reasoning", ""),
                    finding.get("suggested_edit") or "",
                ]
            )
    return rows


def ensure_tab(service, sheet_id: str, tab: str) -> None:
    """Create the target tab if it doesn't already exist yet. A bare tab
    name in a Sheets API range only resolves if a tab with that exact
    title is already there - a fresh spreadsheet (default tab "Sheet1")
    or a renamed tab would otherwise fail every run with an opaque 400
    from values.clear/update, not a clear "tab not found" error."""
    meta = service.spreadsheets().get(spreadsheetId=sheet_id, fields="sheets.properties.title").execute()
    existing_titles = {s["properties"]["title"] for s in meta.get("sheets", [])}
    if tab in existing_titles:
        return
    print(f"Tab {tab!r} not found in spreadsheet {sheet_id!r} — creating it.")
    service.spreadsheets().batchUpdate(
        spreadsheetId=sheet_id,
        body={"requests": [{"addSheet": {"properties": {"title": tab}}}]},
    ).execute()


def main(report_path: str, sheet_id: str, tab: str) -> None:
    with open(report_path, "r", encoding="utf-8") as f:
        report = json.load(f)

    rows = flatten(report)
    service = get_service()

    ensure_tab(service, sheet_id, tab)

    # Overwrite in place: clear whatever's there, then write the fresh set.
    service.spreadsheets().values().clear(spreadsheetId=sheet_id, range=tab).execute()
    service.spreadsheets().values().update(
        spreadsheetId=sheet_id,
        range=f"{tab}!A1",
        valueInputOption="USER_ENTERED",
        body={"values": rows},
    ).execute()

    print(f"Wrote {len(rows) - 1} finding(s) to sheet {sheet_id!r} (tab {tab!r})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", default="audit_report.json")
    parser.add_argument("--sheet-id", required=True)
    parser.add_argument("--tab", default="Audit Report")
    args = parser.parse_args()
    main(args.report, args.sheet_id, args.tab)
