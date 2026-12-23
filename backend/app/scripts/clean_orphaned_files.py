"""
Find, and optionally delete, uploaded files that no interview refers to.

Deleting an interview used to leave its file in storage. Run this once to clear
those, and again whenever uploads were abandoned halfway:

    python -m app.scripts.clean_orphaned_files            # only lists them
    python -m app.scripts.clean_orphaned_files --delete   # deletes them
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.core.database import disable_sql_echo, get_session_factory
from app.core.storage import delete_file, list_files
from app.models import Interview

# "<user id>/<uuid>/<filename>": the only paths this app hands out. Anything
# else in the bucket was put there by someone else and is never touched.
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_UPLOAD_PATH = re.compile(rf"{_UUID}/{_UUID}/.+", re.DOTALL)

# An upload is stored moments before its interview is created.
MIN_AGE = timedelta(days=1)


class WrongDatabaseError(RuntimeError):
    """The database knows none of the files, so it is probably not theirs."""


async def find_orphaned_files(*, all_deleted: bool = False) -> list[str]:
    # List storage first: a file uploaded after this is not considered at all.
    cutoff = datetime.now(timezone.utc) - MIN_AGE
    files = await asyncio.to_thread(lambda: list(list_files()))
    uploads = {
        name
        for name, modified in files
        if _UPLOAD_PATH.fullmatch(name) and modified < cutoff
    }
    async with get_session_factory()() as db:
        result = await db.execute(
            select(Interview.storage_path).where(Interview.storage_path != "")
        )
        in_use = set(result.scalars().all())
    if uploads and not uploads & in_use and not all_deleted:
        raise WrongDatabaseError(
            f"Storage holds {len(uploads)} uploads and this database refers to none "
            "of them. Check that DATABASE_URL and the bucket belong together. If every "
            "interview really was deleted, add --all-deleted."
        )
    return sorted(uploads - in_use)


async def main() -> int:
    parser = argparse.ArgumentParser(description="Clean up files no interview refers to.")
    parser.add_argument("--delete", action="store_true", help="delete them, not just list")
    parser.add_argument(
        "--all-deleted",
        action="store_true",
        help="confirm that no uploaded interview is left in the database",
    )
    args = parser.parse_args()
    disable_sql_echo()

    try:
        orphaned = await find_orphaned_files(all_deleted=args.all_deleted)
    except WrongDatabaseError as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1

    failed = 0
    for path in orphaned:
        if args.delete:
            try:
                await asyncio.to_thread(delete_file, path)
            except Exception as exc:
                failed += 1
                print(f"could not delete {path}: {exc}", file=sys.stderr)
                continue
        print(f"{'deleted' if args.delete else 'orphaned'} {path}")

    if args.delete:
        print(f"Deleted {len(orphaned) - failed} file(s), {failed} failed.")
    else:
        print(f"Found {len(orphaned)} orphaned file(s). Run again with --delete to remove them.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
