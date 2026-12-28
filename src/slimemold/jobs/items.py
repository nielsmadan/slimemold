from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from sqlite3 import Connection

from slimemold.jobs import alerts, store
from slimemold.runtime.layout import valid_name


@dataclass(frozen=True)
class ItemRejection:
    item_id: str
    error: str
    run_id: str
    alert_key: str
    alert_text: str
    inserted: bool


def item_project(item: Mapping[str, object]) -> tuple[str | None, str | None]:
    """Returns the item's project and an error sentence, exactly one of them None."""
    if "project" not in item:
        return None, None
    project = item["project"]
    if not isinstance(project, str) or not valid_name(project):
        return None, f"trigger item {str(item['id'])!r} names an invalid project: {project!r}"
    return project, None


def separate_items(
    db: Connection,
    *,
    job: str,
    limit_minutes: int,
    items: Sequence[Mapping[str, object]],
    now: int,
) -> tuple[list[tuple[Mapping[str, object], str | None]], list[ItemRejection]]:
    """Splits polled trigger items into acceptable ones and permanent rejections.

    Callers hold the write transaction. A rejected item gets a skipped run, one
    error alert, and is marked handed over so it is never offered again; the
    caller emits the alert for each new rejection once the transaction commits.
    Items already handed over are dropped, so a repeated intake records nothing.
    """
    accepted: list[tuple[Mapping[str, object], str | None]] = []
    rejected: list[ItemRejection] = []
    for item in items:
        project, error = item_project(item)
        if error is None:
            accepted.append((item, project))
            continue
        item_id = str(item["id"])
        if store.handed_over_items(db, job, [item_id]):
            continue
        run = store.create_run(
            db,
            job=job,
            source="trigger",
            limit_minutes=limit_minutes,
            created_at=now,
            state="skipped",
            reason=error,
            ended_at=now,
            item_key=item_id,
        )
        key = alerts.item_error_key(job, item_id, error)
        text = alerts.item_error_text(job, item_id, error)
        inserted = store.record_error_alert(
            db, key=key, kind="trigger", job=job, text=text, created_at=now
        )
        store.record_handed_over_items(db, job, run.run_id, [item_id], now)
        rejected.append(ItemRejection(item_id, error, run.run_id, key, text, inserted))
    return accepted, rejected
