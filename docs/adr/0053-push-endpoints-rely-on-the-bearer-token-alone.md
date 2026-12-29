# 0053 - Push endpoints rely on the bearer token alone

**Status:** Accepted
**Amends:** [ADR 0013](0013-push-from-masters-with-nginx-bearer.md) (the load balancer address allowlist of B2 is dropped, the shared token stays)
**Related:** [ADR 0052](0052-waf-on-the-jenkins-masters-load-balancer.md) (request filtering on a shared load balancer)

## Context

- ADR 0013 B2 puts two layers in front of the push endpoints for metrics, logs and traces: a bearer token that NGINX checks, and an address allowlist on the load balancer. It keeps one shared token because the allowlist bounds a leak.
- The allowlist never went live. `ingress.inboundCidrs` of the alloy-gateway chart is empty.
- The `inbound-cidrs` annotation applies to a whole listen port of an Ingress group. The three push Ingresses share port 443 of the `jenkins-cd` group with Grafana, ArgoCD, Authentik, Headlamp and the Jenkins MCP gateway. An allowlist would cut off every one of them for all other addresses.
- Eight of the nine EC2 masters have no fixed public address. The address changes when the instance is replaced, so a list of master addresses goes stale.
- The token can only write. The gateway runs receivers and has no query path.
- The in-cluster controller ps3 writes to the distributors inside the cluster and does not use the push endpoints.

## Decision

- The bearer token is the only gate of the push endpoints. The address allowlist of ADR 0013 B2 is dropped.
- The EC2 masters keep one shared token.
- `inbound-cidrs` is never set on a push Ingress.

## Consequences

- The push endpoints answer any address. A request without the token gets a 401.
- A holder of a leaked token can write false metrics, logs and traces under any master name until the token changes. The holder cannot read data.
- A leak is closed by one secret update, a restart of the gateway and a restart of Alloy on each EC2 master, which reads the token at start.
- One token per sender becomes worth its cost when something outside the Jenkins masters starts to push.
- A second gate, if one is needed, filters by source address on the push hosts only, for example with a web ACL rule.
