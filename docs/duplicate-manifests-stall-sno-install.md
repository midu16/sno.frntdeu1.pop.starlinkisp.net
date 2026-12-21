# Diagnosing and fixing duplicate custom manifests stalling a SNO install

## Issue

The assisted-installer SNO install stalls during `prepare-installation`. The host reaches
`installing`, then immediately fails with:

```
Host master-0, reached installation stage Failed: AssistedServiceError Code: 409
Reason: object <cluster-id>.bootstrap.ign was not found
```

The cluster flips to `error` ("cluster has hosts in error") and the workflow hangs forever
in `start-cluster-installation.sh` or dies on the 409.

## Environment

- **Product:** Red Hat OpenShift Container Platform (agent-based installer, SNO)
- **Component:** assisted-service / `openshift-install single-node-ignition-config`
- **Relevant resources:**
  - `abi-master-0/openshift/Network.yaml` (custom manifest, `kind: Network`)
  - `abi-master-0/openshift/disable-cluster-network-check.yaml` (custom manifest, `kind: Network`)
  - `config/sno-state.yaml` (`machineConfigs` list that stages them into `workdir/openshift/`)
- **Prerequisites:** SSH access to the rendezvous node (`core@<node-ip>`), `sudo`, the
  assisted-service API token from `/etc/assisted/rendezvous-host.env`

Example:

```bash
set -a; source /etc/assisted/rendezvous-host.env; set +a
AUTH="Authorization: ${USER_AUTH_TOKEN}"
BASE="${SERVICE_BASE_URL}api/assisted-install/v2"
```

## Cause

Two custom manifests shared the **same group/version/kind + namespace + name**:

| File | Fields set |
|---|---|
| `abi-master-0/openshift/Network.yaml` | `spec.defaultNetwork.ovnKubernetesConfig.mtu: 1400` |
| `abi-master-0/openshift/disable-cluster-network-check.yaml` | `spec.disableNetworkDiagnostics: true` |

Both are `operator.openshift.io/v1`, `kind: Network`, `metadata.name: cluster`.

The installer's **CVO Ignore** asset generator refuses duplicate manifests and aborts:

```
level=fatal msg=failed to fetch Single node bootstrap In Place Ignition Config:
  failed to generate asset "CVO Ignore": multiple manifests for group
  operator.openshift.io kind Network namespace name cluster:
  openshift/Network-0.yaml, openshift/disable-cluster-network-check-0.yaml
```

Because `single-node-ignition-config` dies, `bootstrap.ign` is never written, the service
returns HTTP 409 for it, and the host/cluster go to `error`.

## Resolution

Procedure run on the rendezvous node to identify and remove the conflict.

### Step 1: Read the untruncated fatal from the service log

The assisted-service API event self-truncates the error. The full `openshift-install`
fatal is only in the service journal:

```bash
sudo journalctl --no-pager --since "<install-start-time>" \
  | grep -a 'service\[' \
  | grep -aiE 'level=fatal|single-node-ignition|failed to fetch dependency|multiple manifests'
```

**Expected output (example):**

```
level=fatal msg=failed to fetch Single node bootstrap In Place Ignition Config: ...
  failed to generate asset "CVO Ignore": multiple manifests for group
  operator.openshift.io kind Network ...
```

### Step 2: Confirm via the events API

```bash
curl -s -H "$AUTH" "${BASE}/events?cluster_id=<cluster-id>" \
  | jq -r '.[] | select(.name=="prepare_installation_failed") | .message'
```

### Step 3: Locate the conflicting manifests on disk

Manifests are **not** stored in Postgres — the service keeps them on disk inside its
container:

```bash
sudo podman exec service sh -c \
  'ls /data/<cluster-id>/manifests/openshift/'
```

Both `Network-0.yaml` and `disable-cluster-network-check-0.yaml` appear in the listing.

Inspect both:

```bash
sudo podman exec service sh -c \
  'cat /data/<cluster-id>/manifests/openshift/Network-0.yaml
   echo ===
   cat /data/<cluster-id>/manifests/openshift/disable-cluster-network-check-0.yaml'
```

### Step 4: Scan the repo for any other duplicate GVK pairs

Run from the repository root — catches the same trap in other manifests:

```bash
cd abi-master-0/openshift && python3 - <<'EOF'
import glob, re, collections
seen = collections.defaultdict(list)
for f in sorted(glob.glob('*.yaml')):
    txt = open(f).read()
    for doc in txt.split('\n---'):
        kind = re.search(r'^kind:\s*(\S+)', doc, re.M)
        name = re.search(r'^\s+name:\s*(\S+)', doc, re.M)
        ns = re.search(r'^\s+namespace:\s*(\S+)', doc, re.M)
        if kind and name:
            seen[(kind.group(1), ns.group(1) if ns else '', name.group(1))].append(f)
dups = {k: v for k, v in seen.items() if len(v) > 1}
print("DUPLICATES:" if dups else "no duplicate kind/ns/name pairs")
for k, v in dups.items(): print(k, v)
EOF
```

**Expected output (example):**

```
DUPLICATES:
('Network', '', 'cluster') ['Network.yaml', 'disable-cluster-network-check.yaml']
```

### Step 5: Merge the two manifests (repo fix)

Merge both fields into the **single** `abi-master-0/openshift/Network.yaml`:

```yaml
# optional
---
apiVersion: operator.openshift.io/v1
kind: Network
metadata:
  name: cluster
spec:
  disableNetworkDiagnostics: true
  defaultNetwork:
    ovnKubernetesConfig:
      mtu: 1400
```

Remove the duplicate file and its entry in `config/sno-state.yaml`:

```bash
git rm abi-master-0/openshift/disable-cluster-network-check.yaml
# delete the line from config/sno-state.yaml machineConfigs:
#   - abi-master-0/openshift/disable-cluster-network-check.yaml
```

Both fields are valid on `NetworkSpec` (`disableNetworkDiagnostics` is top-level,
`mtu` is under `ovnKubernetesConfig`), so nothing is lost by merging.

### Step 6: Fix the running install live (no re-deploy)

If the install already failed mid-run, repair the live service state instead of
re-triggering the whole ISO boot cycle:

**6a. Merge on disk in the service container** (source of truth for the next prepare retry):

```bash
D=/data/<cluster-id>/manifests/openshift
sudo podman exec service sh -c "
cat > $D/Network-0.yaml <<'YAML'
apiVersion: operator.openshift.io/v1
kind: Network
metadata:
  name: cluster
spec:
  disableNetworkDiagnostics: true
  defaultNetwork:
    ovnKubernetesConfig:
      mtu: 1400
YAML
rm -f $D/disable-cluster-network-check-0.yaml
ls $D | grep -i network"
```

**Expected output:** only `Network-0.yaml` remains.

**6b. Reset the host out of `error`** (there is no `/hosts/{id}/actions/reset` endpoint;
cluster is past pre-installation so manifest APIs are locked with 409 — go to the DB):

```bash
sudo podman exec assisted-db psql -U admin -d installer -h 127.0.0.1 -tAc \
  "UPDATE hosts SET status='known', status_info='Host is ready to be installed'
   WHERE id='<host-id>'"
```

**6c. Reset the cluster out of `error`:**

```bash
sudo podman exec assisted-db psql -U admin -d installer -h 127.0.0.1 -tAc \
  "UPDATE clusters SET status='ready', status_info='Cluster ready for installation'
   WHERE id='<cluster-id>'"
```

**6d. Re-trigger the install:**

```bash
curl -s -w "\nHTTP=%{http_code}\n" -X POST -H "$AUTH" \
  -H 'Content-Type: application/json' -d '{}' \
  "${BASE}/clusters/<cluster-id>/actions/install"
```

> Note: the request may return a stale 409 while the state machine still advances.
> Verify actual state rather than trusting the HTTP code alone.

### Step 7: Verify recovery

```bash
curl -s -H "$AUTH" "${BASE}/clusters/<cluster-id>" | jq -c '{status,status_info,progress}'
curl -s -H "$AUTH" "${BASE}/clusters/<cluster-id>/hosts" | jq -c '.[] | {status,status_info}'
curl -s -H "$AUTH" "${BASE}/events?cluster_id=<cluster-id>" \
  | jq -r '.[] | "\(.severity) \(.name): \(.message[0:160])"' | tail -6
```

**Expected output (example):**

```
{"status":"installing","status_info":"Installation in progress",
 "progress":{"preparing_for_installation_stage_percentage":100,"installing_stage_percentage":25,...}}
{"status":"installing","status_info":"Installation is in progress"}
info cluster_prepare_installation_started: Cluster starting to prepare for installation
info host_status_updated: ... preparing-successful to installing (Installation is in progress)
```

Key signals that the fix worked:

- `prepare_installation_failed` event **stops** recurring
- host passes `preparing-successful` → `installing` (previously it died at `installing` with 409)
- `progress.preparing_for_installation_stage_percentage` reaches `100`

## Prevention

- Never stage two files with the same `apiVersion` + `kind` + `metadata.namespace` +
  `metadata.name` into `workdir/openshift/` — the CVO Ignore generator treats duplicates
  as fatal.
- Run the Step 4 duplicate scan after adding any manifest to `abi-master-0/openshift/`
  and before re-triggering an install.
