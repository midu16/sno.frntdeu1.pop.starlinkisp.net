#!/usr/bin/env bash
# Apply sno-hub-deployment in two phases with retries.
#
# Phase 1 (critical): LVMS/SR-IOV/PTP/logging/lightspeed — OwnNamespace-style
# operators that Day-2 config waits on.
# Phase 2 (remaining): GitOps/RHOAI/SNR (AllNamespaces) + MinIO (needs lvms-vg1).
#
# Prefer this over a single "oc apply -f sno-hub-deployment/" so AllNamespaces
# CSV copies do not contend with LVMS/SR-IOV InstallPlan creation.
#
# Usage:
#   export KUBECONFIG=/path/to/kubeconfig   (or KUBECONFIG_PATH)
#   ./scripts/apply-operator-install.sh
#   ./scripts/apply-operator-install.sh --phase1-only
#   ./scripts/apply-operator-install.sh --phase2-only
set -euo pipefail

KUBECONFIG="${KUBECONFIG:-${KUBECONFIG_PATH:-}}"
: "${KUBECONFIG:?Set KUBECONFIG or KUBECONFIG_PATH to your kubeconfig file path}"
# Export so child `oc` processes inherit it. A bare assignment only sets a
# shell-local variable: `oc apply` then falls back to ~/.kube/config, which
# on the runner is an empty stub (clusters/contexts/users: null), failing
# every manifest with "Missing or incomplete configuration info".
export KUBECONFIG
if [[ ! -s "$KUBECONFIG" ]]; then
  echo "Kubeconfig not found or empty: $KUBECONFIG" >&2
  exit 1
fi
if ! oc --kubeconfig="$KUBECONFIG" config view --minify >/dev/null 2>&1; then
  echo "Kubeconfig is incomplete/unusable: $KUBECONFIG" >&2
  exit 1
fi

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DIR="${ROOT}/sno-hub-deployment"
OPERATOR_INSTALL="${ROOT}/abi-master-0/extra-manifests/operator-install"
GITOPS="${ROOT}/abi-master-0/gitops"

if [[ ! -d "$DIR" ]]; then
  echo "Directory not found: $DIR" >&2
  exit 1
fi

# Phase 1 (critical): OwnNamespace operators.
PHASE1=(
  99_03_lvms.yaml
  99_05_sriov.yaml
  99_04_ptp.yaml
  99_02_logging.yaml
  99_08_lightspeed.yaml
)
# Phase 2 (remaining): AllNamespaces operators + MinIO (PVC needs lvms-vg1).
# Note: 99_01_argo.yaml is intentionally NOT here — it is sourced from
# abi-master-0/extra-manifests/operator-install/ and handled specially below
# (install -> wait for the operator -> gitops manifests).
PHASE2=(
  99_09_rhoai.yaml
  99_10_snr.yaml
  99_07_minio.yaml
  99_07_minio_routes.yaml
)

# Argo CD operator Subscription source + gitops manifests used in phase 2.
ARGO_SRC="${OPERATOR_INSTALL}/99_01_argo.yaml"

MODE="all"
case "${1:-}" in
  --phase1-only) MODE="phase1" ;;
  --phase2-only) MODE="phase2" ;;
  "") ;;
  *)
    echo "Usage: $0 [--phase1-only|--phase2-only]" >&2
    exit 2
    ;;
esac

apply_file() {
  local f="$1"
  local attempt
  for attempt in 1 2 3 4 5; do
    if oc --kubeconfig="$KUBECONFIG" apply -f "$f"; then
      return 0
    fi
    echo "Retry $attempt/5 for $f in $((attempt * 3))s ..." >&2
    sleep $((attempt * 3))
  done
  return 1
}

apply_list() {
  local label="$1"
  shift
  local name
  for name in "$@"; do
    local path="${DIR}/${name}"
    if [[ ! -f "$path" ]]; then
      echo "Missing: $path" >&2
      exit 1
    fi
    echo "=== ${label}: $(basename "$path") ==="
    apply_file "$path"
  done
}

# Approve any pending OLM InstallPlan(s) in openshift-gitops-operator so the
# Argo CD Subscription (installPlanApproval: Manual) can start the operator.
approve_argo_installplan() {
  local ips
  ips=$(oc --kubeconfig="$KUBECONFIG" get installplan -n openshift-gitops-operator \
    -o name 2>/dev/null || true)
  local ip
  for ip in $ips; do
    [[ -n "$ip" ]] || continue
    echo "  approving ${ip} ..."
    oc --kubeconfig="$KUBECONFIG" patch "$ip" -n openshift-gitops-operator \
      --type=merge -p '{"spec":{"approved":true}}' >/dev/null 2>&1 || true
  done
}

# Poll for the Argo CD operator to finish installing ArgoCD. The operator
# creates the openshift-gitops namespace and the ArgoCD CR when it provisions.
wait_for_argo_operator() {
  local timeout="${1:-900}"
  local deadline
  deadline=$(( $(date +%s) + timeout ))
  echo "Waiting for Argo CD operator to install ArgoCD (argocd CR openshift-gitops) ..."
  while [[ $(date +%s) -lt $deadline ]]; do
    if oc --kubeconfig="$KUBECONFIG" get argocd openshift-gitops -n openshift-gitops >/dev/null 2>&1; then
      echo "  ArgoCD CR openshift-gitops found — Argo CD operator installed."
      return 0
    fi
    echo "  still waiting for ArgoCD CR openshift-gitops ..."
    sleep 15
  done
  echo "WARNING: timed out waiting for Argo CD operator to install ArgoCD." >&2
  return 1
}

if [[ "$MODE" == "all" || "$MODE" == "phase1" ]]; then
  apply_list "phase1" "${PHASE1[@]}"
fi

if [[ "$MODE" == "all" || "$MODE" == "phase2" ]]; then
  # --- 2a. Install Argo CD operator from the operator-install source. ---
  if [[ -f "$ARGO_SRC" ]]; then
    echo "=== phase2: installing Argo CD operator from 99_01_argo.yaml ==="
    apply_file "$ARGO_SRC"
    approve_argo_installplan
    wait_for_argo_operator
  else
    echo "WARNING: $ARGO_SRC not found; skipping Argo CD operator install." >&2
  fi

  # --- 2b. GitOps manifests: clusterrolebinding, argocd patch, repo-server wait, policy. ---
  if [[ -d "$GITOPS" ]]; then
    echo "=== phase2: applying Argo CD gitops manifests ==="
    oc --kubeconfig="$KUBECONFIG" apply -f "${GITOPS}/argocd-clusterrolebinding.yaml"
    oc --kubeconfig="$KUBECONFIG" patch argocd openshift-gitops -n openshift-gitops \
      --type=merge --patch-file "${GITOPS}/argocd-patch.json"
    oc --kubeconfig="$KUBECONFIG" wait --for=condition=Ready \
      pod -lapp.kubernetes.io/name=openshift-gitops-repo-server -n openshift-gitops \
      --timeout=900s
    oc --kubeconfig="$KUBECONFIG" -n openshift-gitops adm policy add-cluster-role-to-user \
      cluster-admin -z openshift-gitops-argocd-application-controller
  else
    echo "WARNING: $GITOPS not found; skipping gitops manifests." >&2
  fi

  # --- 2c. Remaining phase 2 AllNamespaces operators + MinIO. ---
  apply_list "phase2" "${PHASE2[@]}"
fi

echo "Done."
