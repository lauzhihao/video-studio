#!/usr/bin/env python3
"""
studio/model_router.py — Jev-Powered Dynamic Model Tier Router

Dynamically classifies subagent tasks into optimal model tiers (tier_lite, tier_standard,
tier_reasoning) using TypeSafe Jev System One evaluation, mapping abstract tiers to concrete
vendor model families (Anthropic Claude, OpenAI Codex, Google Gemini / AGY).
"""

import os
import sys
import json
import logging
import argparse
from pathlib import Path
from typing import Dict, Any, List, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed

from studio.typesafe import TypeSafeClient

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = REPO_ROOT / "registry" / "model_families.json"

MODEL_TIER_PROBE: Dict[str, Any] = {
    "recommended_model_tier": {
        "type": "choice",
        "instructions": (
            "What computational and reasoning model tier is required to successfully and reliably "
            "complete the subagent task described in task details without under-allocating intelligence or wasting tokens?"
        ),
        "criteria": {
            "tier_lite": (
                "Lightweight / fast tier (e.g. Flash-Lite, Haiku, GPT-mini): Trivial information retrieval, "
                "reading a specific file, regex/grep searching, formatting an existing string, or simple single-step lookups."
            ),
            "tier_standard": (
                "Standard balance tier (e.g. Gemini Flash, Claude Sonnet standard, GPT standard): "
                "Multi-paragraph prose writing, translating scripts, standard Python helper function writing, "
                "or multi-step pipeline coordination."
            ),
            "tier_reasoning": (
                "Deep reasoning / flagship tier (e.g. Gemini Pro, Claude Fable/Opus, GPT Flagship): "
                "Complex systems architecture, distributed concurrency protocols, subtle mathematical proofs, "
                "or high-stakes multi-file refactoring with deep dependency graph reasoning."
            ),
        },
    }
}


def load_model_families_config() -> dict:
    """Load registry/model_families.json configuration."""
    if not CONFIG_FILE.is_file():
        raise FileNotFoundError(f"Configuration file not found: {CONFIG_FILE}")
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


class ModelRouter:
    """Universal model tier router driven by TypeSafe Jev."""

    def __init__(
        self,
        default_provider: Optional[str] = None,
        typesafe_client: Optional[TypeSafeClient] = None,
    ):
        self.config = load_model_families_config()
        self.providers_cfg = self.config.get("providers", {})
        self.client = typesafe_client or TypeSafeClient()
        self.default_provider = self.resolve_provider(
            default_provider or os.environ.get("ROUTER_DEFAULT_PROVIDER", "claude")
        )

    def resolve_provider(self, name_or_alias: Optional[str]) -> str:
        """Resolve user-supplied provider string or alias to canonical provider key."""
        if not name_or_alias:
            return "claude"
        key = name_or_alias.strip().lower()
        if key in self.providers_cfg:
            return key
        for prov_id, prov_data in self.providers_cfg.items():
            aliases = [a.lower() for a in prov_data.get("aliases", [])]
            if key in aliases:
                return prov_id
        return "claude"

    def route_task(
        self,
        prompt: str,
        role: Optional[str] = None,
        task_id: Optional[str] = None,
        provider: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Route a single task prompt to the appropriate model tier and concrete model name.
        Gracefully falls back to standard tier if Jev evaluation is unavailable.
        """
        prov_key = self.resolve_provider(provider or self.default_provider)
        prov_data = self.providers_cfg.get(prov_key, {})
        fallback_tier = prov_data.get("default_fallback_tier", "tier_standard")

        state = {
            "task_id": task_id or "task",
            "role": role or "General Assistant",
            "prompt": prompt,
        }

        tier = fallback_tier
        confidence = 0.5
        probabilities = {fallback_tier: 1.0}
        source = "fallback"

        if self.client.is_available():
            try:
                res = self.client.evaluate(state=state, questions=MODEL_TIER_PROBE)
                if res and "answers" in res and "recommended_model_tier" in res["answers"]:
                    ans = res["answers"]["recommended_model_tier"]
                    if "choice" in ans:
                        tier = ans["choice"]
                        confidence = ans.get("confidence", 1.0)
                        probabilities = ans.get("probabilities", {tier: 1.0})
                        source = "typesafe_jev"
            except Exception as e:
                logger.warning(f"[model_router] Jev evaluation failed, using fallback: {e}")

        # Resolve tier to concrete vendor model
        tiers_map = prov_data.get("tiers", {})
        tier_data = tiers_map.get(tier) or tiers_map.get(fallback_tier, {})

        return {
            "task_id": state["task_id"],
            "role": state["role"],
            "provider": prov_key,
            "provider_name": prov_data.get("name", prov_key),
            "tier": tier,
            "model": tier_data.get("model", ""),
            "alias": tier_data.get("alias", ""),
            "description": tier_data.get("description", ""),
            "cost_relative": tier_data.get("cost_relative", 1.0),
            "confidence": confidence,
            "probabilities": probabilities,
            "source": source,
        }

    def route_batch(
        self,
        tasks: List[Dict[str, Any]],
        provider: Optional[str] = None,
        max_workers: int = 8,
    ) -> List[Dict[str, Any]]:
        """
        Evaluate and route a list of subagent tasks in parallel.
        Returns a list of routed task dictionaries maintaining the original ordering.
        """
        if not tasks:
            return []

        prov_key = self.resolve_provider(provider or self.default_provider)
        results: Dict[int, Dict[str, Any]] = {}

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_idx = {
                executor.submit(
                    self.route_task,
                    prompt=t.get("prompt", ""),
                    role=t.get("role"),
                    task_id=t.get("id") or t.get("task_id") or f"task_{idx+1}",
                    provider=prov_key,
                ): idx
                for idx, t in enumerate(tasks)
            }
            for future in as_completed(future_to_idx):
                idx = future_to_idx[future]
                try:
                    results[idx] = future.result()
                except Exception as e:
                    logger.error(f"[model_router] Failed routing task at index {idx}: {e}")
                    results[idx] = self.route_task(
                        prompt=tasks[idx].get("prompt", ""),
                        role=tasks[idx].get("role"),
                        task_id=f"task_{idx+1}",
                        provider=prov_key,
                    )

        return [results[i] for i in range(len(tasks))]


def main():
    parser = argparse.ArgumentParser(
        description="Jev-Powered Dynamic Model Tier Router",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python3 -m studio.model_router --provider claude -p "Read lines 1-50 of studio/editorial.py"
  python3 -m studio.model_router --provider codex -p "Design a distributed raft consensus algorithm"
  python3 -m studio.model_router --provider gemini --batch-file subtasks.json --json
        """,
    )
    parser.add_argument("-p", "--prompt", type=str, help="Task prompt or instruction")
    parser.add_argument("-r", "--role", type=str, default="Assistant", help="Subagent role description")
    parser.add_argument("--id", type=str, default="task_1", help="Task ID")
    parser.add_argument(
        "--provider",
        type=str,
        default="claude",
        choices=["claude", "anthropic", "codex", "openai", "gemini", "google", "sagy", "agy"],
        help="Vendor provider family (default: claude)",
    )
    parser.add_argument("--batch-file", type=str, help="Path to JSON file containing array of task objects")
    parser.add_argument("--json", action="store_true", help="Output full JSON evaluation report")
    parser.add_argument("--alias-only", action="store_true", help="Output only the model alias (e.g. haiku, sonnet)")
    parser.add_argument("--model-only", action="store_true", help="Output only the concrete model string")

    args = parser.parse_args()
    router = ModelRouter(default_provider=args.provider)

    if args.batch_file:
        file_path = Path(args.batch_file)
        if not file_path.is_file():
            print(f"Error: Batch file not found: {file_path}", file=sys.stderr)
            sys.exit(1)
        with open(file_path, "r", encoding="utf-8") as f:
            tasks_data = json.load(f)
        if not isinstance(tasks_data, list):
            tasks_data = [tasks_data]

        routed = router.route_batch(tasks_data, provider=args.provider)
        if args.json:
            print(json.dumps(routed, indent=2, ensure_ascii=False))
        else:
            print(f"\n{'='*75}")
            print(f" JEV DYNAMIC MODEL ROUTING REPORT (Provider: {args.provider.upper()})")
            print(f"{'='*75}")
            print(f"{'ID':<12} | {'TIER':<15} | {'ASSIGNED MODEL':<28} | {'CONF':<6}")
            print(f"{'-'*75}")
            for r in routed:
                conf_str = f"{r['confidence']*100:.0f}%"
                print(f"{r['task_id']:<12} | {r['tier']:<15} | {r['model']:<28} | {conf_str:<6}")
            print(f"{'='*75}\n")
        return

    if not args.prompt:
        parser.print_help()
        sys.exit(1)

    res = router.route_task(prompt=args.prompt, role=args.role, task_id=args.id, provider=args.provider)

    if args.alias_only:
        print(res["alias"])
    elif args.model_only:
        print(res["model"])
    elif args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        print(f"\n[Jev Router Decision]")
        print(f"  Provider:       {res['provider_name']} ({res['provider']})")
        print(f"  Assigned Tier:  {res['tier']} (Confidence: {res['confidence']*100:.1f}%)")
        print(f"  Target Model:   {res['model']} (Alias: {res['alias']})")
        print(f"  Relative Cost:  {res['cost_relative'] * 100:.0f}% of flagship")
        print(f"  Tier Descr:     {res['description']}")
        print(f"  Probabilities:  {res['probabilities']}\n")


if __name__ == "__main__":
    main()
