# 0052 - AWS WAF on the Jenkins masters load balancer, count mode first

**Status:** Accepted
**Related:** [ADR 0019](0019-shared-alb-ssl-termination-for-jenkins-masters.md) (the load balancer in front of the masters)

## Context

- The `jenkins-masters` load balancer is open to the internet. It had no request filter and no rate limit.
- Its access logs show long bursts of requests that carry a Basic login and get a 401. Nothing slows such a burst down.
- A rule set that blocks from the first day is a risk here. The AWS common rule set refuses a request body over 8 KB and inspects bodies for script content, and a Jenkins job save or a plugin upload is both. A rate limit can also hit an API client that sends many requests from one address.

## Decision

- One regional web ACL with the default action allow (`terraform/waf-jenkins-masters.tf`).
- Three AWS managed rule groups: the IP reputation list, the known bad inputs rule set and the common rule set.
- One rate rule per source address on requests that carry a Basic login, 100 requests in 5 minutes. A browser session uses a cookie after the GitHub sign-in, so the rule sees API clients only.
- Every rule starts in count mode. A counted request passes, and the rule records that it matched.
- The samples and logs of the ACL show `REDACTED` for the headers and query arguments that sign a user in.
- OpenTofu creates the ACL. The AWS Load Balancer Controller attaches it through the `wafv2-acl-name` annotation of the jenkins-ingress chart, so the controller stays the only owner of the load balancer settings.

## Rollout

A rule moves from count to block in these steps:

1. Let the rule count for at least 3 working days.
2. Read its `CountedRequests` metric and its sampled requests in the WAF console.
3. If a counted request is wanted traffic, exclude it first. Keep that one rule of a managed group in count, or raise the rate limit.
4. Change the rule from count to block in a change of its own.

## Consequences

- At 19 million requests a month the ACL costs about 20 USD a month: 5 for the ACL, 4 for the rules and 0.60 per million requests.
- Count mode stops nothing. Until a rule blocks, the ACL only measures.
- The rate limit is public in this repo. A client that stays under it is slowed to a rate at which guessing a login is not practical.
- The `jenkins-cd` load balancer is not covered. The same ACL can be attached there after its own count period.
