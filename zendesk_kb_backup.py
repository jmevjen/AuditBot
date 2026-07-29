"""
KB backup/snapshot step feeding the Article Audit Tool pipeline. Pulls from
Zendesk's Help Center API into a local snapshot directory (./kb_snapshot by
default) that kb_embeddings.py reads from — never point the audit pipeline
at the live Zendesk API directly.

Cost design:
  - Uses Zendesk's INCREMENTAL export endpoint, which returns only articles
    whose metadata changed since the last run, not the whole KB. At ~500
    articles this keeps every routine run to a handful of API calls well
    under the 10-req/min limit (30/min with the High Volume add-on), and
    keeps re-embedding (kb_embeddings.py) limited to the same small delta.
  - Deleted articles aren't reliably surfaced by the incremental endpoint,
    so a periodic full ID reconciliation (--reconcile) catches those. It's
    cheap (metadata-only, paginated) and only needs to run occasionally —
    e.g. once per biweekly audit cycle, not on every nightly pull.
  - Nothing is ever hard-deleted from the snapshot. Articles removed from
    Zendesk get moved to kb_snapshot/_removed/ so the backup stays a true
    backup (kb_embeddings.py already skips non-file/subdirectory entries,
    so _removed/ won't get re-embedded).
  - If the snapshot directory is a git repo, each run commits its changes —
    free, versioned, human-diffable backup history with zero extra
    infrastructure or storage cost.

Auth: Zendesk API token (email/token pair), not OAuth — simpler for an
unattended script. Create one under Admin Center > Apps and integrations >
APIs > Zendesk API > Add API token.

Usage:
    python zendesk_kb_backup.py --kb-dir ./kb_snapshot
    python zendesk_kb_backup.py --kb-dir ./kb_snapshot --reconcile
"""

import argparse
import json
import os
import subprocess
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

SUBDOMAIN = os.environ["ZENDESK_SUBDOMAIN"]
EMAIL = os.environ["ZENDESK_EMAIL"]
API_TOKEN = os.environ["ZENDESK_API_TOKEN"]
LOCALE = os.environ.get("ZENDESK_LOCALE", "en-us")

BASE_URL = f"https://{SUBDOMAIN}.zendesk.com"
AUTH = (f"{EMAIL}/token", API_TOKEN)
STATE_FILE_NAME = "_sync_state.json"


def html_to_text(html: str) -> str:
    soup = BeautifulSoup(html or "", "lxml")
    return soup.get_text(separator="\n").strip()


def load_state(kb_dir: Path) -> dict:
    state_path = kb_dir / STATE_FILE_NAME
    if state_path.exists():
        return json.loads(state_path.read_text())
    return {"last_end_time": 0}


def save_state(kb_dir: Path, state: dict) -> None:
    (kb_dir / STATE_FILE_NAME).write_text(json.dumps(state, indent=2))


def write_article(kb_dir: Path, article: dict) -> None:
    if not article.get("body"):
        return  # empty draft/placeholder, nothing to embed
    text = f"# {article['title']}\n\n{html_to_text(article['body'])}"
    (kb_dir / f"{article['id']}.md").write_text(text, encoding="utf-8")


def pull_incremental(kb_dir: Path, state: dict) -> int:
    """Pull only articles changed since the last run. Returns count updated."""
    url = f"{BASE_URL}/api/v2/help_center/incremental/articles?start_time={state['last_end_time']}"
    updated = 0
    end_time = state["last_end_time"]

    while url:
        resp = requests.get(url, auth=AUTH, timeout=30)
        resp.raise_for_status()
        data = resp.json()

        for article in data.get("articles", []):
            write_article(kb_dir, article)
            updated += 1

        end_time = data.get("end_time", end_time)
        url = data.get("next_page")
        if url:
            time.sleep(6.5)  # stay comfortably under 10 req/min

    state["last_end_time"] = end_time
    return updated


def reconcile_deletions(kb_dir: Path) -> int:
    """Full (metadata-only) pass to catch articles deleted in Zendesk since
    the incremental endpoint doesn't reliably flag deletions."""
    removed_dir = kb_dir / "_removed"
    removed_dir.mkdir(exist_ok=True)

    live_ids = set()
    url = f"{BASE_URL}/api/v2/help_center/{LOCALE}/articles.json?per_page=100"
    while url:
        resp = requests.get(url, auth=AUTH, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        live_ids.update(str(a["id"]) for a in data.get("articles", []))
        url = data.get("next_page")

    moved = 0
    for file_path in kb_dir.glob("*.md"):
        if file_path.stem not in live_ids:
            file_path.rename(removed_dir / file_path.name)
            moved += 1
    return moved


def git_commit_if_repo(kb_dir: Path, message: str) -> None:
    # kb_dir is often a subdirectory of a larger repo (e.g. a GitHub Actions
    # checkout), not a repo root itself — ask git whether kb_dir is *inside*
    # a work tree rather than requiring kb_dir/.git to exist directly.
    probe = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=kb_dir, check=False, capture_output=True, text=True,
    )
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        return
    subprocess.run(["git", "add", "."], cwd=kb_dir, check=False)
    result = subprocess.run(
        ["git", "commit", "-m", message], cwd=kb_dir, check=False, capture_output=True
    )
    if result.returncode == 0:
        print("  committed snapshot changes to git")


def main(kb_dir_str: str, reconcile: bool) -> None:
    kb_dir = Path(kb_dir_str)
    kb_dir.mkdir(parents=True, exist_ok=True)

    state = load_state(kb_dir)
    updated = pull_incremental(kb_dir, state)
    print(f"Incremental pull: {updated} article(s) added/updated")

    removed = 0
    if reconcile:
        removed = reconcile_deletions(kb_dir)
        print(f"Reconciliation: {removed} article(s) moved to _removed/")

    save_state(kb_dir, state)
    git_commit_if_repo(kb_dir, f"KB sync: {updated} updated, {removed} removed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--kb-dir", default="./kb_snapshot")
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help="Also run a full ID pass to catch deletions (do this ~once per audit cycle, not every nightly run)",
    )
    args = parser.parse_args()
    main(args.kb_dir, args.reconcile)
