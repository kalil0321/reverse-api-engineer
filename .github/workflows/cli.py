import argparse
import json
from dataclasses import asdict
from pathlib import Path
from .planner import plan_artifact
from .registry import ARTIFACTS


def main() -> None:
    parser = argparse.ArgumentParser(description="ARTEX workspace compilation planner")
    parser.add_argument("--root", type=Path, default=Path.home())
    parser.add_argument("--out", type=Path, default=Path("artex_plan.json"))
    args = parser.parse_args()

    plan = [plan_artifact(args.root, spec) for spec in ARTIFACTS]
    payload = {
        "engine": "ARTEX",
        "root": str(args.root),
        "total_specs": len(plan),
        "present_count": sum(1 for item in plan if item.exists),
        "items": [
            {
                "name": item.artifact.name,
                "domain": item.artifact.domain.value,
                "exists": item.exists,
                "action": item.action,
                "command": item.command,
            }
            for item in plan
        ],
    }
    args.out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"Escrito {args.out} ({payload['present_count']}/{payload['total_specs']} presentes)")


if __name__ == "__main__":
    main()
