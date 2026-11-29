# Backend mTLS: envoy-internal → sardior

> Status: completed 2026-11-29
> Related: [sardior-coding-models-plan.md](./sardior-coding-models-plan.md), [ollama.md](./ollama.md)

## Goal

Encrypt and authenticate the gateway → sardior hop for every service proxied from envoy-internal:

| Route (envoy-internal) | sardior service    | Plaintext port (old) | mTLS port (new) |
| ---------------------- | ------------------ | -------------------: | --------------: |
| `ollama.<domain>`      | Ollama (nginx)     |                11435 |           11445 |
| `whisper.<domain>`     | STT (nginx)        |                11436 |           11446 |
| `llama.<domain>`       | llama-swap (nginx) |                11437 |           11447 |
| `dnd.<domain>` `/api`  | DND game backend   |                 8765 |           18765 |
| `dnd.<domain>` (other) | DND game frontend  |                 5173 |           15173 |

Clients already reach these routes over HTTPS with the wildcard certificate. Today the hop from the node IP to sardior is plain HTTP, and any LAN host can reach these ports directly (the llama port is the exception; it is already firewalled).

## Design

### Envoy side: Envoy Gateway `Backend` with a per-backend client certificate

- Each route's `backendRefs` points at a `gateway.envoyproxy.io/v1alpha1` `Backend` (IP endpoint, TLS) instead of the `Service` + `EndpointSlice`.
- The client certificate is set per `Backend`, not in `EnvoyProxy.backendTLS`. envoy-external and envoy-internal share one `EnvoyProxy`, so a gateway-wide certificate would also let a public route authenticate to sardior.
- This needs `config.envoyGateway.extensionApis.enableBackend: true` in the envoy-gateway HelmRelease. Envoy Gateway leaves it off by default because route authors can point a `Backend` at any IP. This cluster has a single admin.

### PKI: two private CAs, and only public certificates cross between them

| CA                       | Lives in                                                  | Issues                                                                                                                    | Trusted by                                                                                  |
| ------------------------ | --------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| `sardior-mtls-client-ca` | cert-manager (`cert-manager` ns, ClusterIssuer), 10y      | `default/envoy-sardior-client-tls` (90d, renews automatically)                                                            | nginx `ssl_client_certificate` (public cert in `ansible/playbooks/files/`)                  |
| `sardior-server-ca`      | sardior `/etc/nginx/mtls`, key never leaves the host, 10y | nginx server certificate, SAN `sardior.internal` + `192.168.5.70`, 1y; Ansible re-issues it when less than 60 days remain | `Backend.tls.caCertificateRefs` (ConfigMap `default/sardior-server-ca`, public cert in git) |

- Neither CA's private key leaves its system. Renewing a leaf certificate needs no git change.
- nginx: `ssl_protocols TLSv1.3`, `ssl_verify_client on`, `ssl_verify_depth 1`. The bearer keys stay in place as a second layer.
- Expiry:
    - cert-manager's existing alerts cover the client certificate.
    - A daily timer on sardior writes the server certificate's expiry to node-exporter's textfile collector. `SardiorServerCertExpiring` fires when fewer than 30 days remain.

### Firewall

The mTLS ports join the nftables node-only set. Once the cutover is done, the plaintext listeners are removed.

## Rollout

1. [x] Cluster: enable the `Backend` API. Add the client CA (`Issuer` + `Certificate` + `ClusterIssuer`) and the `default/sardior-mtls` app (client `Certificate`).
2. [x] Export the client CA's public certificate to `ansible/playbooks/files/sardior-mtls-client-ca.crt`.
3. [x] Ansible (`--tags mtls,nginx,llama,firewall,monitoring`): build the server CA and certificate, add a TLS listener next to each plaintext one, firewall the new ports, and add the expiry metric.
4. [x] Export sardior's CA public certificate to the `sardior-server-ca` ConfigMap source in git.
5. [x] Cluster: switch the four routes to `Backend`s and delete the `Service` + `EndpointSlice` objects. Verify each hostname end to end.
6. [x] Ansible: `ms_s1_backend_plaintext: false` removes the plaintext listeners. The firewall drops the old ports.
7. [x] Move this doc to `docs/completed/`.

## Results (2026-11-29)

- All four hostnames work end to end through the `Backend`s: Ollama generate, STT `/health`, llama (401 without a key, 200 with one, SSE streaming), and the DND frontend and `/api`.
- On sardior, Envoy's upstream connections arrive only on the TLS ports, from node IPs.
- Without a client certificate, every TLS port returns 400. TLS 1.2 handshakes and wrong-name verification fail.
- From the LAN, every old and new service port is refused. Prometheus targets: 7/7 up.
- `sardior_tls_cert_not_after_seconds`: server 364 days, both CAs about 3,650 days. Alerts `SardiorServerCertExpiring` (under 30 days) and `SardiorCertExpiryMetricAbsent`.
- Every nginx restart handler now runs `nginx -t` first.

### Rotating a CA (planned, roughly 2036)

- **Client CA (cluster):** add the new CA to `playbooks/files/sardior-mtls-client-ca.crt` alongside the old one and run `--tags mtls`. Rotate the cert-manager CA, then drop the old CA from the file.
- **Server CA (sardior):** issue the new CA, put both CAs in `sardior-server-ca.crt`, and let Flux apply it. Then switch nginx's leaf certificate, and finally drop the old CA.

## Rollback

- During steps 1–5, revert the route commit. The plaintext listeners are still up.
- After step 6, set `ms_s1_backend_plaintext: true` and run the playbook, then revert the route commit.
