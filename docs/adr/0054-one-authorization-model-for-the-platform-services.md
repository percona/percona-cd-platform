# 0054 - One authorization model for the platform services

**Status:** Accepted
**Related:** [ADR 0012](0012-authentik-saml-oidc-bridge.md) (sign-in through Authentik), [ADR 0022](0022-headlamp-web-kubernetes-ui.md) (Headlamp uses the user's own rights), [ADR 0036](0036-operator-allowlists-in-ssm-and-dynamic-sso-access-entry.md) (AWS admins of the cluster)

## Context

- Grafana, ArgoCD, Headlamp and the Jenkins MCP gateway sign users in through Authentik, which trusts the company directory. The Jenkins masters use GitHub sign-in and GitHub teams.
- Each service had its own words for rights and its own way to add a person. No document covered all of them.

## Decision

Three tiers. This repo maps groups to tiers, not single people. A service account may hold its own narrow grant.

| Tier | Means | Authentik services | Jenkins masters |
|---|---|---|---|
| read | See state and logs | `percona` | No read-only entry, every team can also build |
| operate | Run builds, on some masters also manage jobs | `jenkins-mcp-writers` | GitHub product teams, on cloud and rel the whole `percona` org |
| admin | Change configuration and access | `grafana_cd_admins` | `percona*build-engineers`, `percona*iit` |

- **Membership.** `percona` and `grafana_cd_admins` come from the directory. `jenkins-mcp-writers` is kept by hand in Authentik as the one exception. Its name is reserved, so the directory cannot grant it by accident.
- **One admin group.** `grafana_cd_admins` is admin of Grafana, ArgoCD and, through Headlamp, the cluster. The name is historic. It is split only when the three groups of people differ.
- **Open reads.** Staff may read dashboards, logs, build output and artifacts. On the gateway, job configuration, agent configuration and pipeline scripts can hold secrets and need `jenkins-mcp-writers`.
- **Grant.** Admin is an IT request. Operate is a request in `#opensource-jenkins`. A Jenkins team right is a pull request here, and team membership is managed in GitHub.
- **Revoke.** Remove the person from the group. The directory groups change at the person's next sign-in. For an urgent case also deactivate the user in Authentik and delete the user's sessions and tokens.
- **Review.** Platform admins read the members of the admin and operate groups once a year and record the result in a ticket.
- **Backend identity.** A service acts with the user's own rights where it can. A shared identity gets only the rights its tools use. The gateway tools that edit jobs stay without backend rights.

## True today

- The tier table, the reserved names, the group source and the gate on configuration reads.
- ArgoCD gives nothing to a user without a group. Grafana refuses the sign-in. Headlamp shows nothing.
- Headlamp has no cluster rights of its own. Grafana reads ConfigMaps and Secrets in its own namespace only. The gateway cannot create or configure jobs, and it refuses build calls to a master it could not check.

## Not yet true

- The gateway lets any signed-in user read, also without `percona`.
- The gateway's Jenkins user holds agent and workspace rights that its tools may not need.
- The daily job for old gateway sessions only reports. It does not delete.
- The masters cloud, pmm, ps80 and ps3 name single GitHub users. The yearly review is new.

## Consequences

- A new service picks its groups from the table. A new group needs a reason in its pull request. Each open point above is a separate small change.
