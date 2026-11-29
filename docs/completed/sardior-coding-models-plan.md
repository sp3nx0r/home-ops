# Coding Models on sardior (llama-swap + llama.cpp)

> Host: sardior (MS-S1 MAX, Ryzen AI MAX+ 395 / Radeon 8060S, 128 GB unified, ~96 GiB GTT)
> Status: completed 2026-11-29 (deployed, validated, old Ollama coding models removed).
> Related: [ollama.md](./ollama.md), [ms-s1-provisioning-plan.md](./ms-s1-provisioning-plan.md)

## Goal

Hand simpler coding and engineering work to local models so it doesn't spend Anthropic tokens. Claude keeps the planning and the hard reasoning. sardior handles:

- **Explore / search / summarize**: reads a lot of input, so prompt-processing (pp) speed matters most.
- **Small scoped edits**: boilerplate, YAML and manifest tweaks, fixes from a precise spec.
- **Commit and PR text, docs**: short, single-shot jobs.
- **Tests and first-pass review**: test-and-fix loops, plus a pre-review before Claude reviews.

Expected load: 3–6 parallel agent sessions, driven from T3 Code.

## Starting point (2026-11-29)

| Ollama model on disk                    | Notes                                                                                    |
| --------------------------------------- | ---------------------------------------------------------------------------------------- |
| `qwen3-coder-next:latest` (80B-A3B, Q4) | 51 GB, text only, weak agent results in community tests; leaves little room for KV cache |
| `qwen3.8:latest` (27B dense, Q4)        | Best quality available, but ~20 tok/s generation and ~290 tok/s pp under Ollama          |
| `HammerAI/mn-mag-mell-r1:latest`        | DND game chat model (prototype); was missing from `vars.yml`                             |
| `nomic-embed-text:latest`               | DND game RAG embeddings; was missing from `vars.yml`                                     |

- `vars.yml` listed tags that weren't on the host (`qwen3-coder-next:30b`, `qwen3.8:28b`, `huihui_ai/Qwen3.8-abliterated`).
- The nginx and Ollama logs showed no inference requests in 14 days; all traffic was health and metrics polling.
- Ollama ran with `NUM_PARALLEL=8`, `CONTEXT_LENGTH=131072` and `KEEP_ALIVE=-1`. That reserves a large KV cache for any model it loads.

## Decisions

### Run two engines side by side

- **Ollama stays** for clients that use its native API: the DND game (`ollama_client.py`), Open WebUI (`OLLAMA_BASE_URL`) and SillyTavern. It now unloads models when idle (`keep_alive: 30m`) and uses `NUM_PARALLEL=2`, 32K context and a q8_0 KV cache, so it doesn't hold GPU memory the coding models need.
- **llama-swap + llama.cpp** serves the coding models. On Strix Halo, llama.cpp is faster than Ollama on the same weights, gives control over slots, context and KV quantization, and exposes both an OpenAI-compatible `/v1` and an Anthropic `/v1/messages` API.

### Use the prebuilt Vulkan backend

- We use llama.cpp's `ubuntu-vulkan-x64` release on Mesa RADV, which is already installed for whisper.cpp.
- Community benchmarks show ROCm about 6–20% faster at prompt processing and Vulkan faster at generation. One report found tool calls failing on a newer HIP build when requests overlapped.
- The prebuilt ROCm build targets ROCm 10, while the host has 7.1. Revisit ROCm only after measuring both backends on this box (see Follow-ups).

### Two models, both kept resident

| ID (what clients request) | GGUF                                                                | Role                                            | Slots × context | Sampling defaults              |
| ------------------------- | ------------------------------------------------------------------- | ----------------------------------------------- | --------------- | ------------------------------ |
| `qwen3.6-35b-a3b`         | `unsloth/Qwen3.6-35B-A3B-MTP-GGUF` UD-Q4_K_XL (22.9 GB)             | Parallel workhorse: explore, edits, commit text | 6 × 128K        | temp 0.6, top_p 0.95, top_k 20 |
| `qwen3.8-27b`             | `unsloth/Qwen3.8-27B-GGUF` UD-Q4_K_XL (17.7 GB) + MTP head (1.4 GB) | Quality lane: tests, first-pass review          | 2 × 128K        | temp 1.0, top_p 0.95, top_k 20 |

Why these two:

- **The 3B-active MoE is the only option that scales to 6 sessions.** Community numbers on this chip: about 1,000 tok/s pp at 32K depth, 60–80 tok/s generation per session, about 100 with MTP, and about 130–160 tok/s in total across 4–8 sessions. Total throughput drops sharply going from 8 to 9 sessions on recent builds, so we cap at 6.
- **The dense 27B is the strongest local coder, but too slow to fan out.** It's vendor-reported at 80.6% SWE-bench Verified and passed tool-call checks, but it generates only about 20–23 tok/s, so it gets two slots.
- **No official Qwen3.8 35B-A3B exists yet**, only community distills. Swap one in for Qwen3.6 if Qwen releases it.

What we ruled out:

- **Qwen3.8 Flash-Next** has the best local agent scores, but it fills 84–94 GB and runs one session at about 30 tok/s. Its license is also not Apache.
- **gpt-oss-120b** has weak tool calling in agent tests.
- **DeepSeek V4 Flash and MiniMax M2.7** only fit at 2-bit quantization, or not at all.
- **Qwen3-Coder-Next** is the current model; see Starting point.

### Memory budget (estimates; confirm from llama-server load logs)

| Item                                                           | GB                     |
| -------------------------------------------------------------- | ---------------------- |
| Qwen3.6-35B-A3B weights                                        | 22.9                   |
| Qwen3.6 KV, q8_0, 786K tokens (hybrid attention, ~10 KB/token) | ~8                     |
| Qwen3.8-27B weights + MTP head                                 | 19.0                   |
| Qwen3.8 KV, q8_0, 262K tokens (~32 KB/token)                   | ~8.5                   |
| Compute buffers (ubatch 1024, two servers)                     | ~4                     |
| **Coding total (always resident)**                             | **~62**                |
| Ollama mag-mell when loaded (7.5 + KV at 2 × 32K, q8_0)        | ~11                    |
| whisper.cpp large-v3-turbo (Vulkan)                            | ~2                     |
| **Peak**                                                       | **~75** of ~89 GiB GTT |

If load logs show KV usage well above these estimates, reduce `--ctx-size` before reducing `--parallel`.

## Architecture

```
Workstation (T3 Code → OpenCode / Claude Code)
    │  HTTPS https://llama.<domain> (envoy-internal wildcard cert), Bearer token or x-api-key
    ▼
envoy-internal ── HTTPRoute llama-proxy ── Backend (mTLS, client cert) → 192.168.5.70:11447
    ▼
sardior 192.168.5.70
├── nginx :11447 ──→ llama-swap 127.0.0.1:8090 ──┬→ llama-server qwen3.6-35b-a3b (6 slots, MTP)
│                                                 └→ llama-server qwen3.8-27b   (2 slots, MTP)
├── nginx :8002  ──→ /metrics, /upstream/<model>/metrics (nginx adds the key; firewalled to the nodes)
├── nginx :11435 ──→ ollama 127.0.0.1:11434 (mag-mell, nomic-embed-text; unloads after 30m)
└── nginx :11436 ──→ whisper.cpp
```

- The API key is `llama_swap_api_key` (currently the same value as `vault_ollama_api_key`). nginx, llama-swap and each llama-server all require it, as `Authorization: Bearer` (OpenAI clients) or `x-api-key` (Anthropic clients).
- Clients use `https://llama.<domain>` (HTTPRoute `default/llama-proxy` on envoy-internal). Unlike `ollama-proxy`, the route doesn't add the key; clients send their own. A route-level `BackendTrafficPolicy` turns off compression (it would buffer SSE streams), sets no request timeout, and raises the stream idle timeout to 30 minutes for long prompt processing.
- nginx on `:11447` requires envoy-internal's client certificate (mTLS, [sardior-backend-mtls-plan.md](./sardior-backend-mtls-plan.md)), and nftables lets only the cluster nodes reach it.
- `:11437` forwards only the inference endpoints (`/v1/chat/completions`, `/v1/completions`, `/v1/responses`, `/v1/messages`, `/v1/messages/count_tokens`, `/v1/models`). For llama-swap's UI and admin API, use an SSH tunnel: `ssh -L 8090:127.0.0.1:8090 ubuntu@192.168.5.70`.
- Prometheus scrapes job `sardior-llama` on `:8002`: llama-swap's system and GPU metrics plus each `llama-server`'s `--metrics` (including MTP acceptance counters). Alert `LlamaModelDown` fires after 5 minutes of `up == 0`.
- Renovate tracks `llama_cpp_version` by build number (`bNNNNN`, with a 3-day minimum age) and `llama_swap_version`. GGUFs are pinned by repo revision and sha256, and get updated by hand.

## Rollout

1. [x] Merge the PR so Flux picks up the scrape job, CNP and alert. The ansible change is applied by hand.
2. [x] `just ansible ms-s1 --tags llama,nginx`. This downloads about 43 GB of GGUFs (verified by sha256), installs llama.cpp `b12845` and llama-swap `v277`, then starts and preloads both models. The play fails if either model isn't healthy within 10 minutes.
3. [x] `just ansible ms-s1 --tags ollama,models` to apply the Ollama memory settings and pull the two tracked models.
4. [x] Check the load logs: `journalctl -u llama-swap -b | rg -i 'kv|compute buffer|mtp|draft|error'`. Confirm full GPU offload, KV sizes, and that MTP loaded on both models.
5. [x] Run the validation below.
6. [x] Once validated, remove the replaced Ollama models: `ollama rm qwen3-coder-next:latest qwen3.8:latest`. That frees 68 GB of disk; neither model is in the pull list any more.
7. [x] Move this doc to `docs/completed/` and update `docs/completed/ollama.md` to cover the split.

## Validation

Run from the workstation, with `KEY` set to the API key.

```sh
# Both models listed
curl -s -H "Authorization: Bearer $KEY" https://llama.<domain>/v1/models | jq -r '.data[].id'

# Tool call (OpenAI): expect finish_reason "tool_calls" with valid JSON arguments
curl -s -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  https://llama.<domain>/v1/chat/completions -d '{
  "model": "qwen3.6-35b-a3b",
  "messages": [{"role": "user", "content": "List files in /tmp using the tool."}],
  "tools": [{"type": "function", "function": {"name": "ls", "description": "List a directory",
    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}}]
}' | jq '.choices[0] | {finish_reason, tool_calls: .message.tool_calls}'

# Same through the Anthropic Messages API
curl -s -H "x-api-key: $KEY" -H 'anthropic-version: 2023-06-01' -H 'Content-Type: application/json' \
  https://llama.<domain>/v1/messages -d '{
  "model": "qwen3.8-27b", "max_tokens": 1024,
  "messages": [{"role": "user", "content": "List files in /tmp using the tool."}],
  "tools": [{"name": "ls", "description": "List a directory",
    "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}]
}' | jq '{stop_reason, content}'
```

- [x] **Tool calls under concurrency.** Fire the OpenAI tool-call request 6× in parallel at `qwen3.6-35b-a3b` (and 2× at `qwen3.8-27b`), 20 rounds. Every response must be a well-formed tool call. One community report saw a newer HIP build fail on overlapping requests. If ours fails, roll `llama_cpp_version` back.
- [x] **Throughput.** Run `llama-bench` on sardior: `LD_LIBRARY_PATH=/opt/llama/current /opt/llama/current/llama-bench -m <gguf> -fa 1 -ub 1024 -p 512,8192,32768 -n 128`. Expect roughly pp512 ≥ 1,000 and tg128 ≥ 55 for Qwen3.6, and pp512 ≥ 250 and tg128 ≥ 12 for Qwen3.8 without MTP. Record the results here.
- [x] **MTP is helping.** Check that `llamacpp:spec_decode_num_accepted_tokens_total / llamacpp:spec_decode_num_draft_tokens_total` is above 0.5. Below that, drop `--spec-type` for that model.
- [x] **No CPU spill.** The load log shows all layers offloaded, and node-exporter shows no swap growth with both models and mag-mell loaded at once.

### Results (2026-11-29, llama.cpp b12845 Vulkan)

`llama-bench`, run with `-fa on -ub 1024 -ctk q8_0 -ctv q8_0 -lm none -r 2` and llama-swap stopped:

| Model           | pp512 | tg128 | pp512 @ 32K depth | tg128 @ 32K depth |
| --------------- | ----: | ----: | ----------------: | ----------------: |
| Qwen3.6-35B-A3B | 1,561 |  60.4 |               746 |              50.6 |
| Qwen3.8-27B     |   409 |  12.4 |               252 |              11.5 |

Served through llama-swap, with MTP on:

| Check                                       | Qwen3.6-35B-A3B            | Qwen3.8-27B             |
| ------------------------------------------- | -------------------------- | ----------------------- |
| Single-request generation                   | 84 tok/s                   | 26 tok/s                |
| Concurrent tool calls (well-formed / total) | 120/120 (6 parallel × 20)  | 40/40 (2 parallel × 20) |
| Per-stream tok/s under that concurrency     | 31 median (~185 aggregate) | 25 median               |
| MTP acceptance (draft n=2)                  | 0.86                       | 0.87                    |

- MTP roughly doubles the 27B's generation speed (12 → 26 tok/s) and lifts the worker from 60 to 84 tok/s. The acceptance rates were measured on short tool-call replies, so expect lower acceptance on long code output.
- Memory: about 63 GB in use with both models resident, and about 82 GB with mag-mell also loaded in Ollama. Swap stayed at 0.

### Rollout notes

- The first run took nginx down for about 3 minutes. The auth `map` embeds the full API key, which exceeds the default 64-byte `map_hash_bucket_size`, so nginx rejected the config. The fix raises the bucket size, and the vhost task now runs `nginx -t` with the real key before writing the file.
- This llama.cpp build replaced `--no-mmap` with `--load-mode none`. Mesa also needs a writable shader cache, which the unit now gets from a systemd `CacheDirectory`. `--cache-reuse` is unsupported on these hybrid-attention models.
- llama-swap only logs its own proxy lines by default. `logToStdout: both` sends llama-server's output to journald as well.

## Client setup (T3 Code)

T3 Code runs the coding CLIs (Claude Code, Codex, OpenCode) and doesn't supply models itself. Use Claude Code threads for the heavy work and OpenCode threads pointed at sardior for offloaded work, choosing per thread.

`~/.config/opencode/opencode.json`:

```json
{
    "$schema": "https://opencode.ai/config.json",
    "provider": {
        "sardior": {
            "npm": "@ai-sdk/openai-compatible",
            "name": "sardior (llama-swap)",
            "options": {
                "baseURL": "https://llama.<domain>/v1",
                "apiKey": "{env:SARDIOR_API_KEY}"
            },
            "models": {
                "qwen3.6-35b-a3b": {
                    "name": "Qwen3.6 35B-A3B (worker)",
                    "limit": { "context": 131072, "output": 16384 }
                },
                "qwen3.6-35b-a3b:fast": {
                    "name": "Qwen3.6 35B-A3B (worker, no thinking)",
                    "limit": { "context": 131072, "output": 16384 }
                },
                "qwen3.8-27b": {
                    "name": "Qwen3.8 27B (quality)",
                    "limit": { "context": 131072, "output": 32768 }
                },
                "qwen3.8-27b:fast": {
                    "name": "Qwen3.8 27B (quality, no thinking)",
                    "limit": { "context": 131072, "output": 32768 }
                }
            }
        }
    }
}
```

Usage guidance:

- Use the `:fast` IDs for commit and PR text, summaries and small mechanical edits. It's the same loaded model with thinking turned off: a commit subject took 0.3 s instead of 24 s (2,013 reasoning tokens) on the worker. Keep thinking on for tests, debugging and review.
- Give local models narrow, well-specified jobs, for example "summarize how X is wired in these 5 files" or "write tests for function Y", not "understand this repo".
- In one community test, no local model finished a broad architecture review at 32K–64K context within the time limit. 74–81% of their output went to summarizing history.
- Keep sessions under about 64K tokens where possible. Prompt processing falls by roughly 30% between 4K and 64K depth.

## Hardening and tuning (2026-11-29, after a review)

Security:

- `captureBuffer: 0`. llama-swap kept full prompt and response bodies in memory, readable without auth from localhost and with the key over `:11437`. Credentials were already redacted, and prompts never reached journald or Loki.
- `:11437` is an exact-path allowlist of the inference endpoints. The UI, `/logs`, `/upstream/*` and the admin API (unload, pause, profiles) are no longer reachable remotely.
- llama-swap (`apiKeys`) and llama-server (`LLAMA_API_KEY`) require the key, read from `/etc/llama-swap/env` (root:llama, 0640). Local users on sardior can no longer use the models or the admin API without it.
- The systemd sandbox now applies to llama-swap and the llama-servers it starts: localhost-only IP access, GPU render node as the only device, `ProtectSystem=strict`, no capabilities, `@system-service` syscall filter, W^X memory.
- nftables (`inet sardior` table) limits the metrics ports (8000, 8002, 8201, 9100, 9113) to the three cluster nodes. Prometheus egress arrives masqueraded as the node IP. All other ports are unchanged.
- llama-swap updates now soak for 3 days in Renovate, like llama.cpp.

Resources:

- `<id>:fast` aliases (llama-swap `setParamsByID`) turn thinking off and fill in Qwen's non-thinking sampling defaults, unless the client sets them.
- The worker moved from UD-Q4_K_XL to UD-Q5_K_XL (+4.3 GB). Small-active MoEs lose more to quantization, and the GTT headroom allowed it.
- The worker's MTP draft length went from 2 to 3 (results below).
- Superseded llama.cpp builds, downloads and GGUFs no longer listed in `llama_model_files` are deleted after the models pass their health check.

Worker results (code-generation prompts, thinking off, 600-token outputs, medians of 2 runs):

| Worker config     | Single-stream tok/s | Per-stream tok/s, 6 concurrent | MTP acceptance |
| ----------------- | ------------------: | -----------------------------: | -------------: |
| Q4, draft n=2     |                87.3 |                           27.0 |           0.86 |
| Q5, draft n=2     |                82.2 |                           23.3 |           0.84 |
| **Q5, draft n=3** |            **86.9** |                       **25.8** |           0.79 |

- Q5 cost about 6% single-stream and 14% under load at n=2. Drafting 3 tokens wins most of that back, so the higher-quality quant runs at nearly Q4 speed.
- llama-server ignores a per-request `speculative.n_max`; the draft length only changes server-side.
- After the change: GTT use is 65 of 96 GiB without mag-mell, and the llama-swap systemd exposure score went from 8.4 to 1.6.

TLS (review item 3): clients now go through envoy-internal over HTTPS, and `:11437` is firewalled to the cluster nodes. Not done: mTLS on the envoy → sardior hop, which is still plain HTTP from the node IPs (the same as `ollama-proxy` and `speaches-proxy`), and a key separate from Ollama's.

## Rollback

- Stop the coding stack: `sudo systemctl disable --now llama-swap`. This frees all its GPU memory; Ollama is unaffected.
- To go back to the previous Ollama setup, revert the `ollama_*` vars and run `just ansible ms-s1 --tags ollama,models`.

## Follow-ups

- **ROCm vs Vulkan.** Build llama.cpp against the host's ROCm (or wait for a prebuilt ROCm 7 build) and compare pp, tg and tool-call stability with the numbers recorded above.
- **Open WebUI.** Add `https://llama.<domain>/v1` (or `http://llama-proxy.default.svc:11437/v1` plus a CNP egress rule) as an OpenAI connection, with the key, so the coding models are available there too.
- **Claude Code routing (phase 2).** Route Claude Code subagents (Explore and similar) to `/v1/messages` through claude-code-router or LiteLLM, once the endpoint has proven stable with OpenCode.
- **Model refresh.** Re-check for a Qwen3.8 35B-A3B release or a newer agent-tuned MoE. The GGUF pins don't update automatically.

## Sources

- [strix-halo-guide: current models](https://github.com/hogeheer499-commits/strix-halo-guide/blob/main/CURRENT_MODELS.md) and [benchmarks](https://github.com/hogeheer499-commits/strix-halo-guide/blob/main/BENCHMARKS.md) (reviewed 2026-11)
- [Strix Halo 128 benchmarks (MS-S1 MAX)](https://strix-halo-128-benchmarks.github.io/) (v1.33, 2026-11-24)
- [strix-halo-local-agents](https://github.com/Shoresh613/strix-halo-local-agents) (agent session scores, MTP tuning)
- [Level1Techs: local agents on Strix Halo](https://forum.level1techs.com/t/running-local-agents-on-strix-halo-what-worked-what-broke-and-why-i-went-hybrid/253398)
- [llama.cpp Vulkan vs ROCm on Strix Halo](https://www.soothill.io/blog/2026/08/03/llamacpp-vulkan-vs-rocm-strix-halo/)
- [Ternary Bonsai 2.5 27B (Qwen3.8 27B SWE-bench comparison)](https://kingy.ai/blog/ternary-bonsai-2-5-27b/)
- [T3 Code deep dive](https://flaviocopes.com/t3-code), [OpenCode providers](https://opencode.ai/docs/en/providers/)
