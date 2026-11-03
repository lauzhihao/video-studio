#!/usr/bin/env python3
"""Plan cleanup of recorded uploads using the one shared project cleanup policy.

This maintenance entry defaults to a read-only plan. --execute is required for
removal. It does not clean prototype/scratch directories or operate on projects
without a recorded successful upload. All media, including final videos, follows
studio.cleanup; cloud backup is independent and is not a cleanup prerequisite.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Dict, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def locate_project_dir(row: Dict[str, Any]) -> Optional[Path]:
    """Use ledger channel identity; never choose arbitrarily between equal slugs."""
    slug = str(row.get("project_slug") or "")
    if not slug or Path(slug).name != slug:
        return None
    projects = REPO_ROOT / "projects"
    profile = str(row.get("channel_profile") or row.get("publish_profile") or "")
    if profile and Path(profile).name != profile:
        return None
    if profile:
        partitioned = projects / profile / slug
        if partitioned.is_dir():
            return partitioned
    legacy = projects / slug
    if legacy.is_dir():
        return legacy
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Delete media from recorded uploads (default: plan only)")
    parser.add_argument("--profile", help="Limit to one exact recorded channel profile")
    parser.add_argument("--slug", help="Limit to one exact recorded project slug")
    parser.add_argument("--delete-master", action="store_true", help="Deprecated no-op: final videos are already part of current cleanup")
    args = parser.parse_args()

    from studio.cleanup import cleanup_project_media
    from studio.ledger import load_ledger

    planned = freed = deleted = failures = 0
    seen: set[Path] = set()
    for row in load_ledger():
        status = str(row.get("status") or "").upper()
        video_id = row.get("youtube_video_id") or row.get("video_id")
        if status not in ("PUBLISHED", "SCHEDULED", "CLOSED") or not video_id:
            continue
        profile = str(row.get("channel_profile") or row.get("publish_profile") or "")
        if args.profile and profile != args.profile:
            continue
        if args.slug and row.get("project_slug") != args.slug:
            continue
        project = locate_project_dir(row)
        if project is None or project in seen:
            continue
        seen.add(project)
        try:
            result = cleanup_project_media(project, dry_run=not args.execute)
        except (OSError, ValueError) as error:
            print(f"[!] {project}: {error}", file=sys.stderr)
            failures += 1
            continue
        planned += result["planned_bytes"]
        freed += result["freed_bytes"]
        deleted += len(result["purged_files"])
        failures += len(result["failed_files"])
        print(f"{project.relative_to(REPO_ROOT)}: planned={len(result['planned_files'])} "
              f"deleted={len(result['purged_files'])} freed={result['freed_bytes']} bytes")
    if args.execute:
        print(f"Cleanup finished: {deleted} files deleted, {freed} bytes reclaimed; failures={failures}.")
    else:
        print(f"Read-only plan: {planned} bytes across {len(seen)} recorded projects; no files changed.")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
