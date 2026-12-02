# Owner: platform
#
# Daily reaper of EBS snapshots whose delete-after date has passed. A manual
# snapshot (a rollback point before a master change, a migration safety net)
# has no lifecycle of its own: DLM (ebs-snapshots.tf), AWS Backup (backup.tf)
# and the CSI reaper (snapshot-cleanup.tf) each age only their own class. The
# owner of a manual snapshot states its lifetime with a delete-after=YYYY-MM-DD
# tag, and this reaper deletes the snapshot once that date has passed.
# Selection is opt-in by that tag. The DeleteSnapshot grant repeats it as an
# IAM condition and also requires PerconaKeep to be absent, so even a handler
# bug cannot delete an untagged or a held snapshot. One function in us-east-1
# sweeps the regions listed in the handler. Tunables (schedule, dry_run,
# min_age_days) live in the "Cleanup Lambda parameters" section of locals.tf.

data "aws_iam_policy_document" "snapshot_expiry_cleanup" {
  statement {
    sid       = "DescribeSnapshotsAllRegions"
    effect    = "Allow"
    actions   = ["ec2:DescribeSnapshots"]
    resources = ["*"] # Describe* has no resource-level scoping.
  }

  statement {
    sid       = "DeleteExpiryTaggedSnapshots"
    effect    = "Allow"
    actions   = ["ec2:DeleteSnapshot"]
    resources = ["arn:aws:ec2:*::snapshot/*"] # snapshot ARNs carry no account id

    # The snapshot must carry the expiry tag...
    condition {
      test     = "Null"
      variable = "aws:ResourceTag/delete-after"
      values   = ["false"]
    }

    # ...and must not carry the permanent hold.
    condition {
      test     = "Null"
      variable = "aws:ResourceTag/PerconaKeep"
      values   = ["true"]
    }
  }
}

module "snapshot_expiry_cleanup_lambda" {
  source = "./modules/scheduled-lambda"

  name        = "snapshot-expiry-cleanup"
  name_prefix = "${local.cluster_name}-"
  description = "Daily reaper of EBS snapshots whose delete-after date has passed."

  source_dir          = "${path.module}/lambdas/snapshot-expiry-cleanup"
  handler             = "index.lambda_handler"
  runtime             = local.cleanup_lambda_runtime
  schedule_expression = local.snapshot_expiry_cleanup.schedule

  environment_variables = {
    DRY_RUN      = local.snapshot_expiry_cleanup.dry_run
    MIN_AGE_DAYS = local.snapshot_expiry_cleanup.min_age_days
  }

  permissions_policy_json = data.aws_iam_policy_document.snapshot_expiry_cleanup.json
  tags                    = local.tags
}

output "snapshot_expiry_cleanup_lambda_arn" {
  description = "ARN of the snapshot-expiry-cleanup Lambda."
  value       = module.snapshot_expiry_cleanup_lambda.function_arn
}
