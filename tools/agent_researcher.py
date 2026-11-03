#!/usr/bin/env python3
"""
Vertex AI Agent Builder / Search Grounding & Knowledge Ingestion Client.
Uses your configured Google Cloud credentials; available grants and billing are checked separately.

Usage:
    # 1. Search knowledge base:
    python3 tools/agent_researcher.py --query "The 20-second rule cognitive friction"
    python3 tools/agent_researcher.py --query "Dopamine receptor reset protocol" --page-size 5

    # 2. Ingest / upload new research paper:
    python3 tools/agent_researcher.py --ingest /path/to/paper.pdf
    python3 tools/agent_researcher.py --ingest /path/to/dossier.md

    # 3. View query & ingestion ledger:
    python3 tools/agent_researcher.py --ledger

Features:
- Dual auth: Service Account Key (GOOGLE_APPLICATION_CREDENTIALS, default credentials/agent_builder.json) OR a gcloud configuration (GCLOUD_CONFIGURATION).
- Direct GCS upload to gs://$GCS_BUCKET/papers/<publish_profile>/<project_slug>/.
  (files outside projects/ keep the flat gs://.../papers/<basename> layout)
- Triggers Discovery Engine incremental document import and auto-indexing.
- Endpoints on us-discoveryengine.googleapis.com.
- Auto-parses search results, snippets, and generative summary responses.
- Records all queries and ingestions to registry/agent_builder_usage_ledger.json.
"""

import argparse
import datetime
import json
import os
import shlex
import subprocess
import sys
import urllib.error
import urllib.request

PROJECT_NUMBER = os.environ.get("AGENT_BUILDER_PROJECT_NUMBER", "")
PROJECT_ID = os.environ.get("AGENT_BUILDER_PROJECT_ID", "")
ENGINE_ID = os.environ.get("AGENT_BUILDER_ENGINE_ID", "")
DATASTORE_ID = os.environ.get("AGENT_BUILDER_DATASTORE_ID", "")
BUCKET_NAME = os.environ.get("GCS_BUCKET", "")
LOCATION = "us"
COLLECTION = "default_collection"
SERVING_CONFIG = "default_search"

SEARCH_ENDPOINT = f"https://us-discoveryengine.googleapis.com/v1alpha/projects/{PROJECT_NUMBER}/locations/{LOCATION}/collections/{COLLECTION}/engines/{ENGINE_ID}/servingConfigs/{SERVING_CONFIG}:search"
IMPORT_ENDPOINT = f"https://us-discoveryengine.googleapis.com/v1alpha/projects/{PROJECT_NUMBER}/locations/{LOCATION}/collections/{COLLECTION}/dataStores/{DATASTORE_ID}/branches/0/documents:import"

CREDENTIALS_PATH = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "credentials", "agent_builder.json")
GCLOUD_CONFIGURATION = os.environ.get("GCLOUD_CONFIGURATION", "default")
LEDGER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "registry", "agent_builder_usage_ledger.json")


def get_token_from_service_account(key_path: str) -> str:
    """Generate OAuth2 token from service account key file using Google auth libraries."""
    try:
        from google.oauth2 import service_account
        import google.auth.transport.requests
        scopes = ["https://www.googleapis.com/auth/cloud-platform"]
        creds = service_account.Credentials.from_service_account_file(key_path, scopes=scopes)
        req = google.auth.transport.requests.Request()
        creds.refresh(req)
        return creds.token
    except Exception as e:
        raise RuntimeError(f"Failed to load service account key: {e}")


def get_access_token() -> str:
    """Retrieve Bearer access token for the configured project."""
    # 1. Try the gcloud configuration named by GCLOUD_CONFIGURATION
    cmd = f"gcloud auth print-access-token --configuration={shlex.quote(GCLOUD_CONFIGURATION)} 2>/dev/null"
    res = subprocess.run(["zsh", "-c", cmd], capture_output=True, text=True)
    token = res.stdout.strip()
    if token and token.startswith("ya29."):
        return token

    # 2. Try Service Account JSON directly if google auth libraries are present
    if os.path.exists(CREDENTIALS_PATH):
        try:
            return get_token_from_service_account(CREDENTIALS_PATH)
        except Exception:
            pass

    # 3. Try default gcloud token
    cmd = "gcloud auth print-access-token 2>/dev/null"
    res = subprocess.run(["zsh", "-c", cmd], capture_output=True, text=True)
    token = res.stdout.strip()
    if token and token.startswith("ya29."):
        return token

    raise RuntimeError(
        "No valid credentials found for Agent Builder. Set GOOGLE_APPLICATION_CREDENTIALS or a gcloud configuration (GCLOUD_CONFIGURATION)."
    )


def record_ledger(entry: dict):
    os.makedirs(os.path.dirname(LEDGER_PATH), exist_ok=True)
    records = []
    if os.path.exists(LEDGER_PATH):
        try:
            with open(LEDGER_PATH, "r", encoding="utf-8") as f:
                records = json.load(f)
        except Exception:
            records = []
    records.append(entry)
    with open(LEDGER_PATH, "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, indent=2)


def print_ledger():
    if not os.path.exists(LEDGER_PATH):
        print(f"No ledger records found at: {LEDGER_PATH}")
        return
    with open(LEDGER_PATH, "r", encoding="utf-8") as f:
        records = json.load(f)
    print("\n" + "=" * 65)
    print("      VERTEX AI AGENT BUILDER USAGE LEDGER")
    print("=" * 65)
    queries = [r for r in records if r.get("action") != "ingest"]
    ingests = [r for r in records if r.get("action") == "ingest"]
    print(f"Total Queries Executed:   {len(queries)}")
    print(f"Total Documents Ingested: {len(ingests)}")
    print("-" * 65)
    print("Recent Activities:")
    for idx, r in enumerate(records[-8:], 1):
        ts = r.get("timestamp", "N/A")[:19]
        act = r.get("action", "query")
        if act == "ingest":
            f_name = os.path.basename(r.get("file_path", "unknown"))
            uri = r.get("gcs_uri") or f"gs://{BUCKET_NAME}/papers/{f_name}"
            print(f"  [{idx}] {ts} | [INGEST] {f_name} -> {uri}")
        else:
            q = r.get("query", "")
            cnt = r.get("results_count", 0)
            print(f"  [{idx}] {ts} | [SEARCH] \"{q[:30]}\" -> {cnt} results")
    print("=" * 65 + "\n")


def project_namespace(file_path: str) -> str:
    """Namespace segments for a file living under projects/.

    The repo convention is projects/<publish_profile>/<project_slug>/... with a
    legacy flat projects/<project_slug>/... layout still around; a publish
    profile is a channel email, so it is the segment carrying an "@".
    Returns "" for anything not under a projects/ directory (an arbitrary PDF),
    which keeps those ingests on the flat papers/<basename> layout.
    """
    parts = [p for p in os.path.abspath(file_path).split(os.sep) if p]
    if "projects" not in parts:
        return ""
    # Last projects/ component wins, so a checkout nested under another
    # projects/ tree still resolves against this repo's own layout.
    rest = parts[len(parts) - 1 - parts[::-1].index("projects") + 1:]
    if len(rest) < 2:  # file sits directly in projects/, nothing to namespace by
        return ""
    segments = [rest[0]]
    if (("@" in rest[0]) or os.path.isfile(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "registry", "channels", rest[0] + ".json"))) and len(rest) >= 3:
        segments.append(rest[1])
    safe = [s.strip().strip(".") for s in segments]
    return "/".join(s for s in safe if s)


def gcs_object_name(file_path: str) -> str:
    """GCS object path for an ingest, namespaced per project to avoid collisions.

    Every project writes its dossier as research_dossier.md, so keying the object
    on the basename alone made each ingest overwrite the previous project's copy
    and left the Discovery Engine index holding only the newest one.
    """
    filename = os.path.basename(file_path)
    namespace = project_namespace(file_path)
    return f"papers/{namespace}/{filename}" if namespace else f"papers/{filename}"


def ingest_document(file_path: str):
    """Upload a local research paper/document to GCS and trigger Discovery Engine ingestion."""
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"File not found: {file_path}")

    object_name = gcs_object_name(file_path)
    gcs_target = f"gs://{BUCKET_NAME}/{object_name}"
    print(f"[Agent Researcher] Uploading {os.path.basename(file_path)} to {gcs_target}...")

    cmd = (""
           f"gcloud storage cp {shlex.quote(file_path)} {shlex.quote(gcs_target)} --configuration={GCLOUD_CONFIGURATION}")
    res = subprocess.run(["zsh", "-c", cmd], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"GCS upload failed: {res.stderr}")

    print(f"[Agent Researcher] Successfully uploaded to {gcs_target}!")

    # Trigger incremental import in Discovery Engine
    token = get_access_token()
    payload = {
        "gcsSource": {
            "inputUris": [gcs_target],
            "dataSchema": "content"
        },
        "reconciliationMode": "INCREMENTAL"
    }

    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        IMPORT_ENDPOINT,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8"
        }
    )

    print(f"[Agent Researcher] Triggering Discovery Engine incremental import for: {gcs_target}...")
    import_triggered = False
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            import_res = json.loads(resp.read().decode("utf-8"))
            print(f"[Agent Researcher] Import job queued! Operation: {import_res.get('name')}")
            import_triggered = True
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        print(f"[Agent Researcher] Note: Direct API import returned HTTP {e.code} ({err_body[:120]}).")
        print(f"[Agent Researcher] Document is safely stored in {gcs_target} for DataStore sync.")

    record_ledger({
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "action": "ingest",
        "file_path": os.path.abspath(file_path),
        "gcs_uri": gcs_target,
        "import_api_triggered": import_triggered
    })
    print(f"[Agent Researcher] Ingestion recorded in ledger: {LEDGER_PATH}\n")


def search_knowledge(query: str, page_size: int = 5, summary_spec: bool = True) -> dict:
    token = get_access_token()
    
    payload = {
        "query": query,
        "pageSize": page_size,
        "queryExpansionSpec": {"condition": "AUTO"},
        "spellCorrectionSpec": {"mode": "AUTO"},
        "languageCode": "zh-CN",
        "userInfo": {"timeZone": "America/Los_Angeles"}
    }
    
    if summary_spec:
        payload["contentSearchSpec"] = {
            "summarySpec": {
                "summaryResultCount": 3,
                "includeCitations": True
            },
            "snippetSpec": {
                "returnSnippet": True
            }
        }

    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        SEARCH_ENDPOINT,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8"
        }
    )

    print(f"[Agent Researcher] Querying Discovery Engine ({ENGINE_ID}): '{query}'...")
    start_time = datetime.datetime.now(datetime.timezone.utc)

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            res_json = json.loads(raw)
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Discovery Engine API HTTP {e.code}: {err}")

    results = res_json.get("results", [])
    summary = res_json.get("summary", {})

    ledger_entry = {
        "timestamp": start_time.isoformat(),
        "action": "search",
        "engine_id": ENGINE_ID,
        "query": query,
        "results_count": len(results),
        "has_summary": bool(summary.get("summaryText")),
    }
    record_ledger(ledger_entry)

    print("\n" + "=" * 65)
    print("              DISCOVERY ENGINE SEARCH RESULTS")
    print("=" * 65)
    if summary.get("summaryText"):
        print("\n--- GENERATIVE SUMMARY & GROUNDING ---")
        print(summary.get("summaryText"))
        print("-" * 65)

    print(f"\nRetrieved {len(results)} references:")
    for idx, r in enumerate(results, 1):
        doc = r.get("document", {})
        doc_id = doc.get("id", "N/A")
        struct = doc.get("structData", {})
        derived = doc.get("derivedStructData", {})
        title = struct.get("title") or derived.get("title") or doc_id
        snippets = derived.get("snippets", [])
        snippet_text = snippets[0].get("snippet", "") if snippets else ""
        print(f"\n[{idx}] {title}")
        if snippet_text:
            print(f"    Snippet: {snippet_text}")
    print("\n" + "=" * 65 + "\n")
    return res_json


def main():
    parser = argparse.ArgumentParser(description="Vertex AI Agent Search Grounding Client")
    parser.add_argument("--query", help="Academic or scientific query to search")
    parser.add_argument("--page-size", type=int, default=5, help="Number of results to return")
    parser.add_argument("--ingest", help="Local file path (PDF/MD/TXT/DOCX) to upload and ingest into knowledge base")
    parser.add_argument("--ledger", action="store_true", help="Display usage ledger")

    args = parser.parse_args()

    if args.ledger:
        print_ledger()
        return

    if args.ingest:
        ingest_document(file_path=args.ingest)
        return

    if args.query:
        search_knowledge(query=args.query, page_size=args.page_size)
        return

    parser.print_help()


if __name__ == "__main__":
    main()
