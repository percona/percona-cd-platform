"""Reaper of untagged EC2 instances, with orphan EKS-stack cleanup, across all
regions.

Behavior of record: PS-10899 (Percona-Lab/jenkins-pipelines LambdaEC2Cleanup).
For every region it:

* skips EKS-managed instances whose cluster has a valid billing tag (instance
  tag, or the ``eksctl-<cluster>-cluster`` CloudFormation stack tag) or matches
  ``EKS_SKIP_PATTERN``; an EKS instance with no billing tag marks its
  ``eksctl-<cluster>-cluster`` stack for deletion (it does NOT enumerate
  standalone orphan stacks),
* terminates instances older than 600s that lack a valid ``iit-billing-tag``,
* age-bounds ephemeral package-testing molecule instances: their non-numeric
  ``iit-billing-tag`` (e.g. ``ps_80_package_testing``) would otherwise exempt
  them forever, but an aborted build skips ``molecule destroy`` and leaks
  them, so tags matching ``MOLECULE_BILLING_PATTERN`` are terminated past
  ``MOLECULE_MAX_AGE_HOURS`` instead (7h clears the worst genuine run, 4.34h),
* cancels the persistent spot request behind an untagged spot instance before
  terminating it. Otherwise AWS launches a replacement the moment the instance
  dies and the reaper terminates that one on its next cycle, forever. An
  aborted Jenkins build left exactly that loop running for a week in 2026-09.
* reads the billing tag of a spot instance that has none of its own from the
  spot request that launched it. The Jenkins EC2 plugin tags the request, AWS
  does not copy request tags to the instance, and a tag another tool writes
  first stops the plugin from pushing its template tags later, so the request
  can be the only place a Jenkins spot worker's billing tag lives. A failed
  lookup protects the instance and counts as a spot request error.

The original Lambda also auto-tagged Cirrus CI instances to protect them;
Cirrus CI shut down on 2026-06-01, so that path was dropped: a leftover
``CIRRUS_CI``-tagged instance is now reaped like any other untagged one.

``iit-billing-tag`` is treated as a unix-epoch expiry when numeric (a future
value keeps the instance), otherwise as a permanent category. IAM therefore
cannot scope ``TerminateInstances`` by tag (it can't compare a tag to the
clock); the execution policy scopes it to account instance ARNs instead.

Changes vs the inline CloudFormation version:

* env (``DRY_RUN``, ``EKS_SKIP_PATTERN``, ``REGIONS``) is read at invocation,
  not import, so a Terraform ``DRY_RUN`` flip is a plain apply and tests are
  deterministic,
* no module-level mutable cluster accumulator (warm containers reused it); it is
  threaded through the call,
* returns structured data instead of only logging.

Environment:

* ``DRY_RUN``                  -- only ``"false"`` (any case) arms the reaper.
  Unset, empty or malformed values stay in dry-run
* ``EKS_SKIP_PATTERN``         -- regex of cluster names to spare (default ``"pe-.*"``)
* ``MOLECULE_BILLING_PATTERN`` -- regex on ``iit-billing-tag`` identifying
  age-bounded molecule instances (default ``".*_package_testing$"``; invalid
  regex disables the age-bound, never the rest of the reaper)
* ``MOLECULE_MAX_AGE_HOURS``   -- age bound for matches (default ``"7"``;
  non-numeric and non-positive values fall back to 7)
* ``REGIONS``                  -- CSV to scan; default = every region from
  ``describe_regions()`` (the CSV also lets tests bound the scan)
"""

from __future__ import annotations

import datetime
import logging
import os
import re
from typing import Any

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel("INFO")

TerminatedInfo = dict[str, Any]
SkippedInfo = dict[str, str]

DEFAULT_MOLECULE_MAX_AGE_HOURS: float = 7
# A ten-digit unix epoch typed with a decimal part. Shorter decimals such as the
# version "8.4" are categories, reading them as an epoch would expire them.
DECIMAL_EPOCH = re.compile(r"(\d{10})\.\d*")


def _dry_run() -> bool:
    return os.environ.get("DRY_RUN", "true").strip().lower() != "false"


def _eks_skip_pattern() -> str:
    return os.environ.get("EKS_SKIP_PATTERN", "pe-.*")


def _molecule_re() -> re.Pattern[str] | None:
    """Compiled MOLECULE_BILLING_PATTERN, or None (age-bound disabled) when the
    pattern is invalid. Only the molecule age-bound degrades; the rest of the
    reaper is unaffected."""
    pattern = os.environ.get("MOLECULE_BILLING_PATTERN", r".*_package_testing$")
    try:
        return re.compile(pattern)
    except re.error as e:
        logger.error(f"Invalid MOLECULE_BILLING_PATTERN '{pattern}': {e}; molecule age-bound disabled")
        return None


def _molecule_max_age_seconds() -> int:
    raw = os.environ.get("MOLECULE_MAX_AGE_HOURS", str(DEFAULT_MOLECULE_MAX_AGE_HOURS))
    try:
        seconds = int(float(raw) * 3600)
    except (ValueError, OverflowError):
        seconds = 0
    if seconds <= 0:
        logger.error(f"Invalid MOLECULE_MAX_AGE_HOURS '{raw}'; falling back to {DEFAULT_MOLECULE_MAX_AGE_HOURS}")
        return int(DEFAULT_MOLECULE_MAX_AGE_HOURS * 3600)
    return seconds


def _regions() -> list[str]:
    raw = os.environ.get("REGIONS", "").strip()
    if raw:
        return [r.strip() for r in raw.split(",") if r.strip()]
    return [r["RegionName"] for r in boto3.client("ec2").describe_regions()["Regions"]]


def convert_tags_to_dict(tags: list[dict[str, str]] | None) -> dict[str, str]:
    return {tag["Key"]: tag["Value"] for tag in tags} if tags else {}


def get_eks_cluster_name(tags_dict: dict[str, str]) -> str | None:
    for key in ("aws:eks:cluster-name", "eks:eks-cluster-name"):
        if key in tags_dict:
            return tags_dict[key]
    for key in tags_dict:
        if key.startswith("kubernetes.io/cluster/"):
            return key.replace("kubernetes.io/cluster/", "")
    return None


def has_valid_billing_tag(tags_dict: dict[str, str]) -> bool:
    """True if iit-billing-tag is a non-numeric category or a future epoch."""
    tag_value = tags_dict.get("iit-billing-tag")
    if not tag_value:
        return False
    decimal_epoch = DECIMAL_EPOCH.fullmatch(tag_value.strip())
    try:
        exp = int(decimal_epoch.group(1) if decimal_epoch else tag_value)
    except ValueError:
        logger.info(f"Valid billing tag category: {tag_value}")
        return True
    now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    if exp > now:
        logger.info(f"Valid billing tag expiration {exp} (expires in {exp - now}s)")
        return True
    logger.info(f"Billing tag expired: {exp} < {now} (expired {now - exp}s ago)")
    return False


def eks_stack_has_valid_billing(cluster_name: str | None, region: str) -> bool:
    """Whether the cluster's eksctl-<name>-cluster stack protects it from
    deletion. FAILS CLOSED: any error determining the stack's tags
    (AccessDenied, throttling, transient) returns True (protect). Only a
    confirmed-missing stack, or a stack with a confirmed missing/expired billing
    tag, returns False -- so a transient CFN error can never get a tagged
    cluster's stack deleted."""
    if not cluster_name:
        return False
    stack_name = f"eksctl-{cluster_name}-cluster"
    try:
        cfn = boto3.client("cloudformation", region_name=region)
        resp = cfn.describe_stacks(StackName=stack_name)
        tags = {t["Key"]: t["Value"] for t in resp["Stacks"][0].get("Tags", [])}
        # Run through the same epoch/category check so an EXPIRED numeric tag
        # does not protect the stack forever.
        return has_valid_billing_tag(tags)
    except ClientError as e:
        if "does not exist" in str(e):
            return False  # no stack -> no CFN-level protection
        logger.error(f"CF tag check error for {stack_name} in {region}: {e}; failing closed (protect)")
        return True
    except Exception as e:  # noqa: BLE001 - any uncertainty must protect, never reap
        logger.error(f"Unexpected CF error for {stack_name} in {region}: {e}; failing closed (protect)")
        return True


def is_eks_managed(
    instance: Any,
    region: str,
    eks_skip_pattern: str,
    clusters_to_delete: dict[str, set[str]],
) -> bool:
    tags_dict = convert_tags_to_dict(instance.tags)
    indicators = (
        "kubernetes.io/cluster/", "aws:eks:cluster-name",
        "eks:eks-cluster-name", "eks:kubernetes-node-pool-name",
        "aws:ec2:managed-launch",
    )
    if not any(ind in key for key in tags_dict for ind in indicators):
        return False

    cluster_name = get_eks_cluster_name(tags_dict)
    if has_valid_billing_tag(tags_dict):
        logger.info(f"{instance.id} EKS ({cluster_name}), has billing tag, skip")
        return True
    if eks_stack_has_valid_billing(cluster_name, region):
        logger.info(f"{instance.id} EKS ({cluster_name}), stack billing tag valid or undeterminable, skip")
        return True

    if cluster_name and eks_skip_pattern:
        try:
            if re.match(eks_skip_pattern, cluster_name):
                logger.info(f"{instance.id} EKS ({cluster_name}), matches skip pattern, skip")
            else:
                logger.info(f"{instance.id} EKS ({cluster_name}), no billing tag, mark stack for deletion")
                clusters_to_delete.setdefault(region, set()).add(cluster_name)
        except re.error as e:
            logger.error(f"Invalid regex '{eks_skip_pattern}': {e}, skipping all EKS")
    return True


def should_terminate(
    instance: Any,
    molecule_re: re.Pattern[str] | None = None,
    molecule_max_age_s: int = 0,
    request_tags: dict[str, str] | None = None,
) -> bool:
    tags_dict = convert_tags_to_dict(instance.tags)
    # The instance's own billing tag wins. Without one, the spot request's tag
    # stands in and goes through the same molecule and expiry rules.
    if "iit-billing-tag" not in tags_dict and request_tags and "iit-billing-tag" in request_tags:
        tags_dict = {**tags_dict, "iit-billing-tag": request_tags["iit-billing-tag"]}
    running = datetime.datetime.now(datetime.timezone.utc) - instance.launch_time
    # Ephemeral package-testing molecule instances carry a non-numeric
    # iit-billing-tag (e.g. ps_80_package_testing) that has_valid_billing_tag
    # treats as a permanent category exemption. They leak when a build is
    # aborted before "molecule destroy" runs, so age-bound them instead.
    billing_tag = tags_dict.get("iit-billing-tag", "")
    if billing_tag and molecule_re and molecule_re.match(billing_tag):
        if running.total_seconds() > molecule_max_age_s:
            logger.info(
                f"Molecule leak: {instance.id} tag={billing_tag} "
                f"age={int(running.total_seconds())}s > {molecule_max_age_s}s, terminate"
            )
            return True
        return False
    if has_valid_billing_tag(tags_dict):
        return False
    return running.total_seconds() > 600


def get_name_tag(instance: Any) -> str | None:
    return convert_tags_to_dict(instance.tags).get("Name")


def spot_request_id(instance: Any) -> str | None:
    """The spot request that launched ``instance``, None for on-demand."""
    return getattr(instance, "spot_instance_request_id", None)


def spot_request_tags(instance: Any, region: str, ec2_client: Any = None) -> dict[str, str] | None:
    """Tags of the spot request that launched ``instance``.

    Returns ``{}`` when there is nothing to read (on-demand, or a request record
    already purged behind a long-lived instance) and ``None`` when the lookup
    failed. The caller protects the instance on ``None``: an undeterminable
    request must never get a tagged Jenkins worker terminated."""
    request_id = None
    try:
        request_id = spot_request_id(instance)
        if not request_id:
            return {}
        ec2 = ec2_client or boto3.client("ec2", region_name=region)
        requests = ec2.describe_spot_instance_requests(SpotInstanceRequestIds=[request_id])["SpotInstanceRequests"]
        return convert_tags_to_dict(requests[0].get("Tags")) if requests else {}
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "InvalidSpotInstanceRequestID.NotFound":
            return {}
        logger.error(f"Spot request {request_id or 'lookup'} tags behind {instance.id} in {region}: {e}; protecting")
        return None
    except Exception as e:  # noqa: BLE001 - any uncertainty must protect, never reap
        logger.error(f"Spot request {request_id or 'lookup'} tags behind {instance.id} in {region}: {e}; protecting")
        return None


def cancel_persistent_spot_request(
    instance: Any, region: str, dry_run: bool, ec2_client: Any = None,
) -> tuple[str | None, str | None]:
    """Cancel the persistent spot request behind ``instance`` before it is
    terminated, so AWS does not launch a replacement the reaper would terminate
    again next cycle.

    Returns ``(request_id, None)`` when the request was (or in dry-run would be)
    cancelled, ``(None, None)`` when there is nothing to cancel (on-demand, a
    one-time request, which closes with its instance, or a request already
    cancelled or closed), and ``(None, error)`` when the lookup or the cancel
    failed. The caller terminates the instance in every case: a swallowed error
    must never leave an untagged instance running. The error is reported rather
    than only logged so a permanently failing cancel (an IAM regression, say) is
    visible in the result instead of silently feeding the relaunch loop."""
    request_id = None
    try:
        request_id = spot_request_id(instance)
        if not request_id:
            return None, None
        ec2 = ec2_client or boto3.client("ec2", region_name=region)
        requests = ec2.describe_spot_instance_requests(SpotInstanceRequestIds=[request_id])["SpotInstanceRequests"]
        if not requests or requests[0].get("Type") != "persistent":
            return None, None
        # open, active and disabled all relaunch or re-open when their instance is terminated. A disabled
        # request is one whose instance stopped between our scan and this lookup, cancel it too.
        state = requests[0].get("State")
        if state in ("cancelled", "closed", "completed", "failed"):
            logger.info(f"Spot request {request_id} behind {instance.id} is already {state}, nothing to cancel")
            return None, None
        if dry_run:
            logger.info(f"DRY_RUN: would cancel persistent spot request {request_id} behind {instance.id}")
            return request_id, None
        ec2.cancel_spot_instance_requests(SpotInstanceRequestIds=[request_id])
        logger.info(f"Cancelled persistent spot request {request_id} behind {instance.id} in {region}")
        return request_id, None
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "InvalidSpotInstanceRequestID.NotFound":
            # the request record was purged behind a long-lived instance: nothing left to relaunch from
            logger.info(f"Spot request {request_id} behind {instance.id} no longer exists, nothing to cancel")
            return None, None
        logger.error(f"Spot request {request_id or 'lookup'} behind {instance.id} in {region}: {e}")
        return None, f"{request_id or 'lookup'}: {e}"
    except Exception as e:  # noqa: BLE001 - the request lookup must never block the termination
        logger.error(f"Spot request {request_id or 'lookup'} behind {instance.id} in {region}: {e}")
        return None, f"{request_id or 'lookup'}: {e}"


def cleanup_failed_stack(stack_name: str, region: str) -> bool:
    """Best-effort remediation of DELETE_FAILED resources so the retry can
    proceed: revoke leftover SG ingress, disassociate route tables, delete
    routes."""
    try:
        cfn = boto3.client("cloudformation", region_name=region)
        ec2 = boto3.client("ec2", region_name=region)
        failed: dict[str, dict[str, Any]] = {}
        for page in cfn.get_paginator("describe_stack_events").paginate(StackName=stack_name):
            for ev in page["StackEvents"]:
                if ev.get("ResourceStatus") == "DELETE_FAILED":
                    lid = ev["LogicalResourceId"]
                    failed.setdefault(lid, {"Type": ev["ResourceType"], "PhysicalId": ev.get("PhysicalResourceId")})
        if not failed:
            return True
        logger.info(f"Cleaning {len(failed)} failed resources for {stack_name}")
        for res in failed.values():
            rtype, pid = res["Type"], res["PhysicalId"]
            try:
                if rtype == "AWS::EC2::SecurityGroupIngress" and pid:
                    sg_id = pid.split("|")[0] if "|" in pid else None
                    if sg_id and sg_id.startswith("sg-"):
                        r = ec2.describe_security_groups(GroupIds=[sg_id])
                        if r["SecurityGroups"] and r["SecurityGroups"][0]["IpPermissions"]:
                            ec2.revoke_security_group_ingress(
                                GroupId=sg_id,
                                IpPermissions=r["SecurityGroups"][0]["IpPermissions"],
                            )
                elif rtype == "AWS::EC2::SubnetRouteTableAssociation" and pid and pid.startswith("rtbassoc-"):
                    ec2.disassociate_route_table(AssociationId=pid)
                elif rtype == "AWS::EC2::Route" and pid:
                    parts = pid.split("_")
                    if len(parts) == 2 and parts[0].startswith("rtb-"):
                        ec2.delete_route(RouteTableId=parts[0], DestinationCidrBlock=parts[1])
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code", "")
                if code not in ("InvalidGroup.NotFound", "InvalidAssociationID.NotFound", "InvalidRoute.NotFound"):
                    logger.warning(f"Cleanup {rtype} {pid}: {e}")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Cleanup error {rtype} {pid}: {e}")
        return True
    except Exception as e:  # noqa: BLE001
        logger.error(f"Failed stack cleanup {stack_name}: {e}")
        return False


def delete_eks_stack(cluster_name: str, region: str, dry_run: bool) -> bool:
    try:
        cfn = boto3.client("cloudformation", region_name=region)
        stack_name = f"eksctl-{cluster_name}-cluster"
        try:
            resp = cfn.describe_stacks(StackName=stack_name)
            stack = resp["Stacks"][0]
            status = stack["StackStatus"]
        except ClientError as e:
            if "does not exist" in str(e):
                logger.warning(f"CF stack {stack_name} not found in {region}")
                return False
            raise
        # TOCTOU guard: a valid billing tag may have been added between the scan
        # (is_eks_managed) and now. Re-read the stack tags immediately before
        # deleting and abort if it is now protected.
        tags = {t["Key"]: t["Value"] for t in stack.get("Tags", [])}
        if has_valid_billing_tag(tags):
            logger.info(f"{stack_name} acquired a valid billing tag since scan; skipping deletion")
            return False
        if status == "DELETE_FAILED":
            if dry_run:
                logger.info(f"DRY_RUN: would retry deletion of {stack_name}")
            else:
                cleanup_failed_stack(stack_name, region)
                cfn.delete_stack(StackName=stack_name)
                logger.info(f"Retrying deletion of {stack_name}")
            return True
        if "DELETE" in status and status != "DELETE_COMPLETE":
            logger.info(f"Stack {stack_name} already deleting ({status})")
            return True
        if dry_run:
            logger.info(f"DRY_RUN: would delete CF stack {stack_name} for {cluster_name} in {region}")
        else:
            cfn.delete_stack(StackName=stack_name)
            logger.info(f"Deleted CF stack {stack_name} for {cluster_name} in {region}")
        return True
    except ClientError as e:
        logger.error(f"CF delete failed for {cluster_name} in {region}: {e}")
        return False
    except Exception as e:  # noqa: BLE001
        logger.error(f"Unexpected error deleting {cluster_name} in {region}: {e}")
        return False


def process_region(
    region: str,
    dry_run: bool,
    eks_skip_pattern: str,
    clusters_to_delete: dict[str, set[str]],
    molecule_re: re.Pattern[str] | None = None,
    molecule_max_age_s: int = 0,
) -> tuple[list[TerminatedInfo], list[SkippedInfo], int]:
    ec2 = boto3.resource("ec2", region_name=region)
    ec2_client = boto3.client("ec2", region_name=region)  # one per region for the spot request calls
    instances = ec2.instances.filter(
        Filters=[{"Name": "instance-state-name", "Values": ["running"]}]
    )
    terminated: list[TerminatedInfo] = []
    skipped: list[SkippedInfo] = []
    spot_request_errors = 0  # counted here, not from the rows, so a failed terminate cannot hide a failed cancel

    for instance in instances:
        try:
            if is_eks_managed(instance, region, eks_skip_pattern, clusters_to_delete):
                cluster = get_eks_cluster_name(convert_tags_to_dict(instance.tags))
                skipped.append({"id": instance.id, "reason": f"EKS ({cluster or 'unknown'})"})
                continue

            if should_terminate(instance, molecule_re, molecule_max_age_s):
                request_tags: dict[str, str] | None = None
                if "iit-billing-tag" not in convert_tags_to_dict(instance.tags):
                    request_tags = spot_request_tags(instance, region, ec2_client)
                    if request_tags is None:
                        spot_request_errors += 1
                        skipped.append({"id": instance.id, "reason": "spot request tags undeterminable"})
                        continue
                    if not should_terminate(instance, molecule_re, molecule_max_age_s, request_tags):
                        logger.info(f"{instance.id} carries its billing tag on its spot request, skip")
                        skipped.append({"id": instance.id, "reason": "spot request billing tag"})
                        continue
                # TOCTOU guard: a valid billing tag may have been added since the region scan. Re-read
                # the instance before the first change, the spot request cancel included.
                instance.reload()
                if not should_terminate(instance, molecule_re, molecule_max_age_s, request_tags):
                    logger.info(f"{instance.id} acquired a valid billing tag since scan, skip")
                    skipped.append({"id": instance.id, "reason": "billing tag added since scan"})
                    continue
                # A persistent spot request relaunches the moment its instance dies, so cancel it first.
                cancelled_request, spot_error = cancel_persistent_spot_request(instance, region, dry_run, ec2_client)
                if spot_error:
                    spot_request_errors += 1
                info: TerminatedInfo = {
                    "InstanceId": instance.id,
                    "SSHKeyName": instance.key_name,
                    "NameTag": get_name_tag(instance),
                    "AvailabilityZone": instance.placement["AvailabilityZone"],
                    "Region": region,
                    "CancelledSpotRequest": cancelled_request,
                    "SpotRequestError": spot_error,
                }
                if dry_run:
                    # Report it in `terminated` (the action list), same convention as the
                    # volume reaper's `deleted`; the dry_run flag tells the caller nothing
                    # was actually executed. Do NOT also list it in `skipped`.
                    logger.info(f"DRY_RUN: would terminate {instance.id} (Name: {info['NameTag']})")
                    terminated.append(info)
                else:
                    try:
                        instance.terminate()
                        terminated.append(info)
                        logger.info(f"Terminated {instance.id} in {region}")
                    except ClientError as e:
                        logger.error(f"Failed to terminate {instance.id}: {e}")
                        reason = f"Error: {e}"
                        if spot_error:
                            reason += f" (spot request error: {spot_error})"
                        skipped.append({"id": instance.id, "reason": reason})
        except Exception as e:  # noqa: BLE001 - one bad instance must not abort the region
            logger.error(f"Error processing {instance.id} in {region}: {e}")
            continue

    if skipped:
        logger.info(f"Skipped {len(skipped)} in {region}")
    return terminated, skipped, spot_request_errors


def lambda_handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    dry_run = _dry_run()
    eks_skip_pattern = _eks_skip_pattern()
    molecule_re = _molecule_re()
    molecule_max_age_s = _molecule_max_age_seconds()
    clusters_to_delete: dict[str, set[str]] = {}

    all_terminated: list[TerminatedInfo] = []
    all_skipped: list[SkippedInfo] = []
    deleted_clusters: list[str] = []
    spot_request_errors = 0

    for region in _regions():
        try:
            term, skip, spot_errors = process_region(
                region, dry_run, eks_skip_pattern, clusters_to_delete,
                molecule_re, molecule_max_age_s,
            )
            all_terminated.extend(term)
            all_skipped.extend(skip)
            spot_request_errors += spot_errors
        except Exception as e:  # noqa: BLE001
            logger.error(f"Region {region} error: {e}")
            continue

    for region, clusters in clusters_to_delete.items():
        for name in clusters:
            try:
                if delete_eks_stack(name, region, dry_run):
                    deleted_clusters.append(f"{name} ({region})")
            except Exception as e:  # noqa: BLE001
                logger.error(f"Cluster delete {name} in {region}: {e}")

    logger.info(
        f"Summary: {len(all_terminated)} terminated, {len(deleted_clusters)} EKS stacks, "
        f"{len(all_skipped)} skipped, {spot_request_errors} spot request errors (DRY_RUN={dry_run})"
    )
    return {
        "terminated": all_terminated,
        "deleted_clusters": deleted_clusters,
        "skipped": all_skipped,
        "spot_request_errors": spot_request_errors,
        "dry_run": dry_run,
    }
