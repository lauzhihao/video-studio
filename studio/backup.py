"""Explicit, independent cloud backup via rclone.

Publishing never calls this module. Local media cleanup is implemented once in
studio.cleanup and does not depend on a cloud upload or verification. The legacy
backup-and-cleanup API remains available only for an explicitly requested backup.
"""

import os
import sys
import json
import shutil
import tempfile
import subprocess
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple, Set, Union

from studio.cleanup import (
    AUDIO_EXTENSIONS,
    VIDEO_EXTENSIONS,
    cleanup_project_media,
    purge_project_video_files as _purge_project_video_files,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
from studio.channel_config import is_channel_key

LEDGER_PATH = REPO_ROOT / "registry" / "published_ledger.json"

DEFAULT_REMOTE = "gdrive"
DEFAULT_REMOTE_BASE = "video-studio-backup"

# Default to isolated Japan proxy (AWS Tokyo EC2) leaving macOS system proxy (10808) untouched
DEFAULT_PROXY_HTTP = "http://127.0.0.1:10839"
DEFAULT_PROXY_SOCKS = "socks5://127.0.0.1:10838"

# Compatibility names; studio.cleanup owns the deletion policy.
HEAVY_AUDIO_EXTENSIONS = AUDIO_EXTENSIONS
PRESERVED_EXTENSIONS: Set[str] = {
    ".json", ".md", ".txt", ".srt", ".vtt", ".ass",
    ".py", ".sh", ".js", ".css", ".jpg", ".jpeg", ".png", ".webp",
}


def check_rclone_installed() -> bool:
    """Check if rclone executable is found on PATH."""
    return shutil.which("rclone") is not None


def get_rclone_env(
    proxy_http: Optional[str] = DEFAULT_PROXY_HTTP,
    proxy_socks: Optional[str] = DEFAULT_PROXY_SOCKS,
) -> Dict[str, str]:
    """Build isolated subprocess environment with proxy settings."""
    env = os.environ.copy()
    if proxy_http:
        env["HTTP_PROXY"] = proxy_http
        env["HTTPS_PROXY"] = proxy_http
    if proxy_socks:
        env["ALL_PROXY"] = proxy_socks
    return env


def check_rclone_remote(
    remote: str = DEFAULT_REMOTE,
    proxy_http: Optional[str] = DEFAULT_PROXY_HTTP,
) -> bool:
    """Verify that the rclone remote is configured and reachable."""
    if not check_rclone_installed():
        return False
    env = get_rclone_env(proxy_http=proxy_http)
    try:
        res = subprocess.run(
            ["rclone", "listremotes"],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
            env=env,
        )
        return f"{remote}:" in res.stdout
    except Exception:
        return False


def resolve_project_identity(project_dir: Path) -> Tuple[str, str]:
    """Determine channel profile and slug for a project directory."""
    project_dir = project_dir.resolve()
    slug = project_dir.name

    # 1. Try reading publish/publication.json or publish/youtube_metadata.json
    pub_json = project_dir / "publish" / "publication.json"
    if pub_json.is_file():
        try:
            with open(pub_json, "r", encoding="utf-8") as f:
                data = json.load(f)
                prof = data.get("publish_profile") or (data.get("channel") or {}).get("name")
                if prof and is_channel_key(prof):
                    return prof, slug
        except Exception:
            pass

    meta_json = project_dir / "publish" / "youtube_metadata.json"
    if meta_json.is_file():
        try:
            with open(meta_json, "r", encoding="utf-8") as f:
                data = json.load(f)
                prof = data.get("publish_profile")
                if prof and is_channel_key(prof):
                    return prof, slug
        except Exception:
            pass

    # 2. Try reading manifest.json
    manifest_file = project_dir / "manifest.json"
    if manifest_file.is_file():
        try:
            with open(manifest_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                prof = data.get("channel_profile") or data.get("publish_profile")
                if prof and is_channel_key(prof):
                    return prof, slug
        except Exception:
            pass

    # 3. Check if parent directory is a channel profile folder (e.g. projects/channel-a/...)
    parent_name = project_dir.parent.name
    if is_channel_key(parent_name):
        return parent_name, slug

    # 4. Check registry/published_ledger.json
    if LEDGER_PATH.is_file():
        try:
            with open(LEDGER_PATH, "r", encoding="utf-8") as f:
                ledger = json.load(f)
                for item in ledger:
                    if item.get("project_slug") == slug:
                        prof = item.get("channel_profile") or item.get("publish_profile")
                        if prof:
                            return prof, slug
        except Exception:
            pass

    return "legacy", slug


def collect_project_deliverables(
    project_dir: Path,
    ledger_item: Optional[Dict[str, Any]] = None,
) -> List[Path]:
    """Collect key deliverables that must be preserved on cloud backup."""
    project_dir = project_dir.resolve()
    files: List[Path] = []

    # 1. Video master
    if ledger_item and ledger_item.get("video_master"):
        master_rel = ledger_item["video_master"]
        master_abs = (REPO_ROOT / master_rel).resolve()
        if master_abs.is_file():
            files.append(master_abs)
    else:
        # Fallback to checking out/final_*.mp4 or out/*master*.mp4
        out_dir = project_dir / "out"
        if out_dir.is_dir():
            for f in out_dir.iterdir():
                if f.is_file() and f.suffix.lower() == ".mp4" and ("final" in f.name.lower() or "master" in f.name.lower()):
                    files.append(f)

    # 2. Cover file
    if ledger_item and ledger_item.get("cover_file"):
        cover_rel = ledger_item["cover_file"]
        cover_abs = (REPO_ROOT / cover_rel).resolve()
        if cover_abs.is_file():
            files.append(cover_abs)
    else:
        for cover_dir in [project_dir / "covers", project_dir / "assets" / "covers"]:
            if cover_dir.is_dir():
                for f in cover_dir.iterdir():
                    if f.is_file() and f.suffix.lower() in [".jpg", ".jpeg", ".png", ".webp"]:
                        files.append(f)

    # 3. Manifest and documentation in project root
    for f in project_dir.iterdir():
        if f.is_file() and f.suffix.lower() in [".json", ".md", ".txt"]:
            files.append(f)

    # 4. publish/ directory (metadata, descriptions, tags, platform assets)
    publish_dir = project_dir / "publish"
    if publish_dir.is_dir():
        for r, _, fs in os.walk(publish_dir):
            for fn in fs:
                fp = Path(r) / fn
                if fp.is_file():
                    files.append(fp)

    # 5. out/ subtitles and transcripts
    out_dir = project_dir / "out"
    if out_dir.is_dir():
        for f in out_dir.iterdir():
            if f.is_file() and f.suffix.lower() in [".srt", ".vtt", ".ass", ".json"]:
                files.append(f)

    # Remove duplicates while preserving insertion order
    seen: Set[Path] = set()
    unique_files: List[Path] = []
    for fp in files:
        # Backup must not upload a ledger path or symlink target outside this project.
        try:
            resolved = fp.resolve(strict=True)
            relative = fp.relative_to(project_dir)
        except (OSError, ValueError):
            print(f"[!] Skipping backup file outside the project: {fp}", file=sys.stderr)
            continue
        parent = project_dir
        linked = fp.is_symlink()
        for component in relative.parts[:-1]:
            parent /= component
            linked = linked or parent.is_symlink()
        if linked or resolved != fp or not resolved.is_file():
            print(f"[!] Skipping symlink or non-file backup entry: {fp}", file=sys.stderr)
            continue
        if resolved not in seen:
            seen.add(resolved)
            unique_files.append(resolved)
    return unique_files


def upload_project_backup(
    project_dir: Path,
    remote: str = DEFAULT_REMOTE,
    remote_base: str = DEFAULT_REMOTE_BASE,
    proxy_http: Optional[str] = DEFAULT_PROXY_HTTP,
    proxy_socks: Optional[str] = DEFAULT_PROXY_SOCKS,
    chunk_size: str = "64M",
    transfers: int = 4,
    checkers: int = 8,
) -> Tuple[bool, str, List[Path]]:
    """Upload project deliverables to Google Drive via rclone.
    Returns (success, remote_dest, uploaded_files).
    """
    project_dir = project_dir.resolve()
    profile, slug = resolve_project_identity(project_dir)
    remote_dest = f"{remote}:{remote_base}/{profile}/{slug}"

    deliverables = collect_project_deliverables(project_dir)
    if not deliverables:
        return True, remote_dest, []

    env = get_rclone_env(proxy_http=proxy_http, proxy_socks=proxy_socks)

    # Pre-create remote directory
    subprocess.run(["rclone", "mkdir", remote_dest], env=env, check=False)

    rel_files = [str(fp.relative_to(project_dir)) for fp in deliverables]
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tf:
        tf.write("\n".join(rel_files))
        tf_path = tf.name

    try:
        cmd = [
            "rclone", "copy",
            str(project_dir),
            remote_dest,
            "--files-from", tf_path,
            "--drive-chunk-size", chunk_size,
            "--size-only",
            "--transfers", str(transfers),
            "--checkers", str(checkers),
            "-v",
            "--stats", "10s",
        ]
        res = subprocess.run(cmd, env=env, check=True)
        return True, remote_dest, deliverables
    except subprocess.CalledProcessError as e:
        print(f"[!] rclone upload failed for {slug}: {e}")
        return False, remote_dest, deliverables
    finally:
        if os.path.exists(tf_path):
            os.remove(tf_path)


def verify_project_backup(
    project_dir: Path,
    deliverables: List[Path],
    remote: str = DEFAULT_REMOTE,
    remote_base: str = DEFAULT_REMOTE_BASE,
    proxy_http: Optional[str] = DEFAULT_PROXY_HTTP,
    proxy_socks: Optional[str] = DEFAULT_PROXY_SOCKS,
) -> Tuple[bool, str]:
    """Verify that uploaded deliverables exist on remote Google Drive and match local sizes.
    Returns (is_verified, reason).
    """
    project_dir = project_dir.resolve()
    profile, slug = resolve_project_identity(project_dir)
    remote_dest = f"{remote}:{remote_base}/{profile}/{slug}"

    env = get_rclone_env(proxy_http=proxy_http, proxy_socks=proxy_socks)

    try:
        res = subprocess.run(
            ["rclone", "lsjson", remote_dest, "--recursive"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
            env=env,
        )
        remote_items = json.loads(res.stdout)
    except Exception as exc:
        return False, f"Failed to list remote directory {remote_dest}: {exc}"

    remote_file_map: Dict[str, int] = {}
    for item in remote_items:
        if not item.get("IsDir", False):
            remote_file_map[item.get("Path")] = item.get("Size", -1)

    for fp in deliverables:
        rel = str(fp.relative_to(project_dir))
        local_size = fp.stat().st_size
        if rel not in remote_file_map:
            return False, f"Missing remote file: {rel} in {remote_dest}"
        remote_size = remote_file_map[rel]
        if remote_size != local_size:
            return False, f"Size mismatch for {rel}: local={local_size}B, remote={remote_size}B"

    return True, f"Verified {len(deliverables)} files match on {remote_dest}"


def purge_project_video_files(
    project_dir: Path,
    dry_run: bool = False,
) -> List[Tuple[Path, int]]:
    """Compatibility wrapper for the single project-local cleanup implementation."""
    return _purge_project_video_files(project_dir, dry_run=dry_run)


def backup_and_cleanup_project(
    project_dir: Union[str, Path],
    purge_videos: bool = True,
    remote: str = DEFAULT_REMOTE,
    remote_base: str = DEFAULT_REMOTE_BASE,
    proxy_http: Optional[str] = DEFAULT_PROXY_HTTP,
    proxy_socks: Optional[str] = DEFAULT_PROXY_SOCKS,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Run an explicitly requested backup, then optionally clean local media.

    A dry run only reads deliverables and the cleanup plan. It performs no cloud
    calls, thumbnail extraction, temporary-file creation or state writes.
    """
    requested = Path(project_dir).expanduser().absolute()
    if requested.is_symlink():
        raise ValueError(f"Backup does not follow a project-directory symlink: {requested}")
    pdir = requested.resolve(strict=True)
    if not pdir.is_dir():
        raise FileNotFoundError(f"Project directory not found: {project_dir}")

    profile, slug = resolve_project_identity(pdir)
    remote_dest = f"{remote}:{remote_base}/{profile}/{slug}"
    if dry_run:
        deliverables = collect_project_deliverables(pdir)
        cleanup = cleanup_project_media(pdir, dry_run=True) if purge_videos else None
        return {
            "status": "DRY_RUN",
            "remote_dest": remote_dest,
            "verified": False,
            "files_backed_up": 0,
            "planned_deliverables": [str(path.relative_to(pdir)) for path in deliverables],
            "purged_videos": [],
            "freed_bytes": 0,
            "cleanup": cleanup,
        }

    print(f"\n[*] === Explicit cloud backup for '{slug}' ({profile}) ===")
    print(f"[*] Uploading deliverables to {remote_dest} ...")
    upload_ok, remote_dest, deliverables = upload_project_backup(
        pdir, remote=remote, remote_base=remote_base,
        proxy_http=proxy_http, proxy_socks=proxy_socks,
    )
    if not upload_ok:
        raise RuntimeError(f"Cloud backup failed for {slug}. Local media preserved.")

    print("[*] Verifying the requested cloud backup...")
    verify_ok, reason = verify_project_backup(
        pdir, deliverables, remote=remote, remote_base=remote_base,
        proxy_http=proxy_http, proxy_socks=proxy_socks,
    )
    if not verify_ok:
        raise RuntimeError(f"Cloud verification failed: {reason}. Local media preserved.")
    print(f"[+] Cloud backup verified: {reason}")

    cleanup = cleanup_project_media(pdir) if purge_videos else None
    backup_state = {
        "status": "BACKED_UP",
        "remote_dest": remote_dest,
        "verified": True,
        "files_backed_up": len(deliverables),
        "purged_videos": [item["path"] for item in cleanup["purged_files"]] if cleanup else [],
        "freed_bytes": cleanup["freed_bytes"] if cleanup else 0,
        "cleanup": cleanup,
    }
    pub_dir = pdir / "publish"
    if pub_dir.is_symlink():
        raise ValueError(f"Refusing to write backup state through a directory symlink: {pub_dir}")
    if pub_dir.is_dir():
        with open(pub_dir / "backup_state.json", "w", encoding="utf-8") as stream:
            json.dump(backup_state, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    return backup_state
