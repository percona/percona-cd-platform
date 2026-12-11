# Owner: cloud
# GitHub Actions OIDC role for the `AI review` workflow (ai-review.yml) in
# percona/percona-server-mongodb-operator. Adding the ai-review label to a pull
# request runs Claude Code on Bedrock to review it, without an Anthropic API key.
#
# Trust boundary:
#   - The workflow runs on the pull_request event, so the sub claim is
#     `repo:percona/percona-server-mongodb-operator:pull_request`. Its
#     job_workflow_ref carries the per-PR merge ref, so the trust cannot bind
#     the workflow file.
#   - GitHub gives no OIDC token to a pull_request run from a fork, so only
#     pull requests from branches of the repo (write access) can assume it.
#
# Leaked-token blast radius (STS session up to 1h): invoke Anthropic models on
# Bedrock through the US inference profiles in us-east-1. No other AWS API.

module "gha_psmdb_operator_ai_review" {
  source = "./modules/github-oidc-role"

  name             = "gha-psmdb-operator-ai-review"
  role_name_prefix = "${local.cluster_name}-"
  description      = "Assumed by the ai-review.yml workflow of percona/percona-server-mongodb-operator via OIDC on pull_request, to review pull requests with Claude Code on Bedrock (K8SPSMDB-1908)."

  subject_claims = [
    "repo:percona/percona-server-mongodb-operator:pull_request",
  ]

  # The same Bedrock-only permissions as the example workflow role.
  permissions_policy_json = data.aws_iam_policy_document.gha_claude_bedrock_example_perms.json

  tags = local.tags
}

# role-to-assume for ai-review.yml. Role ARNs are not secrets.
output "gha_psmdb_operator_ai_review_role_arn" {
  description = "role-to-assume for the ai-review.yml workflow in percona/percona-server-mongodb-operator."
  value       = module.gha_psmdb_operator_ai_review.role_arn
}
