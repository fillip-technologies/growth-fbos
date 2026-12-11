"""
One-off: every review done before review tasks existed becomes a done "Review: <task>" task of its
reviewer (services/review_tasks.py), so their reviews show on their page, in their task lists and
in their figures. Covers a task's review rounds and its workflow's review stages.

    python backfill_review_tasks.py                 # report only: how many reviews, by whom
    python backfill_review_tasks.py --apply         # make the tasks, for every organization
    python backfill_review_tasks.py --org <uuid>    # one organization (with or without --apply)

Dated when each review was done, with no due date (so no on-time figure moves). Safe to repeat:
a second run finds every review already recorded. Writes in one transaction.
"""

import argparse
import asyncio
import uuid

from database.session import async_session_factory, dispose_engine
from services.review_tasks import backfill_review_tasks


async def main(organization_id: uuid.UUID | None, apply: bool) -> None:
    async with async_session_factory() as session:
        report = await backfill_review_tasks(session, organization_id, apply)
        if apply:
            await session.commit()
    verb = "made" if apply else "would be made (report only; add --apply)"
    print(
        f"{report.reviews_found} review(s) found; {report.already_recorded} already recorded; "
        f"{report.created} review task(s) {verb}; {report.skipped_no_type} skipped (no task type)"
    )
    for reviewer_id, count in sorted(report.by_reviewer.items(), key=lambda item: -item[1]):
        print(f"  reviewer {reviewer_id}: {count}")
    await dispose_engine()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--org", type=uuid.UUID, default=None, help="only this organization")
    parser.add_argument("--apply", action="store_true", help="make the review tasks (default: report only)")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.org, arguments.apply))
