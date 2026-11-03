#!/usr/bin/env python3
"""
Lightweight Vertex AI proxy for Antigravity CLI (agy) connecting gemini-4-argon.
Proxies incoming Gemini API requests to Google Cloud Vertex AI using ADC credentials.
Normalizes thinkingConfig between agy and Vertex AI.
"""

import sys
import os
import re
import json
import time
import subprocess
import urllib.request
import urllib.error
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

PROJECT_ID = os.environ.get("GCP_PROJECT", "project-ace1e159-181e-4adf-af2")
LOCATION = os.environ.get("GCP_LOCATION", "global")
PORT = int(os.environ.get("ARGON_PROXY_PORT", "19876"))

_cached_token = None
_token_expiry = 0

def get_adc_token():
    global _cached_token, _token_expiry
    now = time.time()
    if _cached_token and now < _token_expiry:
        return _cached_token
    res = subprocess.run(
        ["gcloud", "auth", "application-default", "print-access-token"],
        capture_output=True,
        text=True,
        check=True
    )
    _cached_token = res.stdout.strip()
    _token_expiry = now + 3000
    return _cached_token

def normalize_payload(payload_bytes, target_model):
    try:
        data = json.loads(payload_bytes.decode("utf-8"))
    except Exception:
        return payload_bytes

    gen_config = data.get("generationConfig")
    if isinstance(gen_config, dict):
        thinking_config = gen_config.get("thinkingConfig")
        if isinstance(thinking_config, dict):
            # Vertex AI gemini-4-argon supports thinkingLevel (LOW, MEDIUM, HIGH) but not thinkingBudget
            budget = thinking_config.pop("thinkingBudget", None)
            level = thinking_config.get("thinkingLevel")
            if level == "THINKING_LEVEL_MINIMAL" or level == "MINIMAL":
                thinking_config["thinkingLevel"] = "LOW"
            elif not level or level == "THINKING_LEVEL_UNSPECIFIED":
                if budget is not None and budget <= 1024:
                    thinking_config["thinkingLevel"] = "LOW"
                else:
                    thinking_config["thinkingLevel"] = "HIGH"

    return json.dumps(data).encode("utf-8")

class VertexProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        content_len = int(self.headers.get("Content-Length", 0))
        req_body = self.rfile.read(content_len) if content_len > 0 else b"{}"

        path = self.path
        is_stream = ":streamGenerateContent" in path

        # Extract requested model
        m = re.search(r"/models/([^/:]+)", path)
        raw_model = m.group(1) if m else "gemini-4-argon"

        # Map model name for Vertex AI
        if "argon" in raw_model:
            target_model = "gemini-4-argon"
        elif "flash-lite" in raw_model:
            # Map auxiliary flash-lite calls to gemini-2.5-flash or gemini-4-argon
            target_model = "gemini-2.5-flash"
        else:
            target_model = "gemini-4-argon"

        adapted_body = normalize_payload(req_body, target_model)

        method = "streamGenerateContent?alt=sse" if is_stream else "generateContent"
        vertex_url = (
            f"https://aiplatform.googleapis.com/v1beta1/projects/{PROJECT_ID}/locations/{LOCATION}/publishers/google/models/{target_model}:{method}"
        )

        print(f"[{time.strftime('%X')}] POST {path} (stream={is_stream}, len={len(req_body)}) -> {target_model}", flush=True)

        try:
            token = get_adc_token()
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "User-Agent": "agy-argon-proxy/1.0"
            }
            req = urllib.request.Request(vertex_url, data=adapted_body, headers=headers, method="POST")

            with urllib.request.urlopen(req, timeout=300) as resp:
                print(f"[{time.strftime('%X')}] Vertex status {resp.status} for {target_model}", flush=True)
                self.send_response(resp.status)
                self.send_header("Content-Type", "text/event-stream" if is_stream else "application/json")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                total_bytes = 0
                while True:
                    chunk = resp.read(1024)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    self.wfile.write(chunk)
                    self.wfile.flush()
                print(f"[{time.strftime('%X')}] Finished stream ({total_bytes} bytes)", flush=True)
        except urllib.error.HTTPError as e:
            err_data = e.read()
            self.send_response(e.code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(err_data)
        except Exception as e:
            err_msg = json.dumps({"error": str(e)}).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(err_msg)

    def log_message(self, format, *args):
        pass

def run():
    server = ThreadingHTTPServer(("127.0.0.1", PORT), VertexProxyHandler)
    print(f"Vertex AI gemini-4-argon proxy listening on http://127.0.0.1:{PORT}")
    sys.stdout.flush()
    server.serve_forever()

if __name__ == "__main__":
    run()
