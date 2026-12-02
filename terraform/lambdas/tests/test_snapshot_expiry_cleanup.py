"""Regression tests for the snapshot-expiry-cleanup reaper. Each test locks a
behavior that must not silently regress: only snapshots carrying the
delete-after tag are even considered, a snapshot survives the whole day its
tag names, an unreadable date keeps the snapshot, the MIN_AGE_DAYS floor
protects a fresh snapshot from a wrong date, the holds win over the expiry
(PerconaKeep, do-not-remove Name), snapshots owned by another lifecycle are
skipped (CSI, DLM, AWS Backup), DRY_RUN gates the delete, every listed region
is swept, and one failure never aborts the sweep.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import boto3
import pytest
from botocore.exceptions import ClientError
from freezegun import freeze_time
from moto import mock_aws

pytestmark = [pytest.mark.aws]

NOW = "2026-12-10 12:00:00"       # when the reaper runs
OLD = "2026-06-01 00:00:00"       # months old: well past the 7d floor
FRESH = "2026-12-08 12:00:00"     # 2 days old: below the 7d floor
EXPIRED = "2026-12-09"            # the day before NOW
TODAY = "2026-12-10"              # the day of NOW
FUTURE = "2027-01-15"
REGION = "us-east-1"
OTHER_REGION = "eu-west-1"


def _mk_snap(region, created_at, *, tags=None, size=8):
    with freeze_time(created_at):
        ec2 = boto3.client("ec2", region_name=region)
        vol = ec2.create_volume(AvailabilityZone=f"{region}a", Size=size)
        snap = ec2.create_snapshot(VolumeId=vol["VolumeId"])
        if tags:
            ec2.create_tags(
                Resources=[snap["SnapshotId"]],
                Tags=[{"Key": k, "Value": v} for k, v in tags.items()],
            )
        return snap["SnapshotId"]


def _exists(region, snap_id):
    ec2 = boto3.client("ec2", region_name=region)
    snaps = ec2.describe_snapshots(OwnerIds=["self"])["Snapshots"]
    return snap_id in [s["SnapshotId"] for s in snaps]


def _deleted_ids(result):
    return {row[1] for row in result["deleted"]}


def _skipped(result):
    return {row[1]: row[2] for row in result["skipped"]}


def _arm(monkeypatch, regions=REGION):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("MIN_AGE_DAYS", "7")
    monkeypatch.setenv("REGIONS", regions)


def _run(module):
    with freeze_time(NOW):
        return module.lambda_handler({}, None)


# ---- selection and the date rule -------------------------------------------


def test_expired_snapshot_is_reaped(snapshot_expiry_cleanup, monkeypatch):
    _arm(monkeypatch)
    with mock_aws():
        snap = _mk_snap(REGION, OLD, tags={"delete-after": EXPIRED}, size=100)
        result = _run(snapshot_expiry_cleanup)
        assert (REGION, snap, EXPIRED, 100) in [tuple(row) for row in result["deleted"]]
        assert not _exists(REGION, snap)


def test_snapshot_without_expiry_tag_never_considered(snapshot_expiry_cleanup, monkeypatch):
    """Selection is opt-in by tag: a snapshot without delete-after must not
    appear in the sweep at all, deleted or skipped, however old it is."""
    _arm(monkeypatch)
    with mock_aws():
        untagged = _mk_snap(REGION, OLD)
        named = _mk_snap(REGION, OLD, tags={"Name": "jenkins-pxb-pre-upgrade"})
        result = _run(snapshot_expiry_cleanup)
        for snap in (untagged, named):
            assert snap not in _deleted_ids(result)
            assert snap not in _skipped(result)
            assert _exists(REGION, snap)


def test_future_expiry_preserved(snapshot_expiry_cleanup, monkeypatch):
    _arm(monkeypatch)
    with mock_aws():
        snap = _mk_snap(REGION, OLD, tags={"delete-after": FUTURE})
        result = _run(snapshot_expiry_cleanup)
        assert _skipped(result)[snap] == "not-expired"
        assert _exists(REGION, snap)


def test_snapshot_survives_the_day_its_tag_names(snapshot_expiry_cleanup, monkeypatch):
    """delete-after is the last day the snapshot is kept: on that day it is
    still there, the day after it goes."""
    _arm(monkeypatch)
    with mock_aws():
        snap = _mk_snap(REGION, OLD, tags={"delete-after": TODAY})
        result = _run(snapshot_expiry_cleanup)
        assert _skipped(result)[snap] == "not-expired"
        assert _exists(REGION, snap)
        with freeze_time("2026-12-11 00:00:01"):
            result = snapshot_expiry_cleanup.lambda_handler({}, None)
        assert snap in _deleted_ids(result)
        assert not _exists(REGION, snap)


@pytest.mark.parametrize("value", [
    "",                       # empty tag value
    "2026-12-09T00:00:00Z",   # timestamp, not a date
    "20261209",               # compact ISO form
    "09-12-2026",             # day-first
    "2026-02-30",             # impossible date
    "2026-13-01",             # impossible month
    "never",
    "30d",
])
def test_unreadable_expiry_keeps_the_snapshot(snapshot_expiry_cleanup, monkeypatch, value):
    _arm(monkeypatch)
    with mock_aws():
        snap = _mk_snap(REGION, OLD, tags={"delete-after": value})
        result = _run(snapshot_expiry_cleanup)
        assert _skipped(result)[snap] == "invalid-delete-after"
        assert _exists(REGION, snap)


def test_expiry_value_tolerates_surrounding_whitespace(snapshot_expiry_cleanup, monkeypatch):
    _arm(monkeypatch)
    with mock_aws():
        snap = _mk_snap(REGION, OLD, tags={"delete-after": f" {EXPIRED} "})
        result = _run(snapshot_expiry_cleanup)
        assert snap in _deleted_ids(result)


# ---- the minimum-age floor ---------------------------------------------------


def test_fresh_snapshot_with_past_date_is_protected(snapshot_expiry_cleanup, monkeypatch):
    """A wrong year on a rollback point taken two days ago must not delete it."""
    _arm(monkeypatch)
    with mock_aws():
        snap = _mk_snap(REGION, FRESH, tags={"delete-after": "2025-12-20"})
        result = _run(snapshot_expiry_cleanup)
        assert _skipped(result)[snap] == "younger-than-7d"
        assert _exists(REGION, snap)


def test_min_age_floor_is_tunable(snapshot_expiry_cleanup, monkeypatch):
    _arm(monkeypatch)
    monkeypatch.setenv("MIN_AGE_DAYS", "1")
    with mock_aws():
        snap = _mk_snap(REGION, FRESH, tags={"delete-after": EXPIRED})
        result = _run(snapshot_expiry_cleanup)
        assert snap in _deleted_ids(result)


def test_invalid_min_age_falls_back_to_default(snapshot_expiry_cleanup, monkeypatch):
    _arm(monkeypatch)
    monkeypatch.setenv("MIN_AGE_DAYS", "soon")
    with mock_aws():
        snap = _mk_snap(REGION, FRESH, tags={"delete-after": EXPIRED})
        result = _run(snapshot_expiry_cleanup)
        assert _skipped(result)[snap] == "younger-than-7d"
        assert _exists(REGION, snap)


# ---- holds and foreign lifecycles -------------------------------------------


@pytest.mark.parametrize("keep_value", ["True", "true", "", "PerconaKeep"])
def test_perconakeep_wins_over_expiry(snapshot_expiry_cleanup, monkeypatch, keep_value):
    """The hold is the tag key, whatever its value: an expired snapshot that
    also carries PerconaKeep stays."""
    _arm(monkeypatch)
    with mock_aws():
        snap = _mk_snap(REGION, OLD, tags={"delete-after": EXPIRED, "PerconaKeep": keep_value})
        result = _run(snapshot_expiry_cleanup)
        assert _skipped(result)[snap] == "PerconaKeep"
        assert _exists(REGION, snap)


def test_do_not_remove_name_wins_over_expiry(snapshot_expiry_cleanup, monkeypatch):
    """A snapshot that inherits a data volume's Name keeps its protection."""
    _arm(monkeypatch)
    with mock_aws():
        snap = _mk_snap(
            REGION, OLD,
            tags={"delete-after": EXPIRED, "Name": "jenkins-pxb DATA, Do Not Remove"},
        )
        result = _run(snapshot_expiry_cleanup)
        assert _skipped(result)[snap] == "name:do-not-remove"
        assert _exists(REGION, snap)


def test_csi_managed_snapshot_left_to_its_own_reaper(snapshot_expiry_cleanup, monkeypatch):
    _arm(monkeypatch)
    with mock_aws():
        snap = _mk_snap(REGION, OLD, tags={"delete-after": EXPIRED, "managed-by": "ebs-csi-driver"})
        result = _run(snapshot_expiry_cleanup)
        assert _skipped(result)[snap] == "csi-managed"
        assert _exists(REGION, snap)


def test_skip_reason_policy_order(snapshot_expiry_cleanup):
    """Direct unit test of the pure policy helper. Covers the DLM and AWS
    Backup markers (aws:* tag keys cannot be created through the API or moto)
    and locks that a hold is reported before the date is even read."""
    mod = snapshot_expiry_cleanup
    old = dt.datetime(2026, 6, 1, tzinfo=dt.timezone.utc)
    today = dt.date(2026, 12, 10)
    cutoff = dt.datetime(2026, 12, 3, 12, tzinfo=dt.timezone.utc)

    def reason(tags, start_time=old):
        return mod._skip_reason(tags, start_time, today, cutoff, 7)

    assert reason({"delete-after": EXPIRED}) is None
    for marker in ("aws:dlm:lifecycle-policy-id", "aws:backup:source-resource"):
        assert reason({"delete-after": EXPIRED, marker: "x"}) == "foreign-lifecycle-tag"
    # A held snapshot reports the hold even when its date is unreadable.
    assert reason({"delete-after": "garbage", "PerconaKeep": "True"}) == "PerconaKeep"
    # A missing tag is unreadable, never "expired".
    assert reason({}) == "invalid-delete-after"
    # Not expired is reported before the age floor.
    fresh = dt.datetime(2026, 12, 9, tzinfo=dt.timezone.utc)
    assert reason({"delete-after": FUTURE}, fresh) == "not-expired"
    assert reason({"delete-after": EXPIRED}, fresh) == "younger-than-7d"


# ---- dry run ------------------------------------------------------------------


def test_dry_run_reports_but_deletes_nothing(snapshot_expiry_cleanup, monkeypatch):
    _arm(monkeypatch)
    monkeypatch.setenv("DRY_RUN", "true")
    with mock_aws():
        snap = _mk_snap(REGION, OLD, tags={"delete-after": EXPIRED})
        result = _run(snapshot_expiry_cleanup)
        assert snap in _deleted_ids(result)
        assert result["dry_run"] is True
        assert _exists(REGION, snap)


def test_dry_run_unset_defaults_safe(snapshot_expiry_cleanup, monkeypatch):
    monkeypatch.setenv("REGIONS", REGION)
    with mock_aws():
        snap = _mk_snap(REGION, OLD, tags={"delete-after": EXPIRED})
        result = _run(snapshot_expiry_cleanup)
        assert result["dry_run"] is True
        assert _exists(REGION, snap)


@pytest.mark.parametrize("value", ["", "yes", "no", "0", "1", "off", "disabled", "flase"])
def test_unexpected_dry_run_value_keeps_the_dry_run(snapshot_expiry_cleanup, monkeypatch, value):
    """The safety knob fails closed: an empty value or a typo must not arm the
    delete."""
    _arm(monkeypatch)
    monkeypatch.setenv("DRY_RUN", value)
    with mock_aws():
        snap = _mk_snap(REGION, OLD, tags={"delete-after": EXPIRED})
        result = _run(snapshot_expiry_cleanup)
        assert result["dry_run"] is True
        assert _exists(REGION, snap)


@pytest.mark.parametrize("value", ["false", "False", "FALSE", " false "])
def test_explicit_false_arms_the_reaper(snapshot_expiry_cleanup, monkeypatch, value):
    _arm(monkeypatch)
    monkeypatch.setenv("DRY_RUN", value)
    with mock_aws():
        snap = _mk_snap(REGION, OLD, tags={"delete-after": EXPIRED})
        result = _run(snapshot_expiry_cleanup)
        assert result["dry_run"] is False
        assert not _exists(REGION, snap)


# ---- regions and failure isolation ------------------------------------------


def test_every_listed_region_is_swept(snapshot_expiry_cleanup, monkeypatch):
    _arm(monkeypatch, regions=f"{REGION},{OTHER_REGION}")
    with mock_aws():
        first = _mk_snap(REGION, OLD, tags={"delete-after": EXPIRED})
        second = _mk_snap(OTHER_REGION, OLD, tags={"delete-after": EXPIRED})
        result = _run(snapshot_expiry_cleanup)
        assert {(row[0], row[1]) for row in result["deleted"]} == {(REGION, first), (OTHER_REGION, second)}
        assert not _exists(REGION, first) and not _exists(OTHER_REGION, second)


def test_region_outside_the_list_is_untouched(snapshot_expiry_cleanup, monkeypatch):
    _arm(monkeypatch, regions=REGION)
    with mock_aws():
        snap = _mk_snap(OTHER_REGION, OLD, tags={"delete-after": EXPIRED})
        result = _run(snapshot_expiry_cleanup)
        assert result["deleted"] == []
        assert _exists(OTHER_REGION, snap)


def test_default_regions_cover_the_fleet(snapshot_expiry_cleanup, monkeypatch):
    """The Jenkins masters and the cluster live in these six regions."""
    monkeypatch.delenv("REGIONS", raising=False)
    fleet = {"us-east-1", "us-east-2", "us-west-1", "us-west-2", "eu-central-1", "eu-west-1"}
    assert fleet <= set(snapshot_expiry_cleanup._regions())


def _fake_snapshot(snap_id, expiry=EXPIRED):
    return {
        "SnapshotId": snap_id,
        "VolumeId": "vol-x",
        "VolumeSize": 8,
        "StartTime": dt.datetime(2026, 6, 1, tzinfo=dt.timezone.utc),
        "Tags": [{"Key": "delete-after", "Value": expiry}],
    }


def test_failed_delete_does_not_abort_sweep(snapshot_expiry_cleanup, monkeypatch):
    """One undeletable snapshot (e.g. AMI-bound InvalidSnapshot.InUse) is
    recorded and skipped. Fake client: moto cannot bind an AMI mid-sweep."""
    pages = [{"Snapshots": [_fake_snapshot("snap-fails"), _fake_snapshot("snap-ok")]}]

    def delete_snapshot(SnapshotId):
        if SnapshotId == "snap-fails":
            raise ClientError(
                {"Error": {"Code": "InvalidSnapshot.InUse", "Message": "ami-bound"}},
                "DeleteSnapshot",
            )

    fake_client = SimpleNamespace(
        get_paginator=lambda name: SimpleNamespace(paginate=lambda **kw: pages),
        delete_snapshot=delete_snapshot,
    )
    monkeypatch.setattr(snapshot_expiry_cleanup.boto3, "client", lambda *a, **kw: fake_client)
    _arm(monkeypatch)

    result = _run(snapshot_expiry_cleanup)
    assert "snap-ok" in _deleted_ids(result)
    assert _skipped(result)["snap-fails"] == "error:InvalidSnapshot.InUse"


def test_broken_region_does_not_abort_sweep(snapshot_expiry_cleanup, monkeypatch):
    """A region whose listing fails (opt-in region, throttle, outage) is logged
    and the remaining regions are still swept."""
    deleted_calls = []

    def client(service, region_name):
        def paginate(**kwargs):
            if region_name == "eu-west-3":
                raise ClientError({"Error": {"Code": "AuthFailure", "Message": "nope"}}, "DescribeSnapshots")
            return [{"Snapshots": [_fake_snapshot(f"snap-{region_name}")]}]

        return SimpleNamespace(
            get_paginator=lambda name: SimpleNamespace(paginate=paginate),
            delete_snapshot=lambda SnapshotId: deleted_calls.append(SnapshotId),
        )

    monkeypatch.setattr(snapshot_expiry_cleanup.boto3, "client", client)
    _arm(monkeypatch, regions="eu-west-3,us-east-1")

    result = _run(snapshot_expiry_cleanup)
    assert deleted_calls == ["snap-us-east-1"]
    assert _deleted_ids(result) == {"snap-us-east-1"}


def test_selection_filter_is_the_expiry_tag(snapshot_expiry_cleanup, monkeypatch):
    """The listing itself is bounded to own snapshots carrying the tag, so the
    sweep never pages through DLM, AWS Backup or AMI snapshots."""
    seen = {}

    def paginate(**kwargs):
        seen.update(kwargs)
        return [{"Snapshots": []}]

    fake_client = SimpleNamespace(
        get_paginator=lambda name: SimpleNamespace(paginate=paginate),
        delete_snapshot=lambda SnapshotId: None,
    )
    monkeypatch.setattr(snapshot_expiry_cleanup.boto3, "client", lambda *a, **kw: fake_client)
    _arm(monkeypatch)

    _run(snapshot_expiry_cleanup)
    assert seen["OwnerIds"] == ["self"]
    assert seen["Filters"] == [{"Name": "tag-key", "Values": ["delete-after"]}]
