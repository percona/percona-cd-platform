"""Static assertions over the least-privilege IAM rendered in the root
instantiation files. moto cannot prove IAM, so these lock the load-bearing
policy decisions as plain-text regressions on the *.tf source.
"""

from __future__ import annotations

import pathlib
import re

import pytest

pytestmark = [pytest.mark.iam]

TF_DIR = pathlib.Path(__file__).resolve().parents[2]  # terraform/


def _tf(name: str) -> str:
    return (TF_DIR / name).read_text()


def test_ec2_policy_grants_delete_failed_remediation_actions() -> None:
    """The handler's DELETE_FAILED remediation calls these; the policy must
    grant all three or remediation AccessDenies at runtime."""
    tf = _tf("ec2-cleanup.tf")
    for action in (
        "ec2:RevokeSecurityGroupIngress",
        "ec2:DisassociateRouteTable",
        "ec2:DeleteRoute",
    ):
        assert action in tf, f"ec2-cleanup policy is missing {action}"


def test_ec2_terminate_scoped_to_instance_arn() -> None:
    tf = _tf("ec2-cleanup.tf")
    assert "ec2:TerminateInstances" in tf
    assert ":instance/*" in tf


def test_ec2_no_create_tags_grant() -> None:
    """The Cirrus auto-tag path was removed with Cirrus CI's 2026-06-01
    shutdown; the policy must not regain a tagging grant."""
    tf = _tf("ec2-cleanup.tf")
    assert "ec2:CreateTags" not in tf


def test_eksctl_stack_actions_scoped() -> None:
    tf = _tf("ec2-cleanup.tf")
    assert "cloudformation:DeleteStack" in tf
    assert "stack/eksctl-*-cluster/*" in tf


def test_volume_delete_scoped_to_volume_arn() -> None:
    tf = _tf("volume-cleanup.tf")
    assert "ec2:DeleteVolume" in tf
    assert ":volume/*" in tf


def test_snapshot_delete_scoped_and_tag_conditioned() -> None:
    """The snapshot reaper must only ever delete CSI-class snapshots: the
    DeleteSnapshot grant is scoped to snapshot ARNs AND carries the
    managed-by=ebs-csi-driver ResourceTag condition, so even a handler bug
    cannot reach DLM, AWS Backup, AMI or CloudFormation snapshots."""
    tf = _tf("snapshot-cleanup.tf")
    assert "ec2:DeleteSnapshot" in tf
    assert ":snapshot/*" in tf
    assert 'variable = "aws:ResourceTag/managed-by"' in tf
    assert "ebs-csi-driver" in tf


def test_snapshot_expiry_delete_scoped_and_tag_conditioned() -> None:
    """The expiry reaper may only delete a snapshot whose owner opted in: the
    DeleteSnapshot grant lives in one statement, is scoped to snapshot ARNs,
    requires the delete-after tag to be present and requires PerconaKeep to be
    absent, so even a handler bug cannot reach an untagged or a held
    snapshot."""
    tf = _tf("snapshot-expiry-cleanup.tf")
    statements = [s for s in tf.split("statement {") if "ec2:DeleteSnapshot" in s]
    assert len(statements) == 1, "the delete grant must live in exactly one statement"
    statement = statements[0]
    assert 'actions   = ["ec2:DeleteSnapshot"]' in statement, "the statement must grant nothing but the delete"
    assert 'resources = ["arn:aws:ec2:*::snapshot/*"]' in statement
    assert statement.count("resources") == 1
    conditions = set(re.findall(
        r'condition\s*{\s*test\s*=\s*"(\w+)"\s*variable\s*=\s*"([^"]+)"\s*values\s*=\s*\[([^\]]*)\]',
        statement,
    ))
    assert conditions == {
        ("Null", "aws:ResourceTag/delete-after", '"false"'),  # tag present
        ("Null", "aws:ResourceTag/PerconaKeep", '"true"'),    # hold absent
    }


def test_snapshot_expiry_policy_grants_no_other_write() -> None:
    """Describe plus the conditioned delete is the whole policy. A tagging
    grant would let the function add delete-after to a snapshot and then
    delete it, which would void the opt-in."""
    tf = _tf("snapshot-expiry-cleanup.tf")
    policy = tf.split('module "')[0]
    action_lists = re.findall(r'^\s*actions\s*=\s*\[([^\]]*)\]', policy, re.M)
    assert len(action_lists) == 2, "expected exactly the describe and the delete statements"
    actions = {action for action_list in action_lists for action in re.findall(r'"([^"]+)"', action_list)}
    assert actions == {"ec2:DescribeSnapshots", "ec2:DeleteSnapshot"}


def test_no_requested_region_condition_anywhere() -> None:
    """The reapers iterate regions in code, so an aws:RequestedRegion condition
    would silently break cross-region cleanup."""
    # Match the HCL condition form, not the comment that explains its absence.
    for name in ("ec2-cleanup.tf", "volume-cleanup.tf", "snapshot-cleanup.tf", "snapshot-expiry-cleanup.tf"):
        assert 'variable = "aws:RequestedRegion"' not in _tf(name), f"{name} must not pin RequestedRegion"


def test_ec2_cancel_spot_request_grant_scoped_to_request_arn() -> None:
    """The reaper cancels the persistent spot request behind an untagged spot
    instance before terminating it, so both the describe and the cancel must be
    granted, and the cancel must stay scoped to the account's request ARNs."""
    tf = _tf("ec2-cleanup.tf")
    assert "ec2:DescribeSpotInstanceRequests" in tf  # Describe* has no resource-level scoping
    statements = [s for s in tf.split("statement {") if "ec2:CancelSpotInstanceRequests" in s]
    assert len(statements) == 1, "the cancel grant must live in exactly one statement"
    # the exact account-qualified ARN, the resource type AWS defines for the action, and nothing else
    assert 'resources = ["arn:aws:ec2:*:${local.ec2_cleanup_acct}:spot-instances-request/*"]' in statements[0]
    assert statements[0].count("resources") == 1
