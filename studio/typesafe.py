"""
studio/typesafe.py - Lightweight, zero-dependency client for TypeSafe AI (Jev System One).
Provides robust batch evaluation with timeout circuit-breakers and graceful local fallback.
"""

import os
import json
import logging
import urllib.request
import urllib.error
from pathlib import Path
from typing import Dict, Any, Optional

logger = logging.getLogger(__name__)

DEFAULT_API_URL = "https://api.typesafe.ai/v1"
DEFAULT_MODEL = "jev-latest"
DEFAULT_TIMEOUT_SEC = 8.0

CREDENTIALS_FILE = Path(__file__).resolve().parent.parent / "credentials" / "typesafe.json"


def get_typesafe_api_key() -> Optional[str]:
    """Retrieve API key from env var or credentials/typesafe.json fallback."""
    key = os.environ.get("TYPESAFE_API_KEY", "").strip()
    if key:
        return key

    if CREDENTIALS_FILE.is_file():
        try:
            with open(CREDENTIALS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data.get("api_key", "").strip() or None
        except Exception as e:
            logger.debug(f"[typesafe] Error reading credentials file {CREDENTIALS_FILE}: {e}")
    return None


class TypeSafeClient:
    """Zero-dependency client for TypeSafe Jev System One evaluation."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        default_model: str = DEFAULT_MODEL,
        timeout: float = DEFAULT_TIMEOUT_SEC,
    ):
        self.api_key = api_key or get_typesafe_api_key()
def validate_payload(state: Any, questions: Dict[str, Any]) -> None:
    """
    Validate state and question payloads against TypeSafe Jev System One specifications.
    Raises ValueError on schema violations to prevent wasted API round trips.
    """
    if state is None:
        raise ValueError("State cannot be None. Must be a string, dict, or list.")
    if not isinstance(state, (str, dict, list)):
        raise ValueError(f"Invalid state type '{type(state).__name__}'. Must be string, dict, or list.")

    # Approximate token length check (4 chars per token)
    state_str = json.dumps(state) if isinstance(state, (dict, list)) else str(state)
    approx_tokens = len(state_str) // 4
    if approx_tokens > 32000:
        raise ValueError(f"State is too large (~{approx_tokens} tokens). Max allowed is 32k tokens.")
    elif approx_tokens > 16000:
        logger.warning(f"[typesafe] Large state (~{approx_tokens} tokens). Consider filtering to avoid context rot.")

    if not isinstance(questions, dict) or not questions:
        raise ValueError("Questions must be a non-empty dictionary keyed by question IDs.")

    import re
    if re.search(r"[\u4e00-\u9fff]", state_str):
        logger.warning(
            "[typesafe-warning] Chinese characters detected in 'state'. "
            "Jev System One requires 100% English-distilled state and questions (Rule 0)."
        )

    valid_types = {"choice", "score", "noul"}
    for q_id, q_body in questions.items():
        if not isinstance(q_body, dict):
            raise ValueError(f"Question '{q_id}' must be a dictionary.")
        q_type = q_body.get("type")
        if q_type not in valid_types:
            raise ValueError(f"Question '{q_id}' has invalid type '{q_type}'. Must be one of {valid_types}.")
        if "instructions" not in q_body or q_body["instructions"] is None:
            raise ValueError(f"Question '{q_id}' missing required field 'instructions'.")

        # Language Grounding Gate: Jev is trained predominantly on English
        q_raw_text = json.dumps(q_body, ensure_ascii=False)
        if re.search(r"[\u4e00-\u9fff]", q_raw_text):
            logger.warning(
                f"[typesafe-warning] Chinese characters detected in question '{q_id}'. "
                "Jev System One is trained on English corpora. Non-English questions/criteria "
                "suffer from severe calibration loss and misclassification. Always use English inputs."
            )

        if q_type == "choice":
            criteria = q_body.get("criteria")
            if not isinstance(criteria, dict) or not criteria:
                raise ValueError(f"Choice question '{q_id}' criteria must be a non-empty dictionary of options.")
            if len(criteria) > 255:
                raise ValueError(f"Choice question '{q_id}' has {len(criteria)} options; maximum allowed is 255.")

        elif q_type == "score":
            criteria = q_body.get("criteria")
            if not isinstance(criteria, list):
                raise ValueError(f"Score question '{q_id}' criteria must be an ordered list of levels.")
            if len(criteria) < 2 or len(criteria) > 10:
                raise ValueError(f"Score question '{q_id}' has {len(criteria)} levels; must be between 2 and 10.")

        elif q_type == "noul":
            # Noul criteria is optional, but if present must be a dict
            criteria = q_body.get("criteria")
            if criteria is not None and not isinstance(criteria, dict):
                raise ValueError(f"Noul question '{q_id}' criteria must be a dictionary or omitted.")


class TypeSafeClient:
    """Zero-dependency client for TypeSafe Jev System One evaluation."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        default_model: str = DEFAULT_MODEL,
        timeout: float = DEFAULT_TIMEOUT_SEC,
    ):
        self.api_key = api_key or get_typesafe_api_key()
        self.base_url = (base_url or os.environ.get("TYPESAFE_BASE_URL", DEFAULT_API_URL)).rstrip("/")
        self.default_model = default_model
        self.timeout = timeout

    def is_available(self) -> bool:
        """Check if client has an active API key configured."""
        return bool(self.api_key)

    def evaluate(
        self,
        state: Any,
        questions: Dict[str, Any],
        model: Optional[str] = None,
        validate: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """
        Evaluate a single state against multiple structured questions in parallel.

        Returns a dictionary containing:
            - 'answers': Dict[str, Any]
            - 'usage': {'input_tokens': int, 'output_tokens': int}
            - 'model': str
        Returns None if API is unavailable, times out, or fails, allowing caller to fall back gracefully.
        """
        if not self.api_key:
            logger.debug("[typesafe] No API key found; evaluation skipped.")
            return None

        if validate:
            validate_payload(state, questions)

        url = f"{self.base_url}/systemone"
        payload = {
            "model": model or self.default_model,
            "state": state,
            "questions": questions,
        }

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "User-Agent": "video-studio-linter/1.0",
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                if resp.status == 200:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw)
                else:
                    logger.warning(f"[typesafe] HTTP {resp.status} response from {url}")
                    return None
        except urllib.error.HTTPError as e:
            try:
                err_msg = e.read().decode("utf-8")
            except Exception:
                err_msg = str(e)
            logger.warning(f"[typesafe] HTTP error {e.code}: {err_msg}")
            return None
        except urllib.error.URLError as e:
            logger.warning(f"[typesafe] Connection failed or timed out: {e.reason}")
            return None
        except Exception as e:
            logger.warning(f"[typesafe] Unexpected error during evaluation: {e}")
            return None


def format_evaluation_summary(response: Dict[str, Any]) -> str:
    """Format Jev System One evaluation response into human-readable summary."""
    if not response or "answers" not in response:
        return "No evaluation results returned."

    lines = []
    lines.append(f"Model: {response.get('model', 'unknown')}")
    usage = response.get("usage", {})
    if usage:
        lines.append(f"Tokens: {usage.get('input_tokens', 0)} in / {usage.get('output_tokens', 0)} out")
    lines.append("=" * 40)

    for q_id, ans in response.get("answers", {}).items():
        ans_type = ans.get("type", "unknown")
        if ans_type == "choice":
            choice = ans.get("choice")
            conf = ans.get("confidence", 0.0)
            probs = ans.get("probabilities", {})
            probs_str = ", ".join(f"{k}: {v:.2f}" for k, v in probs.items())
            lines.append(f"[{q_id}] CHOICE -> '{choice}' (Confidence: {conf:.2f})")
            lines.append(f"  Distribution: {probs_str}")
        elif ans_type == "score":
            score = ans.get("score", 0.0)
            conf = ans.get("confidence", 0.0)
            legend = ans.get("legend", {})
            probs = ans.get("probabilities", {})
            lines.append(f"[{q_id}] SCORE -> {score:.2f} (Confidence: {conf:.2f})")
            lines.append(f"  Levels: {legend}")
            lines.append(f"  Distribution: {probs}")
        elif ans_type == "noul":
            prob = ans.get("noul", 0.0)
            status = "YES" if prob >= 0.5 else "NO"
            lines.append(f"[{q_id}] NOUL -> {prob:.2f} ({status})")
        else:
            lines.append(f"[{q_id}] RAW: {ans}")
        lines.append("-" * 40)

    return "\n".join(lines)


# Module singleton for convenience
_default_client: Optional[TypeSafeClient] = None


def get_client() -> TypeSafeClient:
    global _default_client
    if _default_client is None:
        _default_client = TypeSafeClient()
    return _default_client

