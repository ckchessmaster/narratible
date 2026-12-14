# narratible Helm Chart

Deploy **narratible** (FastAPI GPU backend + React/nginx frontend) on Kubernetes with NVIDIA GPU scheduling and Longhorn-compatible persistent storage.

## Hardware & Cluster Prerequisites

### 1. GPU Node Setup (GTX 1080 Ti / Pascal `sm_61` 3.5 GB vGPU)
- **Driver & Runtime on the GPU VM node:**
  - Install the NVIDIA vGPU guest driver matching your hypervisor host.
  - Install `nvidia-container-toolkit` and configure containerd with the `nvidia` runtime (`nvidia-ctk runtime configure --runtime=containerd`).
  - Deploy the NVIDIA Kubernetes Device Plugin (or NVIDIA GPU Operator) and ensure a `RuntimeClass` named `nvidia` exists (or set `backend.gpu.runtimeClassName: ""` if `nvidia` is your default containerd runtime).
  - Verify the node advertises the GPU:
    ```bash
    kubectl describe node <gpu-node> | grep -A5 Allocatable
    # Expected: nvidia.com/gpu: 1
    ```
- **Pascal (`sm_61`) Compatibility:**
  - The backend image stays on `nvidia/cuda:12.4.1-cudnn-devel-ubuntu22.04` + PyTorch 2.5.1 (`cu124`) because PyTorch 2.7+ / CUDA 12.8 dropped `sm_61` support.
- **3.5 GB VRAM Envelope:**
  - **Kokoro-82M** (~0.4 GB VRAM) fits comfortably.
  - **F5-TTS** (~1.5–2.5 GB VRAM) fits tightly.
  - **Embedded local LLM cleanup** (`requirements-embedded-llm.txt`) is excluded from the default image (`INSTALL_EMBEDDED_LLM=0`) because it will OOM on 3.5 GB VRAM; use a cloud/LAN LLM endpoint instead.
  - `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` is enabled by default in the chart to minimize CUDA memory fragmentation.

### 2. Storage (Longhorn)
The backend mounts three `ReadWriteOnce` PVCs (`strategy.type: Recreate` ensures clean volume detach/attach on updates):
- `projects` (`20Gi`, `/app/projects`) — uploaded PDFs, chapters, and exported EPUB/MP3s
- `config` (`5Gi`, `/root`) — `~/.narratible_config.json` and `~/.narratible/voice_library`
- `hf-cache` (`30Gi`, `/data/hf-cache`) — Hugging Face model weights (`HF_HOME`)

## Quick Install

```bash
helm upgrade --install narratible oci://ghcr.io/ckchessmaster/charts/narratible \
  --namespace narratible --create-namespace
```

## Example `my-values.yaml` (GPU Node Taint + Longhorn + Ingress)

```yaml
backend:
  gpu:
    enabled: true
    count: 1
    runtimeClassName: "nvidia"
  nodeSelector:
    nvidia.com/gpu.present: "true"
  tolerations:
    - key: "nvidia.com/gpu"
      operator: "Exists"
      effect: "NoSchedule"
  persistence:
    projects:
      storageClassName: "longhorn"
      size: 20Gi
    config:
      storageClassName: "longhorn"
      size: 5Gi
    hfCache:
      storageClassName: "longhorn"
      size: 30Gi

frontend:
  mcpProxyEnabled: false

ingress:
  enabled: true
  className: "nginx"
  hosts:
    - host: narratible.example.com
      paths:
        - path: /
          pathType: Prefix
```

Install with custom values:

```bash
helm upgrade --install narratible oci://ghcr.io/ckchessmaster/charts/narratible \
  --namespace narratible --create-namespace \
  -f my-values.yaml
```

## Private GHCR Images

If `ghcr.io/ckchessmaster/narratible-backend` or `narratible-frontend` are private packages:

```bash
kubectl -n narratible create secret docker-registry ghcr-pull \
  --docker-server=ghcr.io \
  --docker-username=<github-user> \
  --docker-password=<github-pat>
```

Then set `imagePullSecrets: [{ name: ghcr-pull }]` in your values file.

## CPU-Only / Edge-TTS Mode

To run without a GPU node:

```bash
helm upgrade --install narratible oci://ghcr.io/ckchessmaster/charts/narratible \
  --namespace narratible --create-namespace \
  --set backend.gpu.enabled=false
```
