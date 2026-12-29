# Owner: platform
# GitHub Actions OIDC role for this repo's security-review.yml workflow. The
# workflow asks Claude on Bedrock to look for security problems in the diff of
# a pull request, without an Anthropic API key.
#
# Trust boundary:
#   - The workflow runs on the pull_request event, so the sub claim is
#     `repo:percona/percona-cd-platform:pull_request`. Its job_workflow_ref
#     carries the per-PR merge ref, so the trust cannot bind the workflow file.
#   - GitHub gives no OIDC token to a pull_request run from a fork, so only
#     pull requests from branches of this repo (write access) can assume it.
#
# Leaked-token blast radius (STS session up to 1h): invoke Anthropic models on
# Bedrock through the US inference profiles in us-east-1. No other AWS API.

module "gha_security_review" {
  source = "./modules/github-oidc-role"

  name             = "gha-security-review"
  role_name_prefix = "${local.cluster_name}-"
  description      = "Assumed by the security-review.yml workflow of percona/percona-cd-platform via OIDC on pull_request, to review pull requests with Claude Code on Bedrock."

  subject_claims = [
    "repo:percona/percona-cd-platform:pull_request",
  ]

  # The same Bedrock-only permissions as the example workflow role.
  permissions_policy_json = data.aws_iam_policy_document.gha_claude_bedrock_example_perms.json

  tags = local.tags
}

# role-to-assume for security-review.yml, stored as the repository secret
# SECURITY_REVIEW_ROLE_ARN.
output "gha_security_review_role_arn" {
  description = "role-to-assume for the security-review.yml workflow in this repo."
  value       = module.gha_security_review.role_arn
}
