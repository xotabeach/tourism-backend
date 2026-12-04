"""Validate public catalogue assessments; dry run unless --apply is explicit."""

import argparse
import asyncio
from pathlib import Path

from tourism_backend.config import get_settings
from tourism_backend.db.session import create_engine, create_session_factory
from tourism_backend.modules.places.application.showcase_import import (
    import_assessments,
    verified_manifest,
)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--expected-sha256", help="Exact SHA256 from the reviewed dry run; required with --apply"
    )
    args = parser.parse_args()
    rows, digest = verified_manifest(
        args.manifest.read_bytes(), apply=args.apply, expected_sha256=args.expected_sha256
    )
    print(f"Manifest SHA256: {digest}")
    engine = create_engine(get_settings())
    try:
        async with create_session_factory(engine)() as session, session.begin():
            changed = await import_assessments(session, rows, apply=args.apply)
        print(
            f"{'Applied' if args.apply else 'Dry run'}: {changed}/{len(rows)} changed assessments"
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
