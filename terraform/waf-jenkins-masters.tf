# Owner: platform
#
# AWS WAF web ACL for the `jenkins-masters` load balancer (docs/adr/0052).
#
# The load balancer belongs to the AWS Load Balancer Controller, which
# attaches this ACL by name through the `wafv2-acl-name` annotation of the
# jenkins-ingress chart. This file only creates the ACL.
#
# Every rule counts and none blocks. A rule moves to block in its own
# change, after its counted requests were read (docs/adr/0052).

locals {
  waf_jenkins_masters_name = "${local.cluster_name}-jenkins-masters"

  # AWS managed rule groups in evaluation order. None has a subscription fee.
  waf_jenkins_masters_managed_groups = [
    "AWSManagedRulesAmazonIpReputationList",
    "AWSManagedRulesKnownBadInputsRuleSet",
    "AWSManagedRulesCommonRuleSet",
  ]
}

resource "aws_wafv2_web_acl" "jenkins_masters" {
  name        = local.waf_jenkins_masters_name
  description = "Request filter for the jenkins-masters load balancer. Every rule counts."
  scope       = "REGIONAL"

  default_action {
    allow {}
  }

  # AWS keeps samples of matched requests with all their headers. These values
  # sign a user in, so the samples and any log show REDACTED instead. The rules
  # still see the real values.
  data_protection_config {
    data_protection {
      action = "SUBSTITUTION"
      field {
        field_type = "SINGLE_HEADER"
        field_keys = ["authorization", "cookie", "jenkins-crumb"]
      }
    }
    data_protection {
      action = "SUBSTITUTION"
      field {
        field_type = "SINGLE_QUERY_ARGUMENT"
        field_keys = ["code", "token"]
      }
    }
  }

  dynamic "rule" {
    for_each = local.waf_jenkins_masters_managed_groups

    content {
      name     = rule.value
      priority = rule.key

      override_action {
        count {}
      }

      statement {
        managed_rule_group_statement {
          vendor_name = "AWS"
          name        = rule.value
        }
      }

      visibility_config {
        cloudwatch_metrics_enabled = true
        metric_name                = rule.value
        sampled_requests_enabled   = true
      }
    }
  }

  # Requests that carry a Basic login, per source address. A browser session
  # uses a cookie after the GitHub sign-in, so this rule sees API clients only.
  rule {
    name     = "basic-login-rate"
    priority = 10

    action {
      count {}
    }

    statement {
      rate_based_statement {
        limit                 = 100
        evaluation_window_sec = 300
        aggregate_key_type    = "IP"

        scope_down_statement {
          byte_match_statement {
            search_string         = "basic "
            positional_constraint = "STARTS_WITH"

            field_to_match {
              single_header {
                name = "authorization"
              }
            }

            text_transformation {
              priority = 0
              type     = "LOWERCASE"
            }
          }
        }
      }
    }

    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "basic-login-rate"
      sampled_requests_enabled   = true
    }
  }

  visibility_config {
    cloudwatch_metrics_enabled = true
    metric_name                = local.waf_jenkins_masters_name
    sampled_requests_enabled   = true
  }
}

output "waf_jenkins_masters_acl_name" {
  description = "Name of the web ACL, the value of the wafv2-acl-name annotation."
  value       = aws_wafv2_web_acl.jenkins_masters.name
}
