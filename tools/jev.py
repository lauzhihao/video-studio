#!/usr/bin/env python3
"""
tools/jev.py - Unified CLI tool for TypeSafe Jev System One.
Enables agents and developers to run sub-second structured evaluations,
dynamic model-tier routing, and semantic code-guardrails.
"""

import sys
import json
import argparse
from pathlib import Path
from typing import Dict, Any, Optional

# Ensure project root is on sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from studio.typesafe import (
    get_client,
    validate_payload,
    format_evaluation_summary,
    DEFAULT_MODEL,
)


def run_payload_eval(payload: Dict[str, Any], model: Optional[str] = None, json_output: bool = False) -> int:
    """Run an evaluation from an arbitrary parsed payload dict."""
    state = payload.get("state")
    questions = payload.get("questions")
    req_model = model or payload.get("model", DEFAULT_MODEL)

    try:
        validate_payload(state, questions)
    except ValueError as e:
        sys.stderr.write(f"[jev-error] Payload validation failed: {e}\n")
        return 1

    client = get_client()
    if not client.is_available():
        sys.stderr.write("[jev-error] TypeSafe API key not found in env or credentials/typesafe.json.\n")
        return 2

    resp = client.evaluate(state=state, questions=questions, model=req_model, validate=False)
    if not resp:
        sys.stderr.write("[jev-error] Evaluation returned None (timeout or network error).\n")
        return 3

    if json_output:
        print(json.dumps(resp, indent=2, ensure_ascii=False))
    else:
        print(format_evaluation_summary(resp))
    return 0


def run_model_route_preset(task: str, vendor: Optional[str] = None, json_output: bool = False) -> int:
    """Execute the model-tier routing preset using studio/model_router.py."""
    from studio.model_router import ModelRouter

    router = ModelRouter()
    vendors = [vendor] if vendor else ["claude", "codex", "gemini"]

    first_res = None
    assignments = {}
    for v in vendors:
        res = router.route_task(prompt=task, provider=v)
        if first_res is None:
            first_res = res
        assignments[v] = {
            "model": res.get("model"),
            "alias": res.get("alias"),
            "tier": res.get("tier"),
            "description": res.get("description"),
            "cost_relative": res.get("cost_relative"),
        }

    output_data = {
        "task": task,
        "recommended_tier": first_res.get("tier", "tier_standard") if first_res else "tier_standard",
        "confidence": first_res.get("confidence", 0.0) if first_res else 0.0,
        "source": first_res.get("source", "unknown") if first_res else "unknown",
        "probabilities": first_res.get("probabilities", {}) if first_res else {},
        "vendor_assignments": assignments,
    }

    if json_output:
        print(json.dumps(output_data, indent=2, ensure_ascii=False))
    else:
        tier_str = output_data["recommended_tier"].replace("tier_", "").upper()
        print(f"Task: \"{task}\"")
        print(f"Decision: Recommended Tier -> {tier_str} (Confidence: {output_data['confidence']:.2f}, Source: {output_data['source']})")
        print("Vendor Target Models:")
        for v, info in assignments.items():
            print(f"  - {v.upper()}: {info['model']} ({info['alias']}) [relative cost: {info['cost_relative']}x]")
    return 0


def run_code_guard_preset(diff_text: str, json_output: bool = False) -> int:
    """Execute the semantic code-guardrail preset on a code diff."""
    state = {
        "diff": diff_text[:8000],
        "metadata": {
            "char_count": len(diff_text),
            "lines_count": len(diff_text.splitlines()),
        },
    }

    questions = {
        "breaking_changes": {
            "type": "noul",
            "instructions": {
                "question": "Does `diff` introduce a breaking change to existing public contracts or signatures?",
                "inspect": "`diff`",
                "focus": "Look for deleted public functions, changed required arguments, or altered return shapes.",
            },
            "criteria": {
                "true": {
                    "what": "Removes, renames, or breaks parameters of existing caller APIs",
                    "examples": ["def func(a) -> def func(a, b_required)"],
                },
                "false": {
                    "what": "Purely additive changes, internal refactoring, or documentation updates",
                    "not_for": "Signature removals or breaking behavioral modifications",
                },
            },
        },
        "refactor_risk": {
            "type": "score",
            "instructions": {
                "question": "Rate the architectural and regression risk of `diff`.",
                "inspect": "`diff`",
                "focus": "Evaluate state lifecycle risk, concurrency safety, and blast radius.",
            },
            "criteria": [
                {
                    "what": "Low risk / Leaf modification",
                    "signals": ["Touches isolated leaf scripts", "No state machine changes"],
                },
                {
                    "what": "Moderate risk / Interface impact",
                    "signals": ["Touches cross-file helpers", "Updates common data interfaces"],
                },
                {
                    "what": "High risk / Core overhaul",
                    "signals": ["Rewrites central orchestrators, pipelines, or storage models"],
                },
            ],
        },
        "merge_recommendation": {
            "type": "choice",
            "instructions": {
                "question": "What is the recommended handling for this change based on `diff`?",
                "inspect": "`diff`",
            },
            "criteria": {
                "safe_to_apply": {
                    "what": "Standard, well-scoped change with clear intent and minimal blast radius",
                    "not_for": "Large unexplained rewrites or subtle interface deletions",
                },
                "needs_review": {
                    "what": "Moderate ambiguity, architectural shift, or potential subtle side-effects",
                    "not_for": "Completely trivial doc changes or blatant breaking bugs",
                },
                "block_or_rework": {
                    "what": "Obvious syntax/design flaws, high breaking risk, or unsafe patterns",
                },
            },
        },
    }

    payload = {"state": state, "questions": questions}
    return run_payload_eval(payload, json_output=json_output)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="TypeSafe Jev System One CLI tool for sub-second semantic judgments."
    )
    parser.add_argument("--input", "-i", type=str, help="Path to JSON payload file, or '-' for stdin.")
    parser.add_argument("--json", action="store_true", help="Output raw JSON instead of human-readable text.")
    parser.add_argument("--model", "-m", type=str, default=DEFAULT_MODEL, help=f"Jev model ID (default: {DEFAULT_MODEL}).")

    # Presets
    preset_group = parser.add_argument_group("Preset Modes")
    preset_group.add_argument("--preset", choices=["model-route", "code-guard"], help="Execute a built-in preset workflow.")
    preset_group.add_argument("--task", type=str, help="Task description for 'model-route' preset.")
    preset_group.add_argument("--vendor", choices=["claude", "codex", "gemini"], help="Optional vendor filter for 'model-route'.")
    preset_group.add_argument("--diff-file", type=str, help="Path to diff file for 'code-guard' preset.")
    preset_group.add_argument("--diff", type=str, help="Raw diff string for 'code-guard' preset.")

    # Inline quick eval
    quick_group = parser.add_argument_group("Inline Quick Evaluation")
    quick_group.add_argument("--eval", action="store_true", help="Run inline quick evaluation.")
    quick_group.add_argument("--state", type=str, help="State string for quick evaluation.")
    quick_group.add_argument("--question", type=str, help="Question instruction for quick evaluation.")
    quick_group.add_argument("--type", choices=["choice", "score", "noul"], default="noul", help="Question type for quick evaluation.")
    quick_group.add_argument("--options", type=str, help="Comma-separated options for Choice (e.g. 'opt1,opt2') or levels for Score.")

    args = parser.parse_args()

    # Mode 1: Preset execution
    if args.preset == "model-route":
        if not args.task:
            sys.stderr.write("[jev-error] --preset model-route requires --task <description>\n")
            return 1
        return run_model_route_preset(args.task, vendor=args.vendor, json_output=args.json)

    if args.preset == "code-guard":
        diff_content = args.diff
        if args.diff_file:
            p = Path(args.diff_file)
            if not p.is_file():
                sys.stderr.write(f"[jev-error] Diff file not found: {args.diff_file}\n")
                return 1
            diff_content = p.read_text(encoding="utf-8")
        if not diff_content:
            sys.stderr.write("[jev-error] --preset code-guard requires either --diff \"...\" or --diff-file <path>\n")
            return 1
        return run_code_guard_preset(diff_content, json_output=args.json)

    # Mode 2: Inline Quick Eval
    if args.eval:
        if not args.state or not args.question:
            sys.stderr.write("[jev-error] --eval requires both --state and --question.\n")
            return 1

        questions: Dict[str, Any] = {}
        if args.type == "noul":
            questions["eval_q"] = {
                "type": "noul",
                "instructions": args.question,
            }
        elif args.type == "choice":
            raw_opts = [o.strip() for o in (args.options or "yes,no").split(",") if o.strip()]
            criteria = {o: None for o in raw_opts}
            questions["eval_q"] = {
                "type": "choice",
                "instructions": args.question,
                "criteria": criteria,
            }
        elif args.type == "score":
            raw_levels = [l.strip() for l in (args.options or "low,medium,high").split(",") if l.strip()]
            questions["eval_q"] = {
                "type": "score",
                "instructions": args.question,
                "criteria": raw_levels,
            }

        payload = {"state": args.state, "questions": questions}
        return run_payload_eval(payload, model=args.model, json_output=args.json)

    # Mode 3: Payload file or stdin
    if args.input:
        if args.input == "-":
            raw_input = sys.stdin.read()
        else:
            p = Path(args.input)
            if not p.is_file():
                sys.stderr.write(f"[jev-error] Input file not found: {args.input}\n")
                return 1
            raw_input = p.read_text(encoding="utf-8")

        try:
            payload = json.loads(raw_input)
        except json.JSONDecodeError as e:
            sys.stderr.write(f"[jev-error] Failed to parse JSON input: {e}\n")
            return 1
        return run_payload_eval(payload, model=args.model, json_output=args.json)

    # Fallback: help
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
