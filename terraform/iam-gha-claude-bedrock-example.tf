# Owner: platform
# GitHub Actions OIDC role for the public example repo
# `nogueiraanderson/claude-bedrock-github-actions`. Its `inference.yml`
# workflow calls Claude on Bedrock twice, once with boto3 and once with
# Claude Code, as a reference for teams that want an LLM step in GitHub
# Actions without an Anthropic API key.
#
# Public-repo trust boundary:
#   - require_workflow_ref binds the role to one workflow file on main. A run
#     from another branch, another workflow file, or a fork does not match.
#   - The workflow runs on workflow_dispatch only, so only users with write
#     access to the repo can start a run.
#
# Leaked-token blast radius (STS session up to 1h): invoke Anthropic models
# on Bedrock through the US inference profiles in us-east-1. No other AWS API.

data "aws_iam_policy_document" "gha_claude_bedrock_example_perms" {
  # A US cross-region inference profile routes each call to the foundation
  # model in one of several US regions, so the model ARN keeps `us-*`.
  statement {
    sid    = "InvokeAnthropicModelsViaUsProfiles"
    effect = "Allow"
    actions = [
      "bedrock:InvokeModel",
      "bedrock:InvokeModelWithResponseStream",
    ]
    resources = [
      "arn:aws:bedrock:us-*::foundation-model/anthropic.*",
      "arn:aws:bedrock:us-east-1:${data.aws_caller_identity.current.account_id}:inference-profile/us.anthropic.*",
    ]
  }

  # The same inference profile reads that the Bedrock-enabled Jenkins
  # workers have.
  statement {
    sid    = "ReadInferenceProfiles"
    effect = "Allow"
    actions = [
      "bedrock:GetInferenceProfile",
      "bedrock:ListInferenceProfiles",
    ]
    resources = ["*"]
  }
}

module "gha_claude_bedrock_example" {
  source = "./modules/github-oidc-role"

  name             = "gha-claude-bedrock-example"
  role_name_prefix = "${local.cluster_name}-"
  description      = "Assumed by the inference.yml workflow on main of the public nogueiraanderson/claude-bedrock-github-actions repo via OIDC, to call Claude on Bedrock with boto3 and Claude Code."

  # The repo uses GitHub's immutable subject, which carries the owner and
  # repo IDs, so a renamed or re-created repo with the same name does not match.
  subject_claims = [
    "repo:nogueiraanderson@212360398/claude-bedrock-github-actions@1478211954:ref:refs/heads/main",
  ]
  workflow_refs = [
    "nogueiraanderson/claude-bedrock-github-actions/.github/workflows/inference.yml@refs/heads/main",
  ]
  require_workflow_ref = true

  permissions_policy_json = data.aws_iam_policy_document.gha_claude_bedrock_example_perms.json

  tags = local.tags
}

# role-to-assume for the example workflow, stored there as the AWS_ROLE_ARN
# secret. Role ARNs are not secrets.
output "gha_claude_bedrock_example_role_arn" {
  description = "role-to-assume for the inference.yml workflow in nogueiraanderson/claude-bedrock-github-actions."
  value       = module.gha_claude_bedrock_example.role_arn
}
