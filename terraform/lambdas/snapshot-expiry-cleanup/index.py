"""Daily reaper of EBS snapshots whose ``delete-after`` date has passed.

A manual snapshot (a rollback point taken before a master change, a migration
safety net) has no lifecycle of its own. Its owner states one by tagging it
``delete-after=YYYY-MM-DD``. This reaper enforces that date:

* selects only snapshots that carry the ``delete-after`` tag, so a snapshot
  without the tag is never considered,
* deletes a snapshot only once the date has fully passed in UTC (the snapshot
  survives the whole day named by the tag),
* skips a value that is not a strict ``YYYY-MM-DD`` date (fails closed and
  logs an error, so a typo keeps the snapshot),
* never deletes a snapshot younger than ``MIN_AGE_DAYS``, whatever the tag
  says, so a wrong year on a fresh rollback point cannot delete it,
* keeps the account opt-outs: a ``PerconaKeep`` tag, or ``do not remove`` in
  the Name (case-insensitive). The hold wins over the expiry date,
* skips snapshots owned by another lifecycle: the CSI class
  (``managed-by=ebs-csi-driver``, aged by snapshot-cleanup), DLM
  (``aws:dlm:*``) and AWS Backup (``aws:backup:*``),
* gates the actual delete behind ``DRY_RUN``,
* isolates failures: one undeletable snapshot (e.g. an AMI-bound
  ``InvalidSnapshot.InUse``) or one broken region never aborts the sweep,
* returns structured data instead of only logging.

IAM is the second, fail-closed gate: the ``ec2:DeleteSnapshot`` grant requires
the ``delete-after`` tag to be present and the ``PerconaKeep`` tag to be absent
(terraform/snapshot-expiry-cleanup.tf), so a handler bug cannot delete an untagged or
a held snapshot.

Environment (read at invocation, so a Terraform ``DRY_RUN`` flip is a plain
apply, and tests can pin values deterministically):

* ``DRY_RUN``       -- only ``"false"`` (any case) arms the delete. Unset,
  empty or any other value keeps the dry run. The Terraform instantiation sets
  it explicitly
* ``MIN_AGE_DAYS``  -- int (default ``7``; non-numeric values fall back to 7)
* ``REGIONS``       -- CSV of regions (default the 8-region list below; also
  lets tests bound the scan to one region)
"""

from __future__ import annotations

import logging
import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel("INFO")

DEFAULT_REGIONS: list[str] = [
    "us-east-1", "us-east-2", "us-west-1", "us-west-2",
    "eu-central-1", "eu-west-1", "eu-west-2", "eu-west-3",
]
EXPIRY_TAG: str = "delete-after"
EXPIRY_FORMAT: re.Pattern[str] = re.compile(r"\d{4}-\d{2}-\d{2}")
KEEP_TAG: str = "PerconaKeep"
KEEP_NAME_SUBSTR: str = "do not remove"
CSI_TAG_KEY: str = "managed-by"
CSI_TAG_VALUE: str = "ebs-csi-driver"
FOREIGN_LIFECYCLE_PREFIXES: tuple[str, ...] = ("aws:dlm:", "aws:backup:")
DEFAULT_MIN_AGE_DAYS: int = 7

# (region, snapshot_id, delete_after, size_gib)
DeletedRow = tuple[str, str, str, int]
# (region, snapshot_id, reason)
SkippedRow = tuple[str, str, str]


def _regions() -> list[str]:
    raw = os.environ.get("REGIONS", "").strip()
    return [r.strip() for r in raw.split(",") if r.strip()] or DEFAULT_REGIONS


def _dry_run() -> bool:
    """Armed only by an explicit ``false`` (any case). An empty, missing or
    unexpected value keeps the dry run."""
    return os.environ.get("DRY_RUN", "true").strip().lower() != "false"


def _min_age_days() -> int:
    raw = os.environ.get("MIN_AGE_DAYS", str(DEFAULT_MIN_AGE_DAYS))
    try:
        return int(raw)
    except ValueError:
        logger.error(f"Invalid MIN_AGE_DAYS '{raw}'; falling back to {DEFAULT_MIN_AGE_DAYS}")
        return DEFAULT_MIN_AGE_DAYS


def _tags(snapshot: dict[str, Any]) -> dict[str, str]:
    return {t["Key"]: t.get("Value", "") for t in (snapshot.get("Tags") or [])}


def _parse_expiry(value: str) -> date | None:
    """Strict ``YYYY-MM-DD``. Returns None for any other form or an impossible
    date, so the caller keeps the snapshot."""
    candidate = value.strip()
    if not EXPIRY_FORMAT.fullmatch(candidate):
        return None
    try:
        return date.fromisoformat(candidate)
    except ValueError:
        return None


def _skip_reason(
    tags: dict[str, str],
    start_time: datetime,
    today: date,
    min_age_cutoff: datetime,
    min_age_days: int,
) -> str | None:
    """Pure per-snapshot policy. Returns a skip reason, or None when the
    snapshot is deletable."""
    if KEEP_TAG in tags:
        return "PerconaKeep"
    if KEEP_NAME_SUBSTR in tags.get("Name", "").lower():
        return "name:do-not-remove"
    if tags.get(CSI_TAG_KEY) == CSI_TAG_VALUE:
        return "csi-managed"
    if any(key.startswith(FOREIGN_LIFECYCLE_PREFIXES) for key in tags):
        return "foreign-lifecycle-tag"
    expiry = _parse_expiry(tags.get(EXPIRY_TAG, ""))
    if expiry is None:
        return "invalid-delete-after"
    if today <= expiry:
        return "not-expired"
    if start_time > min_age_cutoff:
        return f"younger-than-{min_age_days}d"
    return None


def _process_region(
    region: str,
    now: datetime,
    min_age_days: int,
    dry_run: bool,
    deleted: list[DeletedRow],
    skipped: list[SkippedRow],
) -> None:
    ec2 = boto3.client("ec2", region_name=region)
    min_age_cutoff = now - timedelta(days=min_age_days)
    paginator = ec2.get_paginator("describe_snapshots")
    for page in paginator.paginate(
        OwnerIds=["self"],
        Filters=[{"Name": "tag-key", "Values": [EXPIRY_TAG]}],
    ):
        for snap in page["Snapshots"]:
            snap_id, size = snap["SnapshotId"], snap.get("VolumeSize", 0)
            tags = _tags(snap)
            expiry_raw = tags.get(EXPIRY_TAG, "")
            reason = _skip_reason(tags, snap["StartTime"], now.date(), min_age_cutoff, min_age_days)
            if reason:
                if reason == "invalid-delete-after":
                    logger.error(f"{snap_id} in {region} has an unreadable {EXPIRY_TAG} '{expiry_raw}'; kept")
                skipped.append((region, snap_id, reason))
                continue
            if dry_run:
                logger.info(f"DRY_RUN would delete {snap_id} ({size} GiB, {EXPIRY_TAG}={expiry_raw}) in {region}")
                deleted.append((region, snap_id, expiry_raw, size))
                continue
            try:
                ec2.delete_snapshot(SnapshotId=snap_id)
            except ClientError as e:
                # E.g. InvalidSnapshot.InUse when an AMI references it. Record
                # and keep sweeping.
                logger.error(f"Failed to delete {snap_id} in {region}: {e}")
                skipped.append((region, snap_id, f"error:{e.response.get('Error', {}).get('Code', 'ClientError')}"))
                continue
            logger.info(f"Deleted {snap_id} ({size} GiB, {EXPIRY_TAG}={expiry_raw}) in {region}")
            deleted.append((region, snap_id, expiry_raw, size))


def lambda_handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    dry_run: bool = _dry_run()
    min_age_days: int = _min_age_days()
    now: datetime = datetime.now(timezone.utc)

    deleted: list[DeletedRow] = []
    skipped: list[SkippedRow] = []

    for region in _regions():
        try:
            _process_region(region, now, min_age_days, dry_run, deleted, skipped)
        except Exception as e:  # noqa: BLE001 - one broken region must not abort the sweep
            logger.error(f"Region {region} error: {e}")
            continue

    logger.info(
        f"Summary: {len(deleted)} deleted, {len(skipped)} skipped "
        f"(DRY_RUN={dry_run}, MIN_AGE_DAYS={min_age_days})"
    )
    return {"deleted": deleted, "skipped": skipped, "dry_run": dry_run}
