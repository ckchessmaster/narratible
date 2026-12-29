# narratible Helm Chart

Deploy **narratible** (FastAPI GPU backend + React/nginx frontend) on Kubernetes with NVIDIA GPU scheduling and Longhorn-compatible persistent storage.

## Hardware & Cluster Prerequisites

### 1. GPU Node Setup (GTX 1080 Ti / Pascal `sm_61` 3.5 GB vGPU)
- **Driver & Runtime on the GPU VM node:**
  - Install the NVIDIA vGPU guest driver matching your hypervisor host.
  - Install `nvidia-container-toolkit` and configure containerd with the `nvidia` runtime (`nvidia-ctk runtime configure --runtime=containerd`).
  - Deploy the NVIDIA Kubernetes Device Plugin (or NVIDIA GPU Operator). A `RuntimeClass` named `nvidia` is **not required**: the chart defaults `backend.gpu.runtimeClassName` to `""` (no `RuntimeClass` is referenced) and only sets one if you configure it.
  - Label and taint the GPU node so the chart's default scheduling lands on it:
    ```bash
    kubectl label node <gpu-node> accelerator=nvidia-gpu
    kubectl taint nodes <gpu-node> nvidia.com/gpu=present:NoSchedule
    ```
    The chart defaults match `kube-host-07`: `backend.gpu.nodeSelector: { accelerator: nvidia-gpu }` and a toleration for `nvidia.com/gpu=present:NoSchedule`.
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
  - `PYTORCH_CUDA_ALLOC_CONF=max_split_size_mb:128` is enabled by default in the chart to reduce CUDA memory fragmentation on small vGPU slices.
  - **Do not** set `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True`: PyTorch expandable segments require CUDA Virtual Memory Management (`cuMemCreate`/`cuMemMap`), which NVIDIA vGPU slices do not support — model loading fails with `CUDA error: operation not supported`.

### 2. Storage (Longhorn)
The backend mounts three `ReadWriteOnce` PVCs (`strategy.type: Recreate` ensures clean volume detach/attach on updates):
- `projects` (`20Gi`, `/app/projects`) — uploaded PDFs, chapters, and exported EPUB/MP3s
- `config` (`5Gi`, `/home/narratible`) — `~/.narratible_config.json`, `~/.narratible/voice_library`, and the backend runtime state (`NARRATIBLE_APP_DATA_DIR=<config mountPath>/.narratible`: rotating logs, task snapshots, MCP tokens, engine manifest)
- `hf-cache` (`30Gi`, `/data/hf-cache`) — Hugging Face model weights (`HF_HOME`) and the `cached_path` download root (`CACHED_PATH_CACHE_ROOT=/data/hf-cache/cached_path`), which `f5-tts` uses for its ~1.35 GB vocoder/checkpoint weights — these would otherwise land in the small `config` PVC via `~/.cache/cached_path`

### 3. Security Contexts (non-root, read-only root filesystem)
Both deployments run hardened by default (configurable via `backend.podSecurityContext` /
`backend.securityContext` and the `frontend.*` equivalents in `values.yaml`):

- **Backend** runs as `narratible` (UID/GID `10001`, created in the image with
  `HOME=/home/narratible`). The pod sets `fsGroup: 10001` with
  `fsGroupChangePolicy: OnRootMismatch`, so the kernel fixes volume ownership on
  first mount without recursively walking the 30 GiB `hf-cache` on every restart.
  `NARRATIBLE_APP_DATA_DIR` points the backend's runtime state (logs, task
  snapshots, MCP tokens, engine manifest) at `<config mountPath>/.narratible`
  on the writable config PVC — the root filesystem is read-only and `/app` is
  root-owned, so the `/app/logs` + `/app/runtime` fallback would crash
  `configure_logging()` at startup.
- **Frontend** runs the `nginxinc/nginx-unprivileged` image as UID/GID `10002`
  (a dedicated `narratible` system user created in the image) and
  listens on container port `8080`; the Service still exposes port `80`
  (`targetPort: http`), so Ingresses and `kubectl port-forward svc/<release>-frontend 8080:80`
  are unaffected.
- Both containers set `runAsNonRoot: true`, `allowPrivilegeEscalation: false`,
  `readOnlyRootFilesystem: true`, `capabilities: {drop: [ALL]}`, and
  `seccompProfile: RuntimeDefault`. Writable scratch paths are provided by
  `emptyDir` mounts (`/tmp` on the backend; `/tmp`, `/var/cache/nginx`,
  `/var/run`, `/etc/nginx/conf.d` on the frontend) plus the PVCs.

**Upgrading from a chart that mounted `config` at `/root`:** the PVC data is
unchanged (the same volume now mounts at `/home/narratible`), but files created
by the old root-owned container may keep `0:0` ownership. `fsGroup: 10001`
re-groups them automatically; if you still see permission errors, run a one-time
`chown -R 10001:10001` on the `config`, `projects`, and `hf-cache` volumes
(e.g. from a temporary pod mounting them). The same applies to the
`config_data` named volume in `docker-compose.yml`.

## Quick Install

```bash
helm upgrade --install narratible oci://ghcr.io/ckchessmaster/charts/narratible \
  --namespace narratible --create-namespace
```

## Example `my-values.yaml` (GPU Scheduling + Longhorn + Ingress)

The chart defaults already target `kube-host-07` (node label `accelerator: nvidia-gpu`,
taint `nvidia.com/gpu=present:NoSchedule`, no `RuntimeClass`), so a values file only needs
your storage class, host overrides, and any scheduling changes:

```yaml
backend:
  gpu:
    enabled: true
    count: 1
    # "" = no RuntimeClass referenced (cluster has none; nvidia is the default runtime).
    # runtimeClassName: "nvidia"  # set only if `kubectl get runtimeclasses` shows one
    # Adjust if your GPU node uses a different label or taint:
    # nodeSelector:
    #   accelerator: nvidia-gpu
    # tolerations:
    #   - key: "nvidia.com/gpu"
    #     operator: "Equal"
    #     value: "present"
    #     effect: "NoSchedule"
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

`backend.gpu.enabled=false` drops the `nvidia.com/gpu` resource limit, the GPU node
selector (`accelerator: nvidia-gpu`), and the GPU toleration, so the pod schedules onto
the untainted CPU nodes (e.g. `kube-host-02`..`06`).

## OIDC Authentication (opt-in)

Authentication is **disabled by default** — the local dev setup, Docker Compose,
and the Windows desktop EXE never prompt for a login. To require single sign-on
for the Helm deployment, set `auth.enabled: true` and point the chart at your
OpenID Connect provider (Authentik, Keycloak, Authelia, Pocket ID, etc.):

```yaml
auth:
  enabled: true
  providerName: "Authentik"        # shown as "Sign in with <providerName>"
  oidc:
    issuerUrl: "https://idp.example.com/application/o/narratible/"
    clientId: "narratible"
    # Optional group allowlist checked against `groupsClaim`
    # (falls back to the OIDC userinfo endpoint when the claim is absent).
    groupsClaim: "groups"
    allowedGroups:
      - narratible-users
  # Recommended: keep secrets out of values.yaml
  existingSecret: narratible-oidc
```

### 1. Create the Secret

```bash
kubectl -n narratible create secret generic narratible-oidc \
  --from-literal=client-secret='<oidc-client-secret>' \
  --from-literal=session-secret="$(openssl rand -base64 48)"
```

- `client-secret` is only needed for **confidential** clients. For public
  PKCE-only clients, omit it (or reference a Secret without that key — the
  `secretKeyRef` is `optional`).
- `session-secret` signs the session cookies; use ≥ 32 random characters.

Alternatively, skip `existingSecret` and let the chart generate
`<release>-narratible-auth` with a random session secret (preserved across
`helm upgrade`), optionally supplying `auth.clientSecret` inline for
confidential clients.

### 2. Register the redirect URI in your IdP

```
https://<ingress-host>/api/auth/callback
```

Scopes requested by default: `openid profile email groups`
(override with `auth.oidc.scopes`).

### 3. Behavior notes

- Unauthenticated browsers see a sign-in screen; `/api/*` returns `401` until
  a session cookie is set (signed, `HttpOnly`, `SameSite=Lax`, `Secure` behind
  TLS).
- `/api/health` stays open for Kubernetes startup/readiness/liveness probes.
- `/mcp` and `/mcp/*` stay protected by the existing MCP Personal Access Token
  middleware (OIDC sessions are not required for MCP clients); the
  `/api/mcp/*` management routes **are** behind OIDC.
- When `allowedGroups` is set, only matching users may sign in, and existing
  sessions are re-checked against the current allowlist on every request
  (removing a group locks the user out immediately).
- Sign-out clears the Narratible session only. Set
  `auth.oidc.endSessionLogout: true` to also redirect through the IdP's
  `end_session_endpoint` (requires the provider to advertise it).
- `auth.sessionTtlHours` (default 168 = 7 days) controls session lifetime.
- `auth.cookieSecure: "auto"` (default) marks cookies `Secure` when the
  request arrives over HTTPS, including through a TLS-terminating ingress
  (the frontend nginx forwards `X-Forwarded-Proto`/`X-Forwarded-Host`).
