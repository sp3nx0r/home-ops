# HolmesGPT on sardior models

> Status: manifests written 2026-11-29; awaiting PR and deploy.

Run [HolmesGPT](https://github.com/HolmesGPT/holmesgpt) in-cluster as a read-only investigator. It looks into Alertmanager alerts and runs scheduled health checks through the HolmesGPT operator. It uses the local `qwen3.6-35b-a3b` model on sardior, so it spends no cloud tokens. Findings go to Discord, and proposed fixes go to GitHub issues or draft PRs.

## Decisions

| Topic             | Choice                                                                                                                                                                                     |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Mode              | In-cluster only, `robusta/holmes` chart `0.48.0` (Helm repo, not OCI). No Robusta platform.                                                                                                |
| Operator          | `operator.enabled: true`. Installs the `HealthCheck`, `ScheduledHealthCheck` and `TriggeredHealthCheck` CRDs (`holmesgpt.dev/v1alpha1`, alpha).                                            |
| Model             | `openai/qwen3.6-35b-a3b` at `http://192.168.5.70:11437/v1` with the existing sardior API key. Fast (84 tok/s) and 6 slots, so it doesn't starve coding sessions.                           |
| Alert trigger     | `alert-to-zeroclaw` is renamed to **`alert-to-llm`** and rebuilt: Alertmanager webhook → Holmes `/api/chat` → Discord.                                                                     |
| Output            | Discord, via `alert-to-llm` (Holmes has no Discord destination). Operator checks use the `webhook` destination pointed at `alert-to-llm`.                                                  |
| Kubernetes access | Chart default ClusterRole (`k8sRBAC: false`): get/list/watch only, no Secrets. Verified with `helm template`.                                                                              |
| GitHub            | `mcpAddons.github` with a GitHub App installed only on `home-ops`: contents, issues and pull requests write. `config.tools` allowlist (no merge); the `main` ruleset blocks direct pushes. |
| B2 / TrueNAS      | Exporter metrics through Prometheus, NAS syslog through Loki, plus a read-only B2 API toolset. No TrueNAS API toolset yet (below).                                                         |
| `bash` toolset    | Disabled (the chart enables it by default).                                                                                                                                                |

## Architecture

```text
Alertmanager ──webhook──▶ alert-to-llm ──POST /api/chat──▶ holmes (API :5050)
                              │                                │ tools
holmes-operator ──HTTP──▶ holmes                               ├─ kube-apiserver (read-only SA)
   │ (Scheduled/Triggered HealthChecks)                        ├─ Thanos query, Loki gateway
   └──webhook destination──▶ alert-to-llm                      ├─ b2 toolset (api.backblazeb2.com)
                              └──▶ Discord webhook             ├─ github MCP addon (GitHub App)
                                                               └─▶ sardior llama-swap :11437
```

## Components

All in `o11y` beside Alertmanager.

### `o11y/holmesgpt/`

- `ks.yaml`: `dependsOn` kube-prometheus-stack and loki. Pulls in `cluster-secrets`.
- `app/helmrepository.yaml` + `helmrelease.yaml` (`chart.spec`, since the chart isn't published as OCI). Key values:
    - `modelList.qwen-fast: {model: openai/qwen3.6-35b-a3b, api_base: "{{ env.OPENAI_API_BASE }}", api_key: "{{ env.OPENAI_API_KEY }}", temperature: 0}`
    - `toolsets`: `kubernetes/core`, `kubernetes/logs`, `prometheus/metrics` (Thanos URL), `grafana/loki` (gateway URL), the custom `b2` toolset and a GET-only `alertmanager` http toolset (`/api/v2/alerts`, `/api/v2/silences`) enabled. Prometheus `ALERTS` ignores silences, so checks read unsilenced alerts from Alertmanager: silencing an alert tells Holmes it's acknowledged. `bash`, `internet` and `robusta` disabled.
    - `additionalEnvVars` from `holmesgpt-secret`: `OPENAI_API_KEY` and `B2_*`. No `HOLMES_API_KEY`: the operator (chart 0.48.0) can't send one and got 401 on every check, so the CNP is the only gate on `/api/*`. `OVERRIDE_MAX_CONTENT_SIZE`/`OVERRIDE_MAX_OUTPUT_TOKEN` match llama-swap's 128K context so Holmes compacts instead of overflowing.
    - `operator.enabled: true`, `operator.holmesApiTimeout: 900` (a real check takes ~5 min on qwen; on timeout the operator retries the whole check). `podSecurityContext`/`containerSecurityContext`: non-root, drop ALL.
    - `sitecustomize.py` (`holmesgpt-patches` ConfigMap on `PYTHONPATH`) sends health checks down Holmes's Gemini two-phase path. Holmes otherwise sends `tools` and a JSON-schema `response_format` in one request, llama.cpp constrains the first token to the schema, and qwen returns a verdict in ~3s without calling a tool. Check on each bump whether `holmes/checks/checks.py` still keys this on `_is_gemini_route` or has made it configurable.
    - `mcpAddons.github.enabled: true`, `auth.githubApp.secretName: holmesgpt-github-app`, `config.tools` allowlist: read tools plus `create_issue`, `add_issue_comment`, `create_branch`, `create_or_update_file`, `push_files` and `create_pull_request` (no merge, delete, fork, review or PR-state tools). `llmInstructions` names the repo and the PR steps: branch `holmes/<topic>` from `main`, commit there, draft PR, and writes only when the owner asks in chat.
- `app/secret.sops.yaml`, `app/github-app-secret.sops.yaml`.
- `app/b2-tool.yaml`: ConfigMap holding a stdlib-only Python script, mounted into Holmes. B2's native API needs `b2_authorize_account` before every call, which a static-auth `type: http` toolset can't do. It exposes `list_buckets`, `bucket_lifecycle` and `recent_file_versions` only.
- `app/ciliumnetworkpolicy.yaml`:
    - Ingress to holmes `:5050` only from `alert-to-llm`, `holmes-operator` and `holmes-discord`. Holmes runs without an API key, so the CNP is the protection for every endpoint.
    - Egress: kube-apiserver `:6443`, Thanos query, Alertmanager `:9093` (allowed in the kube-prometheus-stack `alertmanager` CNP too), Loki gateway, envoy-internal `:10443` (`llama.${SECRET_DOMAIN}`; sardior `:11437` only admits node IPs), the GitHub MCP pod, and `toFQDNs` for `api.backblazeb2.com`, `*.backblazeb2.com`, `api.github.com` and `github.com`. Needs `ndots: 1`.
- `checks/healthchecks.yaml` (own `holmesgpt-checks` Kustomization): `ScheduledHealthCheck`s. Daily checks run every 3.5h, offset 15m from the `*/30` sweep, so only one at a time hits the shared model. Prompts name metrics verified in Thanos. The later checks target failure modes from this repo's fix history:
    - `cluster-error-sweep` (every 30m): bad pods, Warning events, failing Flux resources, Loki error spikes, firing alerts.
    - `o11y-pipeline-health` (daily): down targets, missing jobs, stale exporters, Loki volume per source, ruler/rule failures, Thanos lag, Vector errors.
    - `edge-and-dns-health` (daily): certificates, external-dns, cloudflared, Gateway/HTTPRoute/SecurityPolicy status, 5xx, Gatus, LB IPs, CoreDNS.
    - `backup-health` (daily): Volsync last-sync age and mover/cache-scrub job hygiene, TrueNAS snapshot/replication tasks, B2 freshness.
    - `storage-health` (daily): TrueNAS pool health, vdev errors, scrubs, disk temperatures and alerts (exporter metrics; no SMART), iSCSI latency outliers, read-only remounts, PVC binding.
    - `resource-review` (daily): throttling, memory vs limit, OOMs, probe failures, over-provisioning, PVC fill forecasts, Loki error patterns.
    - `security-triage` (daily): context and verdicts for `category=security` alerts that already fired. Never opens GitHub issues.
    - `hubble-drop-review` (daily): Hubble drops classified as noise, policy gap or suspicious against a 7-day baseline.
    - `gitops-drift` (weekly): Flux retries/rollbacks, version skew, tuppr, undigested images, stale failing Renovate PRs.
    - `policy-coverage` (weekly): pods no CNP selects, broad egress, new host/LAN exposure, Kyverno and Kubescape findings.
    - `customClusterRoleRules` adds read-only access to the Cilium, cert-manager, external-dns, Envoy Gateway, Volsync, Kyverno, Kubescape and tuppr CRDs these checks read.
    - One `TriggeredHealthCheck` (`o11y-rollouts`) on Deployment rollouts in `o11y`. It watches only its own namespace, and Flux's `targetNamespace` pins it to `o11y`. To cover another namespace, ship a check from that namespace's app.

### `o11y/alert-to-llm/` (rename of `alert-to-zeroclaw`)

The old directory has only a stray `ocirepository.yaml` (the app was removed in `e63ef088`). Rebuild it as an app-template app running a stdlib Python adapter from a ConfigMap, the same pattern as the old adapter:

- `POST /alert` (Alertmanager): drop resolved alerts and dedupe by fingerprint (TTL 1h). Build a prompt from the labels and annotations, include `runbook_url` when one is set, then call `/api/chat` (`model: qwen-fast`, `X-API-Key`). Post the `analysis` to Discord, truncated to fit Discord's limits, with a link to the alert.
- `POST /healthcheck` (operator webhook destination): format the failed-check payload for Discord. The payload schema is undocumented. Log the raw body on the first run and tighten the formatter after that.
- A single worker queue, so at most 2 investigations run at once against sardior. `/api/chat` timeout 600s.
- Alertmanager gets an `alert-to-llm` receiver (`webhook_configs`, `send_resolved: false`) as a `continue: true` route on `severity=~warning|critical`, so the normal Discord alert still fires first.
- CNP: ingress from Alertmanager, holmes-operator and the Holmes pod on `:8080` (Holmes, not the operator, sends check results to the webhook destination). Egress to holmes `:5050` and `discord.com`.

### `o11y/holmes-discord/` (chat in `#holmes`)

- Mention `@Holmes` in `#holmes` and the bot opens a thread from that message, asks `/api/chat` and replies there. Follow-ups in the thread need no mention and reuse Holmes's `conversation_history`.
- Holmes's `/api/chat` is stateless (its server-side conversation store is the Robusta platform), so the bot keeps thread state on a 1Gi `iscsi` PVC: one JSON file per thread with status, full history (including tool output), the last message handled and a `pending` list of questions in flight. `pending` is written before asking Holmes and cleared after the answer posts, so on every reconnect the bot retries in-flight questions and answers owner messages posted while it was down (threads and `#holmes` mentions).
- `stop`, `done`, `close`, `ack` or a ✅ reaction from the owner closes a thread: its state file is deleted immediately and the thread archived, so only open threads are kept. Plain messages in a closed thread are ignored; an @mention there starts it over without context. Open threads close after 7 idle days. The PVC isn't backed up: losing it only drops context. Reactions need the `GUILD_MESSAGE_REACTIONS` intent (not privileged).
- Stdlib-only Python from a ConfigMap, like `alert-to-llm`: a minimal WebSocket client for the Discord gateway plus REST, so nothing is installed at runtime.
- Guardrails: answers only `DISCORD_OWNER_ID`, only in `DISCORD_CHANNEL_ID` and its own threads. One question at a time (shared model). Replies send `allowed_mentions: {parse: []}` so model output can't ping anyone. The prompt allows GitHub writes (issues, comments, draft PRs) only when the owner asks in the conversation. alert-to-llm may open one issue per alert, never branches or PRs.
- Outbound only: no public endpoint. CNP egress to Holmes `:5050`, `discord.com` and `*.discord.gg`. `/healthz` fails when gateway heartbeats stop, so the liveness probe restarts a wedged session. `Recreate` strategy: one gateway session per token.

## TrueNAS and B2 access

- **TrueNAS 25.10: no API toolset (dropped 2026-11-29).** The first version used a `type: http` toolset with a GET-only exact-path allowlist on `https://nas.${SECRET_DOMAIN}/api/v2.0/...`. Every call returned `403` with an empty body, even `/system/info`. The truenas-exporter's key (`prometheus` user, `truenas_readonly_administrators`) gets the same `403` on REST but works over the WebSocket API. In practice 25.10's REST API only serves full-admin keys, and REST is removed in 26.04 anyway. Full admin for an LLM agent is out. Until then Holmes uses truenas-exporter metrics (pool health, scrub, tasks, alerts, disk temperatures) and NAS syslog in Loki (`{host="themberchaud"}`).
    - **Follow-up: WebSocket path.** Holmes's `http` toolset can't speak WebSocket, so add a small read-only MCP server (or a sidecar exposing plain HTTP) that logs in over `wss://192.168.5.40/api/current` with `auth.login_with_api_key`, using a read-only-admin key, and exposes only allowlisted `*.query`/read methods: `system.info`, `alert.list`, `pool.query`, `pool.dataset.query`, `pool.snapshottask.query`, `disk.query`, `replication.query`, `sharing.nfs.query`, `iscsi.extent.query`, `iscsi.target.query`. Keep anything that returns credentials off the list (`cloudsync.*`, `iscsi.auth.*`, `api_key.*`, `keychaincredential.*`). SMART results aren't in the exporter's metrics (it skips `smart.test.results`), so that's the main gap this would close. Re-add the `192.168.5.40:443` egress rule to the holmes CNP with it.
- **B2**: a new application key with `listBuckets,listFiles,readBucketLifecycleRules` on the TrueNAS backup buckets only. Kept separate from the `backblaze-exporter` key so each can be revoked on its own.

## Operator prerequisites (you)

1. Create the GitHub App `home-ops-holmes`:
    - Permissions: contents read, issues write, pull requests write, metadata read.
    - Install it on `home-ops` only.
    - Record the app ID, the installation ID and the private key.
2. Create the B2 read-only key (scope above).
3. ~~Create the TrueNAS read-only API key.~~ Dropped with the TrueNAS toolset; the `holmes` NAS user and its key were deleted 2026-11-29.
4. [x] Discord `#holmes` channel webhook (in `alert-to-llm-secret`).
5. Discord bot for `holmes-discord`: create an application and bot in the Developer Portal, enable the **Message Content** privileged intent, and invite it with View Channel, Send Messages, Create Public Threads, Send Messages in Threads and Read Message History, limited to `#holmes`. Put the bot token, your user ID and the `#holmes` channel ID in `holmes-discord-secret` (`HOLMES_API_KEY` is already filled).

## Steps

0. [x] Remove `docs/kube-agent-deployment.md` (superseded by this plan).

1. [x] Rename `alert-to-zeroclaw` to `alert-to-llm`, and write the adapter, HelmRelease and CNP.
2. [x] Add `o11y/holmesgpt` (chart, secrets, toolsets, CNP) and register both apps in `o11y/kustomization.yaml`.
3. [x] Add the Alertmanager receiver and route.
4. [ ] Run `flux-local` and `kubeconform` locally, then open the PR.
5. [ ] After merge, validate:
    - `kubectl -n o11y port-forward svc/holmesgpt-holmes 5050:80` and `POST /api/chat` "which pods are not ready?". Confirm tool calls succeed and no Hubble drops.
    - Ask about the B2 bucket lifecycle, to confirm the toolset.
    - `kubectl get shc,hc -n o11y`. Rerun one with `kubectl annotate hc <name> holmesgpt.dev/rerun=true --overwrite` and confirm a Discord post.
    - Fire a test alert with `amtool alert add HolmesTest severity=warning` and confirm the Discord investigation.
    - Ask Holmes to open a test issue, to confirm the GitHub App writes as the bot.

## Guardrails (carried over from the retired kube-agent plan)

HolmesGPT replaces the unbuilt Hermes-based `kube-agent` design. Its threat model still applies.

- **The real risk is prompt injection, not container escape.** Alert text, pod logs and GitHub content are untrusted input. A kernel sandbox (gVisor) would need a Talos secureboot schematic rebuild and doesn't address this threat. Instead, rely on read-only RBAC, FQDN-scoped egress, short-lived App tokens and a human merge gate.
- **PR doctrine.** Put it in `alert-to-llm`'s `additional_system_prompt` and in the operator check queries:
    - PRs open as **draft**, and a human merges.
    - One issue per PR. Search existing issues and PRs before opening a new one.
    - Never target `main` directly.
    - Never touch `*.sops.yaml`.
    - Local qwen output is "propose, never trust".
- **GitHub App**: reuse the kube-agent design (`home-ops-agent[bot]`, installed on `home-ops` only, no webhook, ~1h installation tokens). Holmes's `github-app-mcp` mints the tokens, so the custom `gh-app-token` script is no longer needed. Add **Issues: write** for findings that aren't PRs.
- **Branch ruleset on `main`** is the hard backstop:
    - Require a PR + 1 approval and the `flux-local` check.
    - Block force-push and deletion.
    - Leave the bypass list **empty**, so the App can't merge its own PRs.
- **Observability**: Holmes and adapter stdout already ships to Loki through Vector. No OTel (there's no trace backend).

## Also from kube-agent

- **Metric triggers**: add a `PrometheusRule` beside `alert-to-llm` for container OOMKilled, `ImagePullBackOff`/`ErrImagePull` and a high restart rate, unless kube-prometheus-stack defaults already cover them. These flow through the same alert path.
- **Cluster error sweep**: a `ScheduledHealthCheck` every 30m that looks for bad pods, Warning events, failing Flux resources and error spikes in Loki, then cross-checks firing alerts. It replaces Hermes's cron sweep.
- Replace the commented `kube-agent` receiver stub in the kube-prometheus-stack HelmRelease with the `alert-to-llm` receiver.

## Implementation notes

- **The GitHub App has Contents write, so Holmes can open draft fix PRs.** The `main` ruleset (PR with 1 approval, no force-push or deletion, bypass only for the owner) means it can't push to `main` or get a PR merged on its own, and the tool allowlist has no merge tool. Prompt injection can still put a malicious branch or PR in front of you: review Holmes PRs like any outside contribution.
- **`k8sRBAC` must stay `false`.** Setting it `true` makes the chart disable `kubernetes/core` and `kubernetes/logs`.
- **The Thanos and Loki CNPs now admit `app: holmes`**, and Alertmanager's egress admits `alert-to-llm`.
- **Security detections (`category=security`) are not sent to Holmes**, because their labels carry attacker-controlled text.
- **The chart installs the CRDs** (`crds: CreateReplace`). Flux dry-runs a Kustomization as a whole, so the health checks live in a separate `holmesgpt-checks` Kustomization that depends on `holmesgpt`; in the same one, the missing CRDs block the HelmRelease forever.

## Risks

- **Operator is alpha.** CRD fields can change between chart versions, so read the changelogs before merging Renovate bumps.
- **Re-enable `HOLMES_API_KEY` when the operator supports it.** Dropped in #850 because the 0.48.0 operator sends no key (`holmes_operator/client/holmes_api_client.py` has no auth header; `config.py` reads no key env var). On each chart bump, check the operator for an API-key setting. When one exists, put `HOLMES_API_KEY` back in `holmesgpt-secret`, pass it to the operator, and confirm `/api/checks/execute` returns 200. alert-to-llm and holmes-discord still send their key.
- **Local patch on Holmes check execution.** `sitecustomize.py` hooks `holmes.checks.checks`; a rename or refactor upstream silently drops it (checks go back to ~3s with no tool calls). After each bump, confirm the Holmes log prints `sitecustomize: health checks use the two-phase path` and checks take minutes.
- **Small-model quality.** Investigations may be shallow or hallucinate tool output. Switching `alert-to-llm` to `qwen3.8-27b` for critical alerts is a one-line change.
- **Load on sardior.** An alert storm is capped by the adapter queue and fingerprint dedupe.
