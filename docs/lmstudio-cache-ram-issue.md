# LM Studio: context-checkpoint cache exhausts host RAM (`--cache-ram` not surfaced)

**Issue to comment on:** https://github.com/lmstudio-ai/lmstudio-bug-tracker/issues/1764
("Memory leak — prompt caching feature simulates a memory leak")

**Related upstream context (llama.cpp), for reference, do not cross-post:**
- https://github.com/ggml-org/llama.cpp/issues/20697 — checkpoints are stored in system RAM by design
- https://github.com/ggml-org/llama.cpp/issues/23371 — measured checkpoint sizes 158.8 → 196.6 MiB each (Qwen3.6-27B, MTP, mmproj)
- https://github.com/ggml-org/llama.cpp/issues/27725 — separate, unconfirmed per-request host-heap growth (~2.9-6.3 MB/req)
- https://github.com/ollama/ollama/issues/18264 — Ollama inherits the identical cache and default, reachable only through the same undocumented env var

## Status
Measured on this machine 2026-09-14. Root cause identified and **FIXED 2026-09-14**
via the environment variable `LLAMA_ARG_CACHE_RAM=2048`, applied through the desktop
entry (`Exec=env LLAMA_ARG_CACHE_RAM=2048 /path/to/lm-studio %U`). Verified working.
Full write-up lives at `~/Documents/LMStudioMemoryIssue/`.

## Prepared comment

> Adding a reproduction with measurements, plus a working fix. This was costing me
> every long-running agent task until I found the environment variable below.
>
> **Setup**
> - LM Studio Vulkan runtime `llama.cpp-linux-x86_64-vulkan-avx2` **2.37.0**
> - Host: 15.3 GiB RAM, 15.3 GiB swap, Linux 7.2.4 (CachyOS)
> - GPUs: RTX 4050 Laptop (6 GiB) + external RX 7900 XT (20 GiB, Oculink) — Vulkan, both used
> - Model: Qwen3.8-27B Q4_K_M (16.8 GB), fully GPU-offloaded, `--ctx-size 61629`, `--parallel 1`
> - Workload: sequential chat-completion requests from an agent harness, each resending a
>   growing transcript. Prefix cache is working as intended
>   (`similarity, f_sim_best = 0.990-1.000, f_keep ~1.000`). Context reaches ~20k tokens.
>
> **What I measured** — sampled every 10s during one agent run:
>
> | | t+10s | t+70s | t+130s | t+190s |
> |---|---|---|---|---|
> | llama-server RSS | 604 MB | 2629 MB | **5304 MB** | process dead |
> | RTX 4050 VRAM | 5769 MB | 5843 MB | 5843 MB | — |
> | RX 7900 XT VRAM | 16535 MB | 16557 MB | 16558 MB | — |
> | amdgpu GTT | 1046 MB | 1151 MB | 1172 MB | — |
> | swap used | 1841 MB | 2208 MB | 2810 MB | — |
>
> **Host RSS grows ~2.3 GB/minute while VRAM stays flat** (+74 MB and +23 MB across the
> whole run). So this is not VRAM pressure and not GTT spill — it is host-side checkpoint
> storage, exactly as described in ggml-org/llama.cpp#20697.
>
> It ends in a kernel OOM-kill:
> ```
> Out of memory: Killed process 53629 (llama-server) total-vm:36276372kB oom_score_adj:200
> ```
> or, when the engine notices first, LM Studio reports "Engine protocol startup was aborted".
> This has killed six in-flight tasks.
>
> **The launch command LM Studio generates** (I did not choose these flags):
> ```
> llama-server --model Qwen3.8-27B-Q4_K_M.gguf --ctx-size 61629 --n-gpu-layers 999999
>   --ctx-checkpoints 32 --batch-size 2048 --ubatch-size 512 --parallel 1
>   --cache-type-k f16 --cache-type-v f16 --flash-attn on --kv-offload --kv-unified
>   --load-mode none --spec-type draft-mtp --spec-draft-n-max 3 ...
> ```
> Note there is **no `--cache-ram`**, so it runs at the 8192 MiB default. With 32 checkpoints
> at ~150-200 MiB each (sizes from ggml-org/llama.cpp#23371, same model family and same
> MTP + mmproj configuration), 5-7 GB is the expected steady state — which is what I see,
> and which a 15.3 GiB host cannot absorb alongside a desktop session.
>
> **The fix I found.** llama.cpp maps `LLAMA_ARG_*` environment variables onto CLI flags
> (`llama-server --help` shows `-cram, --cache-ram N ... (env: LLAMA_ARG_CACHE_RAM)`), and
> LM Studio spawns `llama-server` as a child process that inherits its environment. Since
> LM Studio never passes `--cache-ram` on the command line, the variable wins. I apply it
> through the desktop entry (`Exec=env LLAMA_ARG_CACHE_RAM=2048 ...`), and I confirmed it
> is present in the running process via `/proc/<pid>/environ`.
>
> **After the fix** — same workload, `LLAMA_ARG_CACHE_RAM=2048`, 85 samples over ~14
> minutes, process survived, zero OOM kills:
>
> | | t+10s | t+70s | t+130s | t+190s | t+250s | t+310s |
> |---|---|---|---|---|---|---|
> | llama-server RSS | 560 MB | 3106 MB | 2675 MB | 2047 MB | 3578 MB | 1487 MB |
>
> | | t+550s | t+610s | t+730s | t+850s |
> |---|---|---|---|---|
> | llama-server RSS | 2634 MB | 2651 MB | 2651 MB | 2650 MB |
>
> Peak 3796 MB, settled ~2650 MB. Two things this shows. First, memory is now
> **released**: the before-run climbed monotonically to death, whereas this one
> oscillates between 1487 MB and 3796 MB and settles. Second, the peak exceeding the
> 2048 MiB cap is expected — the cap governs the checkpoint cache only, not
> llama-server's total footprint (model buffers, compute buffers and mmproj sit
> outside it).
>
> **Eviction is visibly enforced.** The server log now shows the cap being hit:
> ```
> srv alloc: - making room for prompt cache entry, removing oldest entry (size = 302.529 MiB)
> ```
> Six evictions were observed; evicted entry sizes were 300.699, 302.529 and 774.232 MiB.
> Checkpoints on this host measure 300-774 MiB each, materially larger than the
> 150-200 MiB reported in ggml-org/llama.cpp#23371 — consistent with this host's larger
> `--ctx-size 61629`. At that size the 8192 MiB default is reached almost immediately.
>
> **The ask.** The env var works, but it is undiscoverable: nothing in LM Studio's UI,
> settings schema or documentation mentions it, and the only load knob exposed is
> `llm.load.contextLength`. I would ask for (a) `--cache-ram` surfaced in the model load
> settings, and (b) a default scaled to free system RAM rather than a fixed 8192 MiB,
> which would make this self-limiting on smaller hosts.
>
> For context, Ollama inherits the identical cache and default
> (https://github.com/ollama/ollama/issues/18264), reachable only through the same
> undocumented env var — so this is not a reason to switch runtimes, and a fix in LM
> Studio has value beyond this one user.
>
> Happy to provide logs or test a build.

## If asked for more detail
- Sampler script and raw timeline: recorded in session, reproducible with
  `ps -o rss= -C llama-server` + `/sys/class/drm/card0/device/mem_info_{vram,gtt}_used`
  at 10s intervals.
- The `--cache-ram` flag exists in every installed Vulkan build here (2.31.2, 2.32.0,
  2.33.0, 2.34.0, 2.37.0) — verified via `llama-server --help` — so this is purely a
  matter of LM Studio surfacing it, not an upstream capability gap.
- Help text confirms the default:
  `-cram, --cache-ram N   set the maximum cache size in MiB (default: 8192, -1 - no limit, 0 - ...)`
- Related env vars exist by the same mechanism: `LLAMA_ARG_CTX_CHECKPOINTS`,
  `LLAMA_ARG_CHECKPOINT_MIN_SPACING_NT` and `LLAMA_ARG_CACHE_IDLE_SLOTS`.
- Raw sampler output and both timelines (before and after) are preserved at
  `~/Documents/LMStudioMemoryIssue/evidence/`.
