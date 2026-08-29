"""Export FastAPI's generated OpenAPI schema to a repository file."""
import argparse
import json
from pathlib import Path

from main import app


OPENAPI_PATH = Path(__file__).with_name("openapi.json")


def rendered_schema() -> str:
    return json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check",
        action="store_true",
        help="fail if openapi.json does not match the application",
    )
    args = parser.parse_args()
    schema = rendered_schema()

    if args.check:
        if not OPENAPI_PATH.exists() or OPENAPI_PATH.read_text() != schema:
            print("openapi.json is stale; run: python export_openapi.py")
            return 1
        print("openapi.json is up to date")
        return 0

    OPENAPI_PATH.write_text(schema)
    print(f"Wrote {OPENAPI_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
