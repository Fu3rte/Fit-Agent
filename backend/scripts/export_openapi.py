from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
DEFAULT_OUT_DIR = REPO_ROOT / "tmp" / "openapi-export"

if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))


def build_contract_schemas() -> tuple[dict, dict]:
    from app.interfaces.http import app
    from app.interfaces.http_api.contracts import SseEventEnvelope

    return app.openapi(), SseEventEnvelope.model_json_schema()


def _dump(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export FastAPI OpenAPI and SSE event JSON schemas.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR, help="Output directory for openapi.json and sse-events.schema.json")
    group.add_argument("--stdout", action="store_true", help="Write combined JSON schema payload to stdout")
    args = parser.parse_args(argv)

    openapi_schema, sse_schema = build_contract_schemas()
    if args.stdout:
        sys.stdout.write(_dump({"openapi": openapi_schema, "sse_schema": sse_schema}))
        return 0

    out_dir: Path = args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "openapi.json").write_text(_dump(openapi_schema), encoding="utf-8")
    (out_dir / "sse-events.schema.json").write_text(_dump(sse_schema), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
