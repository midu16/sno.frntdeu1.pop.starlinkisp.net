#!/usr/bin/env python3
"""SNO OpenShift installer with iDRAC management via sushy (Redfish).

Complete end-to-end installer: preflight checks, client extraction,
config templating, ISO build, ISO transfer, iDRAC boot management,
and install-complete monitoring.

Requires: pip install sushy sushy-oem-idrac

Subcommands:
  preflight          Check/install all prerequisites
  ensure-ssh-key     Generate SSH key if missing, copy to webcache host
  extract-installer  Extract openshift-install from OCP release image
  prepare-configs    Prepare workdir with templated install-config + agent-config
  build-iso          Build agent ISO via openshift-install (SHA-256 sidecar)
  copy-iso           SCP agent ISO + SHA-256 sidecar to webcache host, verify remotely
  verify-iso         Verify webcache ISO SHA-256 against build-time sidecar (pre-iDRAC gate)
  status             Show iDRAC system model, power state, virtual media
  eject              Eject virtual media from VirtualCD slot
  insert             Insert an ISO via HTTP URL into VirtualCD slot
  set-boot-cd        Set one-time boot to VirtualCD (Dell OEM)
  set-boot-hdd       Set one-time boot to HDD (Dell OEM)
  restart            Force-restart the server
  power-on           Power on the server
  power-off          Force power off the server
  wait-power-on      Poll until the server reaches powered-on state
  deploy             iDRAC full cycle: eject → insert → boot-cd → restart → wait
  wait-install       Wait for openshift-install agent install-complete
  remediate-mco      Fix stuck machine-config (annotations, CSRs, MCD restart)
  install            Full end-to-end SNO installation (all steps above)

API readiness: between install-complete retries the installer waits for kube-apiserver
/readyz (env API_READY_WAIT_SEC / API_READY_SETTLE_SEC) so SNO MCO reboots that
produce "no route to host" / "connection refused" do not immediately burn another
~40m wait-for window.
"""

import argparse
import base64
import getpass
import hashlib
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from subprocess import CalledProcessError
from urllib.parse import urlparse

SEPARATOR = "=" * 92

DEFAULTS = {
    "workdir": "./workdir",
    "src_dir": "./abi-master-0",
    "installer": "./openshift-install",
    "ocp_version": "5.0.0-ec.6",
    "idrac_ip": "192.168.1.228",
    "idrac_user": "root",
    "remote_user": "midu",
    "remote_host": "192.168.1.22",
    "remote_path": "/apps/webcache/OSs/",
    # SNO node / rendezvous IP — used for API readiness probes when kubeconfig is absent
    "cluster_ip": "192.168.1.133",
    "ssh_key": str(Path.home() / ".ssh" / "id_ed25519.pub"),
    "registry_auth": str(Path.home() / ".docker" / "config.json"),
}

# X.Y.Z with an optional pre-release suffix (ec = engineering candidate,
# fc/rc = feature/release candidate), e.g. 5.0.0-ec.6, 4.22.0-ec.3, 4.18.6.
_OCP_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:-(?:ec|fc|rc)\.\d+)?$")

_API_SERVER_RE = re.compile(r"(?m)^\s*server:\s*(\S+)\s*$")
_RENDEZVOUS_IP_RE = re.compile(r"(?m)^\s*rendezvousIP:\s*(\S+)\s*$")
_API_OUTAGE_MARKERS = (
    "no route to host",
    "connection refused",
    "i/o timeout",
    "network is unreachable",
    "connection reset by peer",
    "tls: internal error",
    "server is currently unable to handle the request",
    "dial tcp",
)


def _default_install_wait_attempts():
    """openshift-install agent wait-for install-complete allows ~90m per invocation."""
    raw = os.environ.get("INSTALL_WAIT_ATTEMPTS", "2")
    try:
        return max(1, int(raw))
    except ValueError:
        return 2


def _default_remediation_install_wait_attempts():
    """Extra wait-for rounds after primary waits fail (e.g. MCO reconciling slowly).

    Env REMEDIATION_INSTALL_WAIT_ATTEMPTS (non-negative integer). Default 0 = disabled.
    """
    raw = os.environ.get("REMEDIATION_INSTALL_WAIT_ATTEMPTS", "0")
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def _remediation_install_attempts(args):
    v = getattr(args, "remediation_install_wait_attempts", None)
    if v is not None:
        return max(0, int(v))
    return _default_remediation_install_wait_attempts()


def _skip_mc_remediation(args) -> bool:
    if args is not None and getattr(args, "skip_mc_remediation", False):
        return True
    return os.environ.get("SKIP_MC_REMEDIATION", "").strip().lower() in ("1", "true", "yes")


def _mc_remediation_wait_sec(args) -> int:
    if args is not None:
        v = getattr(args, "mc_remediation_wait_sec", None)
        if v is not None:
            return max(0, int(v))
    raw = os.environ.get("MC_REMEDIATION_WAIT_SEC", "120")
    try:
        return max(0, int(raw))
    except ValueError:
        return 120


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name, str(default))
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def load_state(path: str = "config/sno-state.yaml") -> dict:
    """Load and lightly validate the desired-state YAML (single source of truth).

    Returns the parsed ``spec`` mapping, or raises ``InstallerError``. YAML is
    parsed with the project's PyYAML dependency; a missing file is a hard
    error so a typo in --state fails fast instead of silently defaulting.
    """
    from yaml import safe_load  # imported lazily: not needed except for --state

    p = Path(path)
    if not p.is_file():
        raise InstallerError(f"state file not found: {path}")
    try:
        data = safe_load(p.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - surface a clean installer error
        raise InstallerError(f"could not parse state file {path}: {exc}") from exc
    if not isinstance(data, dict) or "spec" not in data:
        raise InstallerError(f"state file {path} must contain a top-level 'spec' mapping")
    return data["spec"]


def resolve_state(args):
    """Merge the desired-state spec into the module-level DEFAULTS.

    Values flow through the existing ``_attr`` / env resolution paths: the state
    file wins over the built-in DEFAULTS, but process-environment overrides
    (OCP_VERSION, RELEASE_IMAGE, IDRAC_IP, IDRAC_USER, IDRAC_PW,
    IDRAC_DEPLOY_*_SEC, ...) still win over the state file — matching the Go
    installer's precedence. This is the only place that reads the state, so the
    rest of the installer (argparse defaults, runtime lookups) needs no change.

    ``None``/missing keys are left untouched so the built-in DEFAULTS survive a
    partial state file.
    """
    state_path = getattr(args, "state", None) or "config/sno-state.yaml"
    spec = load_state(state_path)

    def set_default(key, value):
        if value is not None:
            DEFAULTS[key] = value

    # spec.<openshift>
    ocp = spec.get("openshift", {})
    set_default("ocp_version", ocp.get("version"))
    # spec.<networking>.nodeIP -> cluster_ip (used when no kubeconfig is present)
    net = spec.get("networking", {})
    set_default("cluster_ip", net.get("nodeIP"))
    # spec.<idrac>
    idrac = spec.get("idrac", {})
    set_default("idrac_ip", idrac.get("host"))
    set_default("idrac_user", idrac.get("user"))
    # spec.<webcache>
    webcache = spec.get("webcache", {})
    set_default("remote_user", webcache.get("user"))
    set_default("remote_host", webcache.get("host"))
    set_default("remote_path", webcache.get("remotePath"))
    # spec.<installer>
    installer = spec.get("installer", {})
    set_default("workdir", installer.get("workDir"))
    set_default("src_dir", installer.get("srcDir"))
    set_default("installer", installer.get("installer"))

    # Process-environment OCP_VERSION wins over the state file. argparse already
    # captured args.ocp_version from the built-in default; env override must not
    # be shadowed by that captured value, so apply it here so both the state
    # file and any env override are honored in one place.
    env_ocp = os.environ.get("OCP_VERSION")
    if env_ocp:
        args.ocp_version = env_ocp
    return spec


def _api_ready_wait_sec(args=None) -> int:
    if args is not None:
        v = getattr(args, "api_ready_wait_sec", None)
        if v is not None:
            return max(0, int(v))
    # SNO MCO reboot + kube-apiserver bring-up often needs 10–20+ minutes.
    return _env_int("API_READY_WAIT_SEC", 1800)


def _api_ready_poll_sec(args=None) -> int:
    if args is not None:
        v = getattr(args, "api_ready_poll_sec", None)
        if v is not None:
            return max(1, int(v))
    return _env_int("API_READY_POLL_SEC", 15, minimum=1)


def _api_ready_settle_sec(args=None) -> int:
    if args is not None:
        v = getattr(args, "api_ready_settle_sec", None)
        if v is not None:
            return max(0, int(v))
    # After readyz flips to ok, give control-plane a short settle before
    # restarting openshift-install's ~40m cluster-init timer.
    return _env_int("API_READY_SETTLE_SEC", 90)


def _api_ready_stable_polls(args=None) -> int:
    if args is not None:
        v = getattr(args, "api_ready_stable_polls", None)
        if v is not None:
            return max(1, int(v))
    return _env_int("API_READY_STABLE_POLLS", 3, minimum=1)


def _kubeconfig_api_server(kubeconfig_path) -> str | None:
    path = Path(kubeconfig_path)
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = _API_SERVER_RE.search(text)
    if not match:
        return None
    return match.group(1).rstrip("/")


def _rendezvous_ip_from_workdir(workdir) -> str | None:
    agent = Path(workdir) / "agent-config.yaml"
    if not agent.is_file():
        return None
    try:
        text = agent.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = _RENDEZVOUS_IP_RE.search(text)
    if not match:
        return None
    return match.group(1).strip().strip("\"'")


def _warn_kubeconfig_dns(kubeconfig_path):
    """Warn loudly when the kubeconfig server hostname does not resolve locally.

    Day-2 tooling (``oc --kubeconfig``) resolves the server hostname; on
    hosts-file based labs a renamed cluster needs the new api.<name> entry
    added to /etc/hosts before those steps work. The installer's own probes
    fall back to the rendezvous IP, so this only bites the day-2 scripts.
    """
    server = _kubeconfig_api_server(kubeconfig_path)
    if not server:
        return
    host = urlparse(server).hostname
    if not host:
        return
    try:
        socket.gethostbyname(host)
    except OSError:
        ip = DEFAULTS.get("cluster_ip", "<node-ip>")
        print(f"WARNING: kubeconfig server hostname '{host}' does not resolve "
              "on this machine.", flush=True)
        print(f"Day-2 steps using oc will fail until it resolves. Add to "
              "/etc/hosts (needs root):", flush=True)
        print(f"    {ip} {host} "
              f"api-int.{host.split('.', 1)[1] if '.' in host else ''}".rstrip(),
              flush=True)


def _api_probe_targets(kubeconfig_path, workdir=None, args=None) -> list[str]:
    """HTTPS API base URLs to probe (kubeconfig server first, then node IP)."""
    targets = []
    server = _kubeconfig_api_server(kubeconfig_path)
    if server:
        targets.append(server)
    cluster_ip = None
    if workdir:
        cluster_ip = _rendezvous_ip_from_workdir(workdir)
    if not cluster_ip and args is not None:
        cluster_ip = getattr(args, "cluster_ip", None) or DEFAULTS.get("cluster_ip")
    if not cluster_ip:
        cluster_ip = DEFAULTS.get("cluster_ip")
    if cluster_ip:
        ip_url = f"https://{cluster_ip}:6443"
        if ip_url not in targets:
            targets.append(ip_url)
    return targets


def _tcp_connect_ok(host: str, port: int, timeout: float = 5.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _api_readyz_ok(server_url: str, timeout: float = 10.0) -> bool:
    """Return True when kube-apiserver /readyz responds OK (TLS verify skipped)."""
    url = server_url.rstrip("/") + "/readyz"
    ctx = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(url, context=ctx, timeout=timeout) as resp:
            code = getattr(resp, "status", resp.getcode())
            body = resp.read().decode("utf-8", errors="replace").strip().lower()
            return code == 200 and (body == "ok" or body.startswith("ok"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError):
        return False


def _any_api_ready(targets: list[str]) -> tuple[bool, str | None]:
    for target in targets:
        parsed = urlparse(target)
        host = parsed.hostname
        port = parsed.port or 6443
        if host and not _tcp_connect_ok(host, port):
            continue
        if _api_readyz_ok(target):
            return True, target
    return False, None


def _install_log_suggests_api_outage(workdir) -> bool:
    log = Path(workdir) / ".openshift_install.log"
    if not log.is_file():
        return False
    try:
        # Tail last ~64KiB — enough for recent reflector / dial errors.
        with log.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 65536), os.SEEK_SET)
            tail = fh.read().decode("utf-8", errors="replace").lower()
    except OSError:
        return False
    return any(marker in tail for marker in _API_OUTAGE_MARKERS)


def wait_for_api_ready(kubeconfig_path, workdir=None, args=None, *, label="API") -> bool:
    """Block until kube-apiserver /readyz is stably reachable.

    Used between install-complete retries so a SNO MCO reboot (no route to host /
    connection refused) does not immediately burn another ~40m wait-for window.

    Returns True if ready (or wait disabled); False if timeout exhausted.
    """
    timeout = _api_ready_wait_sec(args)
    if timeout <= 0:
        print(f"  Skipping {label} readiness wait (API_READY_WAIT_SEC=0).", flush=True)
        return True

    poll = _api_ready_poll_sec(args)
    settle = _api_ready_settle_sec(args)
    stable_needed = _api_ready_stable_polls(args)
    targets = _api_probe_targets(kubeconfig_path, workdir=workdir, args=args)
    if not targets:
        print(f"  WARNING: no {label} probe targets; skipping readiness wait.", flush=True)
        return True

    print(
        f"Waiting up to {timeout}s for {label} readiness "
        f"(poll={poll}s settle={settle}s stable={stable_needed}; targets={', '.join(targets)}) ...",
        flush=True,
    )
    deadline = time.monotonic() + timeout
    stable = 0
    last_ok = None
    while time.monotonic() < deadline:
        ok, which = _any_api_ready(targets)
        if ok:
            stable += 1
            last_ok = which
            print(f"  [{stable}/{stable_needed}] {label} ready via {which}", flush=True)
            if stable >= stable_needed:
                if settle > 0:
                    print(
                        f"  {label} stable; settling {settle}s before continuing "
                        "(avoids restarting wait-for during post-reboot flap) ...",
                        flush=True,
                    )
                    time.sleep(settle)
                print(f"  {label} readiness gate passed ({last_ok}).", flush=True)
                return True
        else:
            if stable:
                print(
                    f"  {label} became unreachable again after {stable} ok poll(s); "
                    "resetting stability counter (likely node reboot / apiserver restart).",
                    flush=True,
                )
            stable = 0
            remaining = int(max(0, deadline - time.monotonic()))
            print(f"  {label} not ready yet ({remaining}s left) ...", flush=True)
        time.sleep(poll)

    print(f"  WARNING: timed out waiting for {label} readiness.", flush=True)
    return False


_MCO_NS = "openshift-machine-config-operator"
_MCP_MASTER = "master"
_MCD_LABEL = "k8s-app=machine-config-daemon"
_MCD_ISSUE_MARKERS = (
    "machine-config-daemon/currentconfig",
    "/etc/machine-config-daemon/currentconfig",
    "currentconfig: no such file",
    "MachineConfigPool master is not ready",
    "syncRequiredMachineConfigPools",
    "current config on disk during bootstrap",
)
_NODE_REPORTING_RE = re.compile(
    r"Node\s+([a-zA-Z0-9.-]+)\s+is\s+reporting",
    re.IGNORECASE,
)
_WLP_PATH = "/etc/kubernetes/openshift-workload-pinning"


def _oc_env(kubeconfig: str) -> dict:
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    return env


def _oc_run(kubeconfig, *oc_args, check=False, capture=True, timeout=None):
    cmd = ["oc", *oc_args]
    print(f"  > {' '.join(cmd)}")
    return subprocess.run(
        cmd,
        env=_oc_env(kubeconfig),
        check=check,
        capture_output=capture,
        text=True,
        timeout=timeout,
    )


def _oc_json(kubeconfig, *oc_args):
    result = _oc_run(kubeconfig, *oc_args, "-o", "json")
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def _machine_config_diagnostic_text(kubeconfig) -> str:
    parts = []
    co = _oc_json(kubeconfig, "get", "clusteroperator", "machine-config")
    if co:
        for cond in co.get("status", {}).get("conditions", []):
            parts.append(str(cond.get("message", "")))
            parts.append(str(cond.get("reason", "")))
    mcp = _oc_json(kubeconfig, "get", "machineconfigpool", _MCP_MASTER)
    if mcp:
        for cond in mcp.get("status", {}).get("conditions", []):
            parts.append(str(cond.get("message", "")))
            parts.append(str(cond.get("reason", "")))
    return "\n".join(parts)


def _matches_mcd_issue(text: str) -> bool:
    t = text.lower()
    if "currentconfig" in t and "no such file" in t:
        return True
    if "bootstrap" in t and "currentconfig" in t:
        return True
    for marker in _MCD_ISSUE_MARKERS:
        if marker.lower() in t:
            return True
    return False


def _co_machine_config_degraded(kubeconfig) -> bool:
    co = _oc_json(kubeconfig, "get", "clusteroperator", "machine-config")
    if not co:
        return False
    for cond in co.get("status", {}).get("conditions", []):
        if cond.get("type") == "Degraded" and cond.get("status") == "True":
            return True
    return False


def _mcp_master_needs_work(kubeconfig) -> bool:
    mcp = _oc_json(kubeconfig, "get", "machineconfigpool", _MCP_MASTER)
    if not mcp:
        return False
    st = mcp.get("status") or {}
    for key in ("unavailableMachineCount", "degradedMachineCount"):
        val = st.get(key)
        if val not in (None, 0):
            return True
    for cond in st.get("conditions", []):
        if cond.get("type") == "Degraded" and cond.get("status") == "True":
            return True
        if cond.get("type") == "Updated" and cond.get("status") != "True":
            return True
    return False


def _mcp_master_updated(kubeconfig) -> bool:
    mcp = _oc_json(kubeconfig, "get", "machineconfigpool", _MCP_MASTER)
    if not mcp:
        return False
    st = mcp.get("status") or {}
    if st.get("degradedMachineCount") not in (None, 0):
        return False
    for cond in st.get("conditions", []):
        if cond.get("type") == "Updated" and cond.get("status") == "True":
            return True
    total = st.get("machineCount")
    updated = st.get("updatedMachineCount")
    return total is not None and updated == total


def _master_node_names(kubeconfig) -> list:
    data = _oc_json(
        kubeconfig,
        "get",
        "nodes",
        "-l",
        "node-role.kubernetes.io/master=",
    )
    if not data:
        return []
    names = []
    for item in data.get("items", []):
        name = item.get("metadata", {}).get("name")
        if name and name not in names:
            names.append(name)
    return names


def _parse_node_names_from_messages(text: str) -> list:
    found = _NODE_REPORTING_RE.findall(text)
    out = []
    for name in found:
        if name not in out:
            out.append(name)
    return out


def _machineconfig_exists(kubeconfig, name: str) -> bool:
    if not name:
        return False
    result = _oc_run(kubeconfig, "get", "machineconfig", name)
    return result.returncode == 0


def _pool_rendered_config(kubeconfig) -> str | None:
    mcp = _oc_json(kubeconfig, "get", "machineconfigpool", _MCP_MASTER)
    if not mcp:
        return None
    name = (mcp.get("spec") or {}).get("configuration", {}).get("name")
    return name if name else None


def _align_node_mc_annotations(kubeconfig, node: str, rendered: str) -> bool:
    node_obj = _oc_json(kubeconfig, "get", "node", node)
    if not node_obj:
        return False
    ann = (node_obj.get("metadata") or {}).get("annotations") or {}
    cur = ann.get("machineconfiguration.openshift.io/currentConfig", "")
    des = ann.get("machineconfiguration.openshift.io/desiredConfig", "")
    need = cur != rendered or des != rendered
    if cur and not _machineconfig_exists(kubeconfig, cur):
        print(f"  Node {node} references missing MachineConfig: currentConfig={cur}")
        need = True
    if not need:
        return False
    print(f"  Aligning node {node} MachineConfig annotations to {rendered}")
    result = _oc_run(
        kubeconfig,
        "annotate",
        "node",
        node,
        f"machineconfiguration.openshift.io/currentConfig={rendered}",
        f"machineconfiguration.openshift.io/desiredConfig={rendered}",
        "--overwrite",
    )
    return result.returncode == 0


def _workload_pinning_bytes(kubeconfig, rendered: str) -> bytes | None:
    mc = _oc_json(kubeconfig, "get", "machineconfig", rendered)
    if not mc:
        return None
    for fspec in (mc.get("spec") or {}).get("config", {}).get("storage", {}).get("files", []):
        if fspec.get("path") != _WLP_PATH:
            continue
        source = (fspec.get("contents") or {}).get("source", "")
        prefix = "data:text/plain;charset=utf-8;base64,"
        if not source.startswith(prefix):
            return None
        try:
            return base64.b64decode(source[len(prefix):])
        except (ValueError, TypeError):
            return None
    return None


def _sync_workload_pinning(kubeconfig, node: str, rendered: str) -> bool:
    content = _workload_pinning_bytes(kubeconfig, rendered)
    if content is None:
        return False
    b64 = base64.b64encode(content).decode("ascii")
    script = (
        f"echo {b64} | base64 -d > {_WLP_PATH} && "
        f"chmod 644 {_WLP_PATH}"
    )
    print(f"  Syncing {_WLP_PATH} on {node} from {rendered}")
    try:
        result = _oc_run(
            kubeconfig,
            "debug",
            f"node/{node}",
            "--",
            "chroot",
            "/host",
            "sh",
            "-c",
            script,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        print(
            f"  WARNING: oc debug timed out syncing {_WLP_PATH} on {node}; "
            "continuing with annotation/CSR/MCD remediation.",
            flush=True,
        )
        return False
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "").strip()
        print(f"  WARNING: workload-pinning sync failed on {node}: {err}", flush=True)
        return False
    return True


def _should_sync_workload_pinning(node_obj: dict, fix_wlp: bool) -> bool:
    if fix_wlp:
        return True
    ann = (node_obj.get("metadata") or {}).get("annotations") or {}
    reason = ann.get("machineconfiguration.openshift.io/reason", "")
    markers = ("openshift-workload-pinning", "current config on disk during bootstrap")
    return any(m in reason for m in markers)


def _clear_stale_node_mc_state(kubeconfig, node: str, rendered: str) -> bool:
    node_obj = _oc_json(kubeconfig, "get", "node", node)
    if not node_obj:
        return False
    ann = (node_obj.get("metadata") or {}).get("annotations") or {}
    state = ann.get("machineconfiguration.openshift.io/state", "")
    reason = ann.get("machineconfiguration.openshift.io/reason", "")
    cur = ann.get("machineconfiguration.openshift.io/currentConfig", "")
    if state != "Degraded" and "currentconfig" not in reason.lower():
        return False
    if cur != rendered or not _mcp_master_updated(kubeconfig):
        return False
    print(f"  Clearing stale MachineConfig Degraded state on {node}")
    result = _oc_run(
        kubeconfig,
        "annotate",
        "node",
        node,
        "machineconfiguration.openshift.io/reason-",
        "machineconfiguration.openshift.io/state=Done",
        "--overwrite",
    )
    return result.returncode == 0


def _pending_csr_names(kubeconfig) -> list:
    data = _oc_json(kubeconfig, "get", "csr")
    if not data:
        return []
    pending = []
    for item in data.get("items", []):
        meta = item.get("metadata") or {}
        name = meta.get("name")
        if not name:
            continue
        approved = any(
            c.get("type") == "Approved" and c.get("status") == "True"
            for c in (item.get("status") or {}).get("conditions", [])
        )
        if not approved:
            pending.append(name)
    return pending


def _approve_pending_csrs(kubeconfig) -> int:
    pending = _pending_csr_names(kubeconfig)
    if not pending:
        return 0
    print(f"  Approving {len(pending)} pending CSR(s) ...")
    result = _oc_run(
        kubeconfig,
        "adm",
        "certificate",
        "approve",
        *pending,
    )
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "").strip()
        print(f"  WARNING: CSR approval failed: {err}", flush=True)
        return 0
    return len(pending)


def _restart_mcd_pods(kubeconfig, nodes: list) -> int:
    restarted = 0
    for node in nodes:
        pods = _oc_json(
            kubeconfig,
            "get",
            "pods",
            "-n",
            _MCO_NS,
            "-l",
            _MCD_LABEL,
            "--field-selector",
            f"spec.nodeName={node}",
        )
        if not pods:
            continue
        for pod in pods.get("items", []):
            meta = pod.get("metadata") or {}
            name = meta.get("name")
            if not name:
                continue
            phase = (pod.get("status") or {}).get("phase", "")
            extra = ["--grace-period=0", "--force"] if phase == "Terminating" else []
            print(f"  Restarting MCD pod {name} on {node}")
            result = _oc_run(
                kubeconfig,
                "delete",
                "pod",
                name,
                "-n",
                _MCO_NS,
                *extra,
                "--wait=false",
            )
            if result.returncode == 0:
                restarted += 1
    return restarted


def _wait_machine_config_recovery(kubeconfig, timeout_sec: int) -> None:
    if timeout_sec <= 0:
        return
    print(f"  Waiting up to {timeout_sec}s for machine-config to recover ...", flush=True)
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if not _co_machine_config_degraded(kubeconfig) and not _mcp_master_needs_work(kubeconfig):
            print("  machine-config ClusterOperator and master pool look healthy.", flush=True)
            return
        time.sleep(15)
    print("  WARNING: machine-config still not fully healthy after remediation wait.", flush=True)


def maybe_remediate_machine_config(kubeconfig_path, args=None) -> bool:
    """Remediate stuck machine-config during install waits (best-effort).

    Aligns stale node annotations, approves pending CSRs, syncs workload-pinning,
    clears stale Degraded node state, and restarts machine-config-daemon pods.
    Returns True if any remediation action ran.
    """
    if _skip_mc_remediation(args):
        return False

    kubeconfig = str(Path(kubeconfig_path).resolve())
    if not Path(kubeconfig).is_file():
        return False
    if not shutil.which("oc"):
        print("  WARNING: oc not in PATH; skipping machine-config remediation.", flush=True)
        return False

    blob = _machine_config_diagnostic_text(kubeconfig)
    if not _matches_mcd_issue(blob):
        return False
    if not (_co_machine_config_degraded(kubeconfig) or _mcp_master_needs_work(kubeconfig)):
        return False

    rendered = _pool_rendered_config(kubeconfig)
    if not rendered:
        print("  WARNING: could not read machineconfigpool/master rendered config.", flush=True)
        return False
    if not _machineconfig_exists(kubeconfig, rendered):
        print(
            f"  WARNING: rendered MachineConfig {rendered} not found; "
            "skipping node annotation remediation.",
            flush=True,
        )
        rendered = None

    nodes = _parse_node_names_from_messages(blob) or _master_node_names(kubeconfig)
    if not nodes:
        print("  WARNING: could not determine master node name for MCO remediation.", flush=True)
        return False

    print(SEPARATOR)
    print("[MCO remediation] Stuck machine-config detected; applying recovery steps ...")
    print(SEPARATOR)

    acted = False
    fix_wlp = os.environ.get("FIX_WORKLOAD_PINNING", "1").strip().lower() not in ("0", "false", "no")

    n_csr = _approve_pending_csrs(kubeconfig)
    acted = acted or n_csr > 0

    if rendered:
        for node in nodes:
            if _align_node_mc_annotations(kubeconfig, node, rendered):
                acted = True
            node_obj = _oc_json(kubeconfig, "get", "node", node)
            if node_obj and _should_sync_workload_pinning(node_obj, fix_wlp):
                if _workload_pinning_bytes(kubeconfig, rendered) is not None:
                    if _sync_workload_pinning(kubeconfig, node, rendered):
                        acted = True

    n_mcd = _restart_mcd_pods(kubeconfig, nodes)
    acted = acted or n_mcd > 0

    if rendered:
        for node in nodes:
            if _clear_stale_node_mc_state(kubeconfig, node, rendered):
                acted = True

    if acted:
        _wait_machine_config_recovery(kubeconfig, _mc_remediation_wait_sec(args))
    else:
        print("  (no machine-config remediation actions were applied)", flush=True)

    print(SEPARATOR)
    return acted


def _timing_seconds(env_key: str, default: int) -> int:
    """Parse non-negative sleep duration from env; invalid or empty → default."""
    raw = os.environ.get(env_key, "").strip()
    if not raw:
        return max(0, int(default))
    try:
        return max(0, int(raw))
    except ValueError:
        return max(0, int(default))


def _timing_pause(description: str, env_key: str, default_seconds: int) -> None:
    secs = _timing_seconds(env_key, default_seconds)
    if secs <= 0:
        return
    print(f"Waiting {secs}s ({description}); env={env_key} ...", flush=True)
    time.sleep(secs)


def _agent_iso_http_url(args):
    u = getattr(args, "iso_url", None)
    if u:
        return u
    remote_host = _attr(args, "remote_host")
    return f"http://{remote_host}:8080/OSs/agent.x86_64.iso"


def _probe_agent_iso_http(url: str) -> None:
    """Confirm the BMC will get a sane HTTP response when fetching the mounted ISO."""
    req = urllib.request.Request(url)
    req.add_header("Range", "bytes=0-0")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            code = getattr(resp, "status", resp.getcode())
            if code not in (200, 206):
                raise InstallerError(f"ISO HTTP probe failed: {url} HTTP {code}")
            resp.read(1)
        print(f"  ISO HTTP probe OK (range GET): {url}")
    except Exception as e:
        raise InstallerError(f"ISO HTTP probe failed for {url}: {e}") from e


class InstallerError(Exception):
    """Raised when an installation step fails."""


# ---------------------------------------------------------------------------
# Lazy sushy import — non-iDRAC commands work without sushy installed
# ---------------------------------------------------------------------------

_sushy_module = None


def _get_sushy():
    global _sushy_module
    if _sushy_module is None:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        import sushy
        _sushy_module = sushy
    return _sushy_module


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _attr(args, name):
    val = getattr(args, name, None)
    if val is None:
        return DEFAULTS.get(name)
    return val


def run_cmd(cmd, check=True, capture=False):
    if isinstance(cmd, str):
        cmd = cmd.split()
    print(f"  > {' '.join(cmd)}")
    kwargs = {}
    if capture:
        kwargs.update(capture_output=True, text=True)
    result = subprocess.run(cmd, check=check, **kwargs)
    return result


def decrypt_password(enc_file="idrac_pw.enc", passphrase=None):
    enc_path = Path(enc_file)
    if not enc_path.exists():
        raise InstallerError(f"{enc_file} not found")
    if passphrase is None:
        passphrase = getpass.getpass("Enter passphrase to decrypt iDRAC password: ")
    # Try pbkdf2 first (modern openssl 3.x), fall back to legacy derivation
    for extra_flags in (["-pbkdf2"], []):
        result = subprocess.run(
            ["openssl", "enc", "-aes-256-cbc", "-d", *extra_flags,
             "-in", str(enc_path), "-pass", f"pass:{passphrase}"],
            capture_output=True, text=True,
        )
        if result.returncode == 0:
            break
    if result.returncode != 0:
        raise InstallerError("Decrypt failed (wrong passphrase or corrupt file)")
    return result.stdout.strip()


def resolve_password(args):
    pw = getattr(args, "password", None) or os.environ.get("IDRAC_PW", "")
    if pw:
        return pw
    enc_file = Path("idrac_pw.enc")
    if enc_file.exists():
        return decrypt_password(str(enc_file))
    raise InstallerError(
        "No iDRAC password: set IDRAC_PW env, use --password, or provide idrac_pw.enc"
    )


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------

def check_command(name):
    return shutil.which(name) is not None


def ensure_sushy():
    try:
        __import__("sushy")
        __import__("sushy_oem_idrac")
        print("  sushy + sushy-oem-idrac: OK")
        return True
    except ImportError:
        pass
    print("  Installing sushy and sushy-oem-idrac ...")
    result = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--quiet", "sushy", "sushy-oem-idrac"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"  ERROR: pip install failed: {result.stderr}", file=sys.stderr)
        return False
    try:
        __import__("sushy")
        __import__("sushy_oem_idrac")
        print("  sushy + sushy-oem-idrac: installed OK")
        return True
    except ImportError:
        print("  ERROR: sushy still not importable after install.", file=sys.stderr)
        return False


def ensure_nmstatectl():
    if check_command("nmstatectl"):
        print("  nmstatectl: OK")
        return True
    os_id, os_like = _os_id_like()
    install_cmd = None
    rpm_families = ("fedora", "rhel", "centos", "rocky", "alma", "ol")
    deb_families = ("debian", "ubuntu")
    if os_id in rpm_families or any(f in os_like for f in rpm_families):
        install_cmd = ["dnf", "install", "-y", "nmstate"]
    elif os_id in deb_families or any(f in os_like for f in deb_families):
        install_cmd = ["apt-get", "install", "-y", "nmstate"]
    if install_cmd is None:
        print(f"  ERROR: Cannot auto-install nmstate (ID={os_id}).", file=sys.stderr)
        return False
    if os.getuid() != 0:
        install_cmd = ["sudo"] + install_cmd
    if "apt-get" in install_cmd:
        update_cmd = (["sudo"] if os.getuid() != 0 else []) + ["apt-get", "update", "-qq"]
        subprocess.run(update_cmd, capture_output=True, text=True)
    print(f"  Installing nmstate ...")
    result = subprocess.run(install_cmd, capture_output=True, text=True)
    if result.returncode != 0 and "apt-get" in install_cmd:
        # On Debian/Ubuntu nmstate often not in repo; try pip (e.g. into .venv)
        print("  apt nmstate failed, trying pip install nmstate ...")
        pip_result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "nmstate"],
            capture_output=True, text=True,
        )
        if pip_result.returncode == 0:
            bindir = str(Path(sys.executable).resolve().parent)
            os.environ["PATH"] = bindir + os.pathsep + os.environ.get("PATH", "")
            if check_command("nmstatectl"):
                print("  nmstatectl: installed OK (via pip)")
                return True
        print("  ERROR: nmstate install failed (apt and pip).", file=sys.stderr)
        return False
    if result.returncode != 0:
        print(f"  ERROR: nmstate install failed.", file=sys.stderr)
        return False
    if check_command("nmstatectl"):
        print("  nmstatectl: installed OK")
        return True
    print("  ERROR: nmstatectl still not in PATH.", file=sys.stderr)
    return False


def _os_id_like():
    """Return (os_id, os_like) from /etc/os-release."""
    os_id, os_like = "", ""
    os_release = Path("/etc/os-release")
    if os_release.exists():
        for line in os_release.read_text().splitlines():
            if line.startswith("ID="):
                os_id = line.split("=", 1)[1].strip('"')
            elif line.startswith("ID_LIKE="):
                os_like = line.split("=", 1)[1].strip('"')
    return os_id, os_like


def ensure_sshpass():
    """Install sshpass if missing (Debian/Ubuntu/RHEL/Fedora)."""
    if check_command("sshpass"):
        print("  sshpass: OK")
        return True
    os_id, os_like = _os_id_like()
    install_cmd = None
    rpm_families = ("fedora", "rhel", "centos", "rocky", "alma", "ol")
    deb_families = ("debian", "ubuntu")
    if os_id in rpm_families or any(f in os_like for f in rpm_families):
        install_cmd = ["dnf", "install", "-y", "sshpass"]
    elif os_id in deb_families or any(f in os_like for f in deb_families):
        install_cmd = ["apt-get", "install", "-y", "sshpass"]
    if install_cmd is None:
        print("  ERROR: Cannot auto-install sshpass (install manually or use supported OS).", file=sys.stderr)
        return False
    if os.getuid() != 0:
        install_cmd = ["sudo"] + install_cmd
    if "apt-get" in install_cmd:
        update_cmd = (["sudo"] if os.getuid() != 0 else []) + ["apt-get", "update", "-qq"]
        subprocess.run(update_cmd, capture_output=True, text=True)
    print("  Installing sshpass ...")
    result = subprocess.run(install_cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print("  ERROR: sshpass install failed.", file=sys.stderr)
        return False
    if check_command("sshpass"):
        print("  sshpass: installed OK")
        return True
    print("  ERROR: sshpass still not in PATH.", file=sys.stderr)
    return False


def cmd_preflight(args):
    print("Checking prerequisites ...")
    ok = True
    if not ensure_sushy():
        ok = False
    if not ensure_nmstatectl():
        ok = False
    # sshpass is the only prerequisite that is optional: it is only needed for
    # the non-interactive ssh-copy-id to the webcache host. When it cannot be
    # installed in a rootless environment, warn and continue so the rest of the
    # install can still run (e.g. once the key is pre-staged).
    if not ensure_sshpass():
        print("  WARNING: sshpass unavailable; non-interactive webcache key "
              "copy will fail unless the key is pre-staged.", file=sys.stderr)
    for tool in ("oc", "openssl"):
        if check_command(tool):
            print(f"  {tool}: OK")
        else:
            print(f"  {tool}: NOT FOUND", file=sys.stderr)
            ok = False
    if ok:
        print("All prerequisites satisfied.")
    else:
        raise InstallerError("Some prerequisites are missing")


# ---------------------------------------------------------------------------
# SSH key
# ---------------------------------------------------------------------------

def _probe_passwordless_ssh(remote_user: str, remote_host: str) -> bool:
    """True when BatchMode SSH to the webcache host already works (key installed)."""
    result = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
         "-o", "StrictHostKeyChecking=accept-new",
         f"{remote_user}@{remote_host}", "true"],
        capture_output=True, text=True,
    )
    return result.returncode == 0


def cmd_ensure_ssh_key(args):
    ssh_pub = Path(_attr(args, "ssh_key"))
    ssh_priv = ssh_pub.parent / ssh_pub.stem

    if not ssh_pub.exists():
        print(f"Generating SSH key at {ssh_pub} ...")
        run_cmd(["ssh-keygen", "-t", "ed25519", "-f", str(ssh_priv), "-N", "", "-q"])
        print("  SSH key generated.")
    else:
        print(f"SSH key exists: {ssh_pub}")

    remote_user = _attr(args, "remote_user")
    remote_host = _attr(args, "remote_host")
    # Passwordless-first: when the runner (e.g. rock@192.168.1.21) already has
    # a key accepted on the webcache host (midu@192.168.1.22), there is
    # nothing to do. Only fall back to ssh-copy-id / sshpass (WEBCACHE_PW,
    # never the iDRAC password) for first-time exchange. Keys live in
    # authorized_keys, so this survives reboot of both hosts.
    if _probe_passwordless_ssh(remote_user, remote_host):
        print(f"  Passwordless SSH to {remote_user}@{remote_host} already works.")
    else:
        pw = os.environ.get("WEBCACHE_PW", "")
        print(f"Copying SSH key to {remote_user}@{remote_host} ...")
        try:
            if pw and check_command("sshpass"):
                run_cmd([
                    "sshpass", "-p", pw, "ssh-copy-id", "-i", str(ssh_pub),
                    "-o", "StrictHostKeyChecking=accept-new",
                    f"{remote_user}@{remote_host}",
                ])
            else:
                run_cmd([
                    "ssh-copy-id", "-i", str(ssh_pub),
                    "-o", "StrictHostKeyChecking=accept-new",
                    "-o", "BatchMode=yes", f"{remote_user}@{remote_host}",
                ])
        except Exception:
            raise InstallerError(
                f"SSH key exchange to {remote_user}@{remote_host} failed. "
                "Install the public key manually (ssh-copy-id) or set "
                "WEBCACHE_PW, then re-run ensure-ssh-key."
            ) from None
        print("  SSH key copied.")

    # Reinstalls rotate the SNO host key; drop stale known_hosts entries so
    # post-failure diagnostics (SSH from webcache → node) keep working.
    cluster_ip = _attr(args, "cluster_ip") or DEFAULTS.get("cluster_ip")
    if cluster_ip:
        _forget_ssh_host_key(cluster_ip)
        _forget_remote_ssh_host_key(remote_user, remote_host, cluster_ip)


def _forget_ssh_host_key(host: str) -> None:
    known = Path.home() / ".ssh" / "known_hosts"
    if not known.is_file():
        return
    print(f"Removing stale local known_hosts entry for {host} ...")
    subprocess.run(
        ["ssh-keygen", "-f", str(known), "-R", host],
        check=False,
        capture_output=True,
        text=True,
    )


def _forget_remote_ssh_host_key(remote_user: str, remote_host: str, host: str) -> None:
    print(f"Removing stale known_hosts entry for {host} on {remote_user}@{remote_host} ...")
    result = subprocess.run(
        [
            "ssh",
            "-o", "StrictHostKeyChecking=no",
            "-o", "BatchMode=yes",
            f"{remote_user}@{remote_host}",
            f"ssh-keygen -R {host} >/dev/null 2>&1 || true",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(
            f"  WARNING: could not clear remote known_hosts for {host} "
            f"(exit {result.returncode}); diagnostics SSH may warn on host-key change.",
            flush=True,
        )
    else:
        print(f"  Cleared {host} from {remote_host} known_hosts.")


# ---------------------------------------------------------------------------
# Extract openshift-install
# ---------------------------------------------------------------------------

def _resolve_release_image(args) -> str:
    """Return the release image to extract openshift-install from.

    An explicit override (--release-image / RELEASE_IMAGE) wins and is used as-is,
    which allows pre-GA / mirrored / CI images that do not follow the public quay
    tag pattern. Otherwise the image is built from the (validated) OCP version, e.g.
    5.0.0-ec.6 -> quay.io/openshift-release-dev/ocp-release:5.0.0-ec.6-x86_64.
    """
    override = getattr(args, "release_image", None) or os.environ.get("RELEASE_IMAGE")
    if override:
        return override.strip()

    ocp_version = _attr(args, "ocp_version")
    if not _OCP_VERSION_RE.match(str(ocp_version)):
        raise InstallerError(
            f"Invalid OCP version {ocp_version!r}: expected X.Y.Z with an optional "
            "-ec.N / -fc.N / -rc.N suffix (e.g. 5.0.0-ec.6, 4.18.6). "
            "For a non-standard image use --release-image / RELEASE_IMAGE."
        )
    return f"quay.io/openshift-release-dev/ocp-release:{ocp_version}-x86_64"


def cmd_extract_installer(args):
    registry_auth = _attr(args, "registry_auth")

    if not Path(registry_auth).exists():
        raise InstallerError(f"Registry auth not found: {registry_auth}")

    release_image = _resolve_release_image(args)
    print(f"Getting release digest for {release_image} ...")

    result = run_cmd(
        ["oc", "adm", "release", "info", release_image,
         "--registry-config", registry_auth],
        capture=True,
    )

    digest = None
    for line in result.stdout.splitlines():
        if "Pull From:" in line:
            digest = line.split()[-1]
            break
    if not digest:
        raise InstallerError("Could not parse release digest from oc output")

    print(f"  RELEASE_DIGEST={digest}")
    print(SEPARATOR)
    print("Extracting openshift-install ...")
    run_cmd([
        "oc", "adm", "release", "extract", "-a", registry_auth,
        "--command=openshift-install", digest,
    ])
    print("  openshift-install extracted.")


# ---------------------------------------------------------------------------
# Config preparation
# ---------------------------------------------------------------------------

def template_install_config(src, dst, registry_auth_path, ssh_key_path):
    with open(registry_auth_path) as f:
        pull_secret = json.dumps(json.load(f))
    pull_secret_escaped = pull_secret.replace("'", "''")
    ssh_key = Path(ssh_key_path).read_text().strip()

    content = Path(src).read_text()
    content = content.replace('{"auths":{<pull_secret>}}', pull_secret_escaped)
    content = content.replace("ssh-ed25519 <ssh_key> <user>@<host>", ssh_key)
    Path(dst).write_text(content)


def cmd_prepare_configs(args):
    workdir = Path(_attr(args, "workdir"))
    src_dir = Path(_attr(args, "src_dir"))
    registry_auth = _attr(args, "registry_auth")
    ssh_key = _attr(args, "ssh_key")

    for required in [
        src_dir / "openshift",
        src_dir / "agent-config.yaml",
        src_dir / "install-config.yaml",
    ]:
        if not required.exists():
            raise InstallerError(f"Required source not found: {required}")
    if not Path(registry_auth).exists():
        raise InstallerError(f"Registry auth not found: {registry_auth}")

    # Guard: agent-config.yaml must NOT use 192.168.1.1 as DNS server.
    # In this air-gapped environment 192.168.1.1 cannot resolve
    # cluster-internal names (api.sno..., api-int.sno..., *.apps.sno...).
    # The DNS server must be 192.168.1.22 (local dnsmasq) so the agent ISO
    # can reach the rendezvous host / assisted-service API during install.
    agent_cfg = src_dir / "agent-config.yaml"
    if agent_cfg.exists():
        agent_cfg_text = agent_cfg.read_text()
        in_dns_resolver = False
        for line in agent_cfg_text.splitlines():
            stripped = line.strip()
            if stripped.startswith("dns-resolver:"):
                in_dns_resolver = True
            elif in_dns_resolver and stripped and not stripped.startswith(" "):
                in_dns_resolver = False
            elif in_dns_resolver and "- 192.168.1.1" in stripped:
                raise InstallerError(
                    "agent-config.yaml dns-resolver.server is 192.168.1.1, which "
                    "cannot resolve cluster-internal names in this air-gapped "
                    "environment. Set it to 192.168.1.22 (local dnsmasq) instead, "
                    "then rebuild the agent ISO (make build-iso)."
                )

    if workdir.exists():
        print(f"Cleaning {workdir} ...")
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    print(f"Copying {src_dir}/openshift -> {workdir}/openshift ...")
    shutil.copytree(src_dir / "openshift", workdir / "openshift")

    print("Copying agent-config.yaml ...")
    shutil.copy2(src_dir / "agent-config.yaml", workdir / "agent-config.yaml")

    print("Templating install-config.yaml ...")
    template_install_config(
        src_dir / "install-config.yaml",
        workdir / "install-config.yaml",
        registry_auth,
        ssh_key,
    )
    print(f"  Templated {workdir}/install-config.yaml with pullSecret and sshKey.")


# ---------------------------------------------------------------------------
# Build ISO
# ---------------------------------------------------------------------------

def _sha256_file(path: Path) -> str:
    """Streaming SHA-256 of a (potentially ~850 MB) ISO."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _iso_sidecar_path(workdir: Path) -> Path:
    return workdir / ".agent-iso.sha256"


def _write_iso_sidecar(workdir: Path, iso_path: Path, digest: str) -> None:
    # sha256sum -c format: "<hash>  <basename>"
    _iso_sidecar_path(workdir).write_text(f"{digest}  {iso_path.name}\n", encoding="utf-8")


def _remote_verify_iso(args) -> None:
    """Verify the webcache copy against the build-time SHA-256 sidecar.

    This is the pre-iDRAC integrity gate: a truncated/corrupt SCP must
    abort the install before the VirtualCD mounts the ISO. The ISO has
    no upstream cryptographic signature, so the build-time digest is
    the signature of record.
    """
    remote_user = _attr(args, "remote_user")
    remote_host = _attr(args, "remote_host")
    remote_path = _attr(args, "remote_path")
    result = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
         "-o", "StrictHostKeyChecking=accept-new",
         f"{remote_user}@{remote_host}",
         f"cd {remote_path} && sha256sum -c agent.x86_64.iso.sha256"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise InstallerError(
            f"ISO signature verification failed on {remote_user}@{remote_host}: "
            f"{result.stdout.strip()} {result.stderr.strip()}"
        )
    print(f"  ISO signature OK on {remote_user}@{remote_host}: {result.stdout.strip()}")


def cmd_verify_iso(args):
    """Standalone verify-iso: build-time digest vs webcache copy (pre-iDRAC gate)."""
    workdir = Path(_attr(args, "workdir"))
    iso_path = workdir / "agent.x86_64.iso"
    if not iso_path.exists():
        raise InstallerError(f"ISO not found: {iso_path}")
    sidecar = _iso_sidecar_path(workdir)
    if sidecar.exists():
        expected = sidecar.read_text(encoding="utf-8").split()[0]
    else:
        expected = _sha256_file(iso_path)
    print(f"Local ISO SHA-256: {expected}")
    _remote_verify_iso(args)
    print("ISO signature verified on webcache host.")


def cmd_build_iso(args):
    workdir = _attr(args, "workdir")
    installer = _attr(args, "installer")

    if not Path(installer).exists():
        raise InstallerError(f"Installer not found: {installer}")

    print("Building agent ISO ...")
    print(SEPARATOR)
    run_cmd([installer, "agent", "create", "image", "--dir", workdir, "--log-level", "debug"])
    print(SEPARATOR)

    iso_path = Path(workdir) / "agent.x86_64.iso"
    if iso_path.exists():
        size_mb = iso_path.stat().st_size / (1024 * 1024)
        digest = _sha256_file(iso_path)
        _write_iso_sidecar(Path(workdir), iso_path, digest)
        print(f"  ISO created: {iso_path} ({size_mb:.1f} MB)")
        print(f"  ISO SHA-256: {digest}")
    else:
        raise InstallerError(f"ISO not found after build: {iso_path}")


# ---------------------------------------------------------------------------
# Copy ISO to webcache
# ---------------------------------------------------------------------------

def cmd_copy_iso(args):
    workdir = Path(_attr(args, "workdir"))
    remote_user = _attr(args, "remote_user")
    remote_host = _attr(args, "remote_host")
    remote_path = _attr(args, "remote_path")

    iso_path = workdir / "agent.x86_64.iso"
    if not iso_path.exists():
        raise InstallerError(f"ISO not found: {iso_path}")

    sidecar = _iso_sidecar_path(workdir)
    if not sidecar.exists():
        _write_iso_sidecar(workdir, iso_path, _sha256_file(iso_path))

    dest = f"{remote_user}@{remote_host}:{remote_path}"
    print(f"Copying {iso_path} -> {dest} ...")
    run_cmd(["scp", str(iso_path), dest])
    run_cmd(["scp", str(sidecar), f"{dest}agent.x86_64.iso.sha256"])
    print("  ISO copied.")

    # Pre-iDRAC integrity gate: verify the webcache copy before deploy mounts it.
    _remote_verify_iso(args)

    _timing_pause("post-SCP filesystem / HTTP export settle", "POST_COPY_ISO_SLEEP_SEC", 0)

    probe = os.environ.get("ISO_HTTP_PROBE", "").strip().lower()
    if probe in ("1", "true", "yes", "on"):
        url = _agent_iso_http_url(args)
        print(f"Probing agent ISO HTTP reachability ({url}) ...")
        _probe_agent_iso_http(url)


# ---------------------------------------------------------------------------
# iDRAC operations (sushy)
# ---------------------------------------------------------------------------

def _idrac_ca_bundle() -> str:
    """Return the iDRAC TLS CA bundle path from IDRAC_CA_BUNDLE (fail closed).

    The iDRAC serves a self-signed HTTPS certificate. TLS verification is
    never disabled (INV-002): the operator exports the iDRAC certificate
    (openssl s_client -connect <idrac-ip>:443 -showcerts), stores the bundle
    outside git, and points the IDRAC_CA_BUNDLE env var at it. A missing
    env var or file aborts the connection instead of falling back to
    unverified TLS.
    """
    path = os.environ.get("IDRAC_CA_BUNDLE", "").strip()
    if not path:
        raise InstallerError(
            "IDRAC_CA_BUNDLE is not set: refusing to talk to the iDRAC "
            "without TLS verification. Export the iDRAC CA bundle path "
            "(openssl s_client -connect <idrac-ip>:443 -showcerts) and retry."
        )
    if not Path(path).is_file():
        raise InstallerError(f"IDRAC_CA_BUNDLE file not found: {path}")
    return path


def _idrac_tls_name() -> str:
    """Return the TLS server name (certificate CN) from IDRAC_TLS_NAME.

    The factory iDRAC certificate is self-signed with a CN (e.g.
    idrac-8SD6GK2) and NO subjectAltName. RFC 6125 hostname matching for
    an https://<ip> URL requires an IP SAN, which the factory cert
    lacks, and urllib3 2.x performs no CN fallback — the default
    requests stack cannot verify this endpoint at all (it fails with
    "IP address mismatch" / "no appropriate subjectAltName"). Full TLS
    verification therefore connects via the certificate's CN: chain
    validation against the exported bundle, hostname (CN) checked in the
    TLS handshake, TLS 1.2 floor. Fail closed when the name is missing.
    """
    name = os.environ.get("IDRAC_TLS_NAME", "").strip()
    if not name:
        raise InstallerError(
            "IDRAC_TLS_NAME is not set: the iDRAC factory certificate has "
            "no subjectAltName, so verification must connect via its CN. "
            "Export IDRAC_TLS_NAME=<CN from the exported certificate> "
            "(openssl x509 -subject) and retry."
        )
    return name


def _pin_tls_name(name: str, ip: str) -> None:
    """Map the iDRAC certificate CN to its IP inside this process only.

    The lab has no DNS entry for the iDRAC CN; the mapping is installed on
    socket.getaddrinfo (never /etc/hosts) and only rewrites the exact CN
    string to the configured iDRAC IP.
    """
    target = name.lower()
    orig = socket.getaddrinfo
    if getattr(orig, "_idrac_tls_pinned", False):
        return

    def _resolve(host, *args, **kwargs):
        if isinstance(host, str) and host.lower() == target:
            host = ip
        return orig(host, *args, **kwargs)

    _resolve._idrac_tls_pinned = True
    socket.getaddrinfo = _resolve


def _idrac_tls_adapter(ca_bundle: str):
    """Build a requests adapter that fully verifies the iDRAC endpoint.

    Verification stays enabled end-to-end: the peer certificate must chain
    to the exported CA bundle (which contains exactly the exported iDRAC
    certificate, making chain validation a certificate pin), the hostname
    (CN) is checked inside the TLS handshake, and TLS < 1.2 is refused.
    TLS verification is never silently disabled (INV-002).
    """
    from requests.adapters import HTTPAdapter

    class _VerifiedTLSAdapter(HTTPAdapter):
        def __init__(self, bundle):
            self._bundle = bundle
            super().__init__()

        def init_poolmanager(self, *args, **kwargs):
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.load_verify_locations(self._bundle)
            ctx.verify_mode = ssl.CERT_REQUIRED
            ctx.check_hostname = True
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            kwargs["ssl_context"] = ctx
            return super().init_poolmanager(*args, **kwargs)

    return _VerifiedTLSAdapter(ca_bundle)


def _assert_cert_fingerprint(der: bytes, expected: str) -> None:
    """Fail closed unless the peer certificate DER matches the pin."""
    fp = hashlib.sha256(der).hexdigest()
    if fp != expected.lower():
        raise InstallerError(
            f"iDRAC certificate SHA-256 mismatch: expected {expected}, "
            f"got {fp}"
        )


def _verify_idrac_cert_pin(ip: str, ca_bundle: str) -> None:
    """Optional SHA-256 pin check of the iDRAC certificate.

    When IDRAC_CERT_SHA256 is set, open a chain-verified TLS connection
    before any authenticated request and compare the presented
    certificate's SHA-256 against the pinned value. Unset = chain
    verification against the exact-cert bundle only (already a pin).
    """
    expected = os.environ.get("IDRAC_CERT_SHA256", "").strip()
    if not expected:
        return
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(ca_bundle)
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = False  # identity is pinned by fingerprint below
    try:
        with socket.create_connection((ip, 443), timeout=15) as sock:
            with ctx.wrap_socket(sock) as tls:
                der = tls.getpeercert(binary_form=True)
    except OSError as e:
        raise InstallerError(f"iDRAC TLS verification failed: {e}")
    _assert_cert_fingerprint(der, expected)


def connect(ip, user, password):
    sushy = _get_sushy()
    ca_bundle = _idrac_ca_bundle()
    tls_name = _idrac_tls_name()
    _pin_tls_name(tls_name, ip)
    _verify_idrac_cert_pin(ip, ca_bundle)
    conn = sushy.connector.Connector(f"https://{tls_name}", verify=ca_bundle)
    session = getattr(conn, "_session", None)
    if session is None or not hasattr(session, "mount"):
        raise InstallerError(
            "sushy Connector does not expose a mountable requests session; "
            "cannot enforce verified TLS for the iDRAC connection"
        )
    session.mount("https://", _idrac_tls_adapter(ca_bundle))
    root = sushy.Sushy(
        f"https://{tls_name}", username=user, password=password,
        connector=conn,
    )
    managers = root.get_manager_collection().get_members()
    if not managers:
        raise InstallerError("No Redfish managers found on BMC")
    manager = managers[0]
    systems = root.get_system_collection().get_members()
    if not systems:
        raise InstallerError("No Redfish systems found on BMC")
    system = systems[0]
    return root, manager, system


def find_cd_device(manager):
    sushy = _get_sushy()
    for vm in manager.virtual_media.get_members():
        if vm.media_types and sushy.VIRTUAL_MEDIA_CD in vm.media_types:
            return vm
    return None


def require_cd(manager):
    cd = find_cd_device(manager)
    if cd is None:
        raise InstallerError("No VirtualCD device found on iDRAC")
    return cd


def _deploy_node_ip(args):
    """Best-effort rendezvous IP for readiness probes."""
    return (
        getattr(args, "cluster_ip", None)
        or os.environ.get("CLUSTER_IP")
        or DEFAULTS.get("cluster_ip")
    )


def _cluster_api_ready(args) -> bool:
    """True if the cluster kube-apiserver answers /readyz with 200 (installed)."""
    ip = _deploy_node_ip(args)
    if not ip:
        return False
    ctx = ssl._create_unverified_context()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))
    try:
        with opener.open(f"https://{ip}:6443/readyz", timeout=10) as resp:
            return getattr(resp, "status", 200) == 200
    except Exception:
        return False


def import_one_time_virtualcd_boot(manager, attempts=3, backoff_sec=10):
    """Stage a ONE-TIME VirtualCD boot via the Dell OEM SCP import.

    Why: this iDRAC (R630, fw 2.83) ignores the standard Redfish boot
    override at boot time (BootSourceOverrideTarget reads back OK but the
    next boot uses the persistent order — disk first after a prior install
    pinned it). The OEM ImportSystemConfiguration channel with
    ServerBoot.1#BootOnce=Enabled + ServerBoot.1#FirstBootDevice=VCD-DVD is
    the one that works, and it is applied on the NEXT POWER-ON transition
    only — a warm ForceRestart is not honoured either (observed live twice
    on 2026-12-24; the same Off->On cycle boots the VirtualCD reliably).

    Verifies the resulting iDRAC import job reports success and retries a
    few times: the Lifecycle Controller intermittently rejects imports
    ("Unable to import the SCP from the network share") and a retry heals.
    """
    from sushy_oem_idrac import asynchronous  # lazy: preflight ensures availability

    oem = manager.get_oem_extension("Dell")
    uri = oem.import_system_configuration_uri
    if not uri:
        raise InstallerError("iDRAC OEM ImportSystemConfiguration action not found")
    fqdd = getattr(manager, "identity", None) or "iDRAC.Embedded.1"
    # NOTE: iDRAC fails the import if this XML carries insignificant whitespace.
    scp = (
        f'<SystemConfiguration><Component FQDD="{fqdd}">'
        '<Attribute Name="ServerBoot.1#BootOnce">Enabled</Attribute>'
        '<Attribute Name="ServerBoot.1#FirstBootDevice">VCD-DVD</Attribute>'
        '</Component></SystemConfiguration>'
    )
    payload = {"ShareParameters": {"Target": "ALL"}, "ImportBuffer": scp}

    last_err = None
    for attempt in range(1, attempts + 1):
        msg = ""
        try:
            response = asynchronous.http_call(
                oem._conn, "post", uri, data=payload, sushy_task_poll_period=2)
            # http_call polls the returned task to completion. Verify the
            # matching iDRAC job (same JID namespace as the task) succeeded.
            task_id = None
            if isinstance(response, dict):
                task_id = response.get("Id")
            if task_id:
                try:
                    job = oem._conn.get(
                        f"/redfish/v1/Managers/{manager.identity}/Jobs/{task_id}")
                    j = job.json() if hasattr(job, "json") else (
                        job if isinstance(job, dict) else {})
                    msg = str(j.get("Message", ""))
                except Exception as e:
                    print(f"  Job verification skipped ({e}); task completed.")
            low = msg.lower()
            if ("unable" in low or "failed" in low or "error" in low
                    or "timed out" in low):
                last_err = f"import job did not succeed: {msg}"
            elif "successfully" in low or not msg:
                print(f"  One-time VirtualCD boot staged "
                      f"(attempt {attempt}; job: {msg or 'task completed'}).")
                return
            else:
                print(f"  One-time VirtualCD boot staged (job: {msg}).")
                return
        except Exception as e:
            last_err = str(e)
        print(f"  Import attempt {attempt}/{attempts} failed: {last_err}; "
              f"retrying in {backoff_sec}s ...")
        time.sleep(backoff_sec)
    raise InstallerError(
        f"Failed to stage one-time VirtualCD boot via OEM SCP import: {last_err}")


def _power_state_of(system):
    system.invalidate()
    system.refresh(force=False)
    return system.power_state


def power_cycle_for_boot_once(system):
    """Power-cycle OFF -> ON so the staged one-time VirtualCD boot applies.

    BootOnce (and any pending BIOS config jobs) are honoured on the
    power-ON transition only. A warm ForceRestart boots the persistent
    (disk-first) order instead — observed live on 2026-12-24 — so the
    deploy must cycle power, not restart.
    """
    sushy = _get_sushy()
    off_timeout = int(os.environ.get("IDRAC_POWER_OFF_TIMEOUT_SEC", "300") or 300)
    poll_sec = int(os.environ.get("IDRAC_POWER_OFF_POLL_SEC", "10") or 10)
    gap_sec = int(os.environ.get("IDRAC_POWER_CYCLE_GAP_SEC", "10") or 10)

    if _power_state_of(system) == sushy.SYSTEM_POWER_STATE_ON:
        print("Powering OFF (one-time VirtualCD boot applies on power-ON) ...")
        system.reset_system(sushy.RESET_TYPE_FORCE_OFF)
        max_polls = max(1, off_timeout // poll_sec)
        for n in range(1, max_polls + 1):
            state = _power_state_of(system)
            if state == sushy.SYSTEM_POWER_STATE_OFF:
                break
            print(f"  [{n}] waiting for OFF, state: {state}")
            time.sleep(poll_sec)
        else:
            raise InstallerError(
                f"Timeout ({off_timeout}s) waiting for power OFF "
                "before the VirtualCD boot cycle")
        time.sleep(gap_sec)

    print("Powering ON (next boot honours the staged one-time VirtualCD) ...")
    try:
        system.reset_system(sushy.RESET_TYPE_ON)
    except sushy.exceptions.HTTPError as e:
        if getattr(e, "status_code", None) == 409:
            print("  Power-on rejected (already ON); continuing.")
        else:
            raise


def insert_virtual_media(cd, iso_url):
    """Mount ISO from HTTP URL on VirtualCD; raise InstallerError with Redfish details on failure."""
    sushy = _get_sushy()
    try:
        cd.insert_media(iso_url)
    except sushy.exceptions.ServerSideError as e:
        raise InstallerError(
            "Virtual media insert failed: iDRAC rejected the mount or could not fetch the ISO.\n"
            f"  URL: {iso_url}\n"
            f"  Redfish: {e}\n"
            "  Check: iDRAC management network can reach that host:port (routing/firewall), "
            "HTTP serves the file (curl from a host on the same net as the BMC), "
            "and the path matches where copy-iso placed agent.x86_64.iso."
        ) from e
    except Exception as e:
        raise InstallerError(f"Virtual media insert failed: {e}") from e


def cmd_status(args):
    pw = resolve_password(args)
    _, manager, system = connect(args.ip, args.user, pw)
    print(SEPARATOR)
    print(f"  Model:       {system.model or 'N/A'}")
    print(f"  Power state: {system.power_state}")
    cd = find_cd_device(manager)
    if cd:
        print(f"  VMedia CD:   inserted={cd.inserted}  image={cd.image}")
    else:
        print("  VMedia CD:   (no VirtualCD device found)")
    print(SEPARATOR)


def cmd_eject(args):
    sushy = _get_sushy()
    pw = resolve_password(args)
    _, manager, _ = connect(args.ip, args.user, pw)
    cd = require_cd(manager)
    try:
        cd.eject_media()
        print("Virtual media ejected.")
    except sushy.exceptions.ServerSideError:
        print("No media was mounted (nothing to eject).")
    except Exception as e:
        print(f"Eject skipped: {e}")


def cmd_insert(args):
    pw = resolve_password(args)
    _, manager, _ = connect(args.ip, args.user, pw)
    cd = require_cd(manager)
    print(f"Inserting virtual media: {args.iso_url}")
    insert_virtual_media(cd, args.iso_url)
    time.sleep(5)
    cd.invalidate()
    cd.refresh(force=False)
    print(f"  Inserted: {cd.inserted}  Image: {cd.image}")


def cmd_set_boot_cd(args):
    sushy = _get_sushy()
    pw = resolve_password(args)
    _, manager, _ = connect(args.ip, args.user, pw)
    oem = manager.get_oem_extension("Dell")
    oem.set_virtual_boot_device(sushy.VIRTUAL_MEDIA_CD, persistent=False, manager=manager)
    print("Boot device set to VirtualCD (one-time).")


def cmd_set_boot_hdd(args):
    sushy = _get_sushy()
    pw = resolve_password(args)
    _, manager, _ = connect(args.ip, args.user, pw)
    oem = manager.get_oem_extension("Dell")
    oem.set_virtual_boot_device(sushy.VIRTUAL_MEDIA_HDD, persistent=False, manager=manager)
    print("Boot device set to HDD (one-time).")


def set_persistent_boot_disk(system, persistent=True):
    """Pin (or clear) the boot-source override so reboots use the hard disk.

    The iDRAC boot order lists ``Optical.iDRACVirtual`` ahead of
    ``HardDisk.List`` and the agent ISO stays mounted for the whole install,
    so the installer's post-image-write reboot boots the live ISO again:
    the assisted-service DB is wiped, a new cluster appears, and the install
    restarts in an endless loop (runner polls a cluster id that no longer
    exists -> 404 forever).  A persistent Redfish override to Hdd makes
    those reboots boot the installed system instead.

    ``cmd_deploy`` clears this override before applying its one-time
    VirtualCD boot (so the ISO boot is unaffected), and
    ``cmd_set_boot_disk_after_iso`` re-applies it once the ISO boot has been
    confirmed — every install run therefore ends with boots pinned to disk.
    """
    if persistent:
        data = {"Boot": {
            "BootSourceOverrideEnabled": "Continuous",
            "BootSourceOverrideTarget": "Hdd",
        }}
    else:
        data = {"Boot": {"BootSourceOverrideEnabled": "Disabled"}}
    system._conn.patch(system.path, data=data)
    system.invalidate()
    system.refresh(force=False)
    boot = system.boot
    enabled = str(getattr(boot, "enabled", "") or "")
    target = str(getattr(boot, "target", "") or "")
    # sushy's BootField returns enum reprs such as
    # "BootSourceOverrideEnabled.CONTINUOUS" / "BootSource.HDD" — compare
    # case-insensitively (a case-sensitive "Continuous" check false-alarms
    # and aborts the install after the eject has already succeeded).
    if persistent and (
        "CONTINUOUS" not in enabled.upper() or "HDD" not in target.upper()
    ):
        raise InstallerError(
            "Persistent boot override to hard disk was not applied "
            f"(BootSourceOverrideEnabled={enabled!r}, target={target!r})"
        )
    return enabled, target


def set_boot_order_disk_first(system) -> list:
    """Persistently put the hard disk first in the iDRAC boot order.

    The default order lists ``Optical.iDRACVirtual`` ahead of
    ``HardDisk.List``.  Reordering the *persistent* order (not a one-time
    override) makes post-install reboots boot the installed disk while
    the ISO stays attached, without detaching the media: the live ISO
    serves its rootfs through a loop device on the ISO file, so
    ejecting mid-install breaks uncached execs (EIO on /usr/bin/*).
    ``cmd_deploy``'s one-time OEM VirtualCD boot still wins for the
    initial ISO boot, so the initial boot is unaffected.
    """
    system.invalidate()
    system.refresh(force=False)
    order = list(getattr(system.boot, "boot_order", None) or [])
    if not order:
        raise InstallerError("iDRAC returned no BootOrder to reorder")
    disks = [e for e in order if str(e).startswith("HardDisk")]
    others = [e for e in order if not str(e).startswith("HardDisk")]
    if not disks:
        raise InstallerError(f"No HardDisk entry in BootOrder {order!r}")
    new_order = disks + others
    if new_order == order:
        return order
    system._conn.patch(system.path, data={"Boot": {"BootOrder": new_order}})
    system.invalidate()
    system.refresh(force=False)
    actual = list(getattr(system.boot, "boot_order", None) or [])
    if not actual or not str(actual[0]).startswith("HardDisk"):
        raise InstallerError(
            f"BootOrder reorder not applied (readback first entry: "
            f"{actual[:1]!r}, wanted HardDisk first)"
        )
    return actual


def _eject_virtual_media_best_effort(args, label: str) -> None:
    """Detach the virtual media; never fail the install over it."""
    try:
        pw = resolve_password(args)
        _, manager, _ = connect(args.ip, args.user, pw)
        cd = require_cd(manager)
        if cd.inserted:
            cd.eject_media()
            print(f"  Virtual media ejected ({label}).")
        else:
            print(f"  Virtual media already detached ({label}).")
    except Exception as e:
        print(f"  Eject skipped ({label}): {e}")


def cmd_set_boot_disk_after_iso(args):
    """Confirm ISO boot, then pin subsequent boots to disk (media stays attached).

    Runs between ``cmd_deploy`` and ``cmd_wait_install``.  The deploy's
    one-time VirtualCD override is only consumed once the node has booted
    the ISO and the assisted-service answers on the rendezvous IP — which
    is exactly when it is safe to make disk-first boot persistent for
    every reboot that follows (image write -> bootstrap -> installed
    system).

    The virtual media must stay attached until install-complete: the
    live ISO serves its rootfs via a loop device on the ISO file, and
    ejecting mid-install detaches that loop (assisted-installer then
    fails with ``fork/exec /usr/bin/rpm-ostree: input/output error``).
    Ejecting happens only after install-complete, in ``cmd_wait_install``.
    """
    # Installed-cluster guard: when the cluster API is already serving there
    # is no ISO environment and nothing to wait for — the previous run pinned
    # disk-first boot (persistent Hdd override). Waiting for the dead agent
    # API here would burn IDRAC_ISO_BOOT_WAIT_SEC and fail the run.
    if os.environ.get("IDRAC_DEPLOY_SKIP_IF_UP", "1").lower() in ("1", "true", "yes"):
        if _cluster_api_ready(args):
            print("Cluster API answers /readyz — cluster already installed; "
                  "skipping boot-to-disk pin (already persistent).")
            print(SEPARATOR)
            return
    workdir = _attr(args, "workdir")
    node_ip = _rendezvous_ip_from_workdir(workdir) or _attr(args, "cluster_ip")
    if not node_ip:
        raise InstallerError("Cannot determine node IP to poll for the agent API")
    port = os.environ.get("AGENT_API_PORT", "8090")
    url = f"http://{node_ip}:{port}/api/assisted-install/v2/infra-envs"
    wait_sec = int(os.environ.get("IDRAC_ISO_BOOT_WAIT_SEC", "900") or 0)
    deadline = time.time() + max(wait_sec, 0)
    # Never route the node's own IP through a proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # --- STABILIZATION WAIT ---
    # After cmd_deploy completes and the node reboots from the one-time
    # VirtualCD boot, the node needs additional time to finish booting
    # the ISO, initialize the network stack, and register with the
    # assisted-service.  Without this wait the agent API poll may start
    # before the node is ready, causing a false "ISO boot not confirmed"
    # error.  The default stabilization wait is 60s, adjustable via
    # IDRAC_ISO_BOOT_STABILIZE_SEC; set to 0 to disable (not recommended).
    stabilize_sec = int(os.environ.get("IDRAC_ISO_BOOT_STABILIZE_SEC", "60") or 0)
    print(f"Waiting for node to finish ISO boot stabilization ({stabilize_sec}s) ...")
    time.sleep(stabilize_sec)
    print("  Stabilization complete — proceeding to agent API poll.")
    print(f"Waiting for agent API on node (ISO boot): {url}")
    api_confirmed = False
    while True:
        try:
            with opener.open(url, timeout=10) as resp:
                if getattr(resp, "status", 200) < 500:
                    api_confirmed = True
                    break
        except urllib.error.HTTPError:
            # Any HTTP answer (401/404) proves the service is up.
            api_confirmed = True
            break
        except Exception:
            pass
        if time.time() >= deadline:
            break
        print("  agent API unreachable (node still POSTing / booting ISO) ...")
        time.sleep(15)
    if api_confirmed:
        print("  Agent API up — ISO boot confirmed (one-time CD override consumed).")
    else:
        # The one-time VirtualCD boot may not have been honoured (node booted
        # from disk instead) or the agent API is simply slow to come up.
        # Pinning boot to disk is still the correct end state either way:
        #   booted from disk -> keeps booting the installed system
        #   slow ISO boot    -> media stays attached; next reboot re-pins disk
        # Do NOT hard-fail here: a missing agent API must not leave the boot
        # override unset, which would let the node re-boot the ISO and loop.
        print(
            f"  WARNING: node agent API did not answer within {wait_sec}s "
            f"({url}) — ISO boot could not be confirmed via agent API. "
            "Proceeding to pin boot to disk anyway (best-effort).",
            flush=True,
        )
    pw = resolve_password(args)
    _, _, system = connect(args.ip, args.user, pw)
    # Pin boots to disk for every later reboot.  Both are best-effort
    # guards: the eject-after-install-complete step is the proven
    # protection, and a readback quirk here must not kill the run.
    try:
        order = set_boot_order_disk_first(system)
        print(f"  BootOrder pinned disk-first: {order[:2]} ...")
    except Exception as e:
        print(f"  BootOrder reorder skipped: {e}")
    try:
        enabled, target = set_persistent_boot_disk(system, persistent=True)
        print(
            "Persistent boot override set to hard disk "
            f"(enabled={enabled}, target={target}) — post-install reboots will "
            "boot the installed system instead of the ISO."
        )
    except Exception as e:
        print(f"  Persistent boot override skipped: {e}")


def cmd_restart(args):
    sushy = _get_sushy()
    pw = resolve_password(args)
    _, _, system = connect(args.ip, args.user, pw)
    system.reset_system(sushy.RESET_TYPE_FORCE_RESTART)
    print("Force restart command sent.")


def cmd_power_on(args):
    sushy = _get_sushy()
    pw = resolve_password(args)
    _, _, system = connect(args.ip, args.user, pw)
    system.reset_system(sushy.RESET_TYPE_ON)
    print("Power on command sent.")


def cmd_power_off(args):
    sushy = _get_sushy()
    pw = resolve_password(args)
    _, _, system = connect(args.ip, args.user, pw)
    system.reset_system(sushy.RESET_TYPE_FORCE_OFF)
    print("Force power off command sent.")


def cmd_wait_power_on(args):
    sushy = _get_sushy()
    pw = resolve_password(args)
    _, _, system = connect(args.ip, args.user, pw)
    max_attempts = getattr(args, "attempts", 30)
    interval = getattr(args, "interval", 10)
    for attempt in range(1, max_attempts + 1):
        system.invalidate()
        system.refresh(force=False)
        state = system.power_state
        if state == sushy.SYSTEM_POWER_STATE_ON:
            print("Server is powered ON.")
            return
        print(f"  [{attempt}/{max_attempts}] state: {state}")
        time.sleep(interval)
    raise InstallerError("Timeout waiting for server to power on")


def cmd_deploy(args):
    """Full iDRAC deploy cycle: eject -> insert -> one-time VirtualCD -> power-cycle -> wait."""
    sushy = _get_sushy()
    pw = resolve_password(args)
    iso_url = args.iso_url

    # Idempotency guards: never re-run the boot dance against a node that is
    # already installing (agent ISO API up) or already installed (cluster API
    # serving). This keeps re-dispatched runs from booting the ISO over a
    # live/in-progress install (the documented reinstall-loop failure mode).
    if os.environ.get("IDRAC_DEPLOY_SKIP_IF_UP", "1").lower() in ("1", "true", "yes"):
        if _cluster_api_ready(args):
            print("Cluster API answers /readyz — cluster already installed; "
                  "skipping iDRAC deploy.")
            print(SEPARATOR)
            return
        if _agent_api_up(_attr(args, "workdir"), args):
            print("Agent ISO API answers on :8090 — install already in progress; "
                  "skipping iDRAC deploy.")
            print(SEPARATOR)
            return

    print(SEPARATOR)
    print(f"Connecting to iDRAC at {args.ip} ...")
    root, manager, system = connect(args.ip, args.user, pw)
    print(f"  Model: {system.model or 'N/A'}")
    print(f"  Power: {system.power_state}")
    print(SEPARATOR)

    cd = require_cd(manager)

    # 1 — Eject
    print("Ejecting existing virtual media ...")
    try:
        cd.eject_media()
        print("  Ejected.")
    except sushy.exceptions.ServerSideError:
        print("  Nothing to eject.")
    except Exception as e:
        print(f"  Eject skipped: {e}")
    _timing_pause("after Virtual CD eject", "IDRAC_DEPLOY_AFTER_EJECT_SEC", 15)

    # 2 — Insert
    print(f"Inserting virtual media: {iso_url}")
    insert_virtual_media(cd, iso_url)
    _timing_pause(
        "after Virtual CD insert / HTTP mount (lets BMC pick up ISO)",
        "IDRAC_DEPLOY_AFTER_INSERT_SEC",
        10,
    )
    # The BMC can take a while to finish attaching an ~856 MB ISO fetched
    # from the webcache origin (single-shot check saw Inserted=False right
    # after the 120s settle and aborted the deploy). Poll until the Redfish
    # Inserted flag flips, up to IDRAC_DEPLOY_INSERT_VERIFY_SEC (default 180).
    verify_sec = int(os.environ.get("IDRAC_DEPLOY_INSERT_VERIFY_SEC", "180") or 0)
    deadline = time.time() + max(verify_sec, 0)
    while True:
        cd.invalidate()
        cd.refresh(force=False)
        if cd.inserted:
            break
        if time.time() >= deadline:
            raise InstallerError(
                "Virtual media is not inserted after insert_virtual_media "
                f"(waited {verify_sec}s) — cannot set one-time boot to VirtualCD. "
                "Check iDRAC virtual media status and webcache reachability "
                f"from the BMC ({iso_url})."
            )
        print(f"  Waiting for VirtualCD mount (Inserted=False), {iso_url} ...")
        time.sleep(10)
    print(f"  Inserted: {cd.inserted}  Image: {cd.image}")
    print(SEPARATOR)

    # 3 — Set one-time boot to VirtualCD
    print("Setting one-time boot to VirtualCD ...")
    # Clear the persistent Hdd override left behind by the previous run so
    # the one-time VirtualCD boot below is the effective next-boot device
    # (best effort; the OEM BootOnce import overwrites the field anyway).
    try:
        set_persistent_boot_disk(system, persistent=False)
        print("  Cleared persistent boot override.")
    except Exception as e:
        print(f"  Persistent boot override clear skipped: {e}")
    # OEM SCP import (ServerBoot.1#BootOnce=Enabled + FirstBootDevice=VCD-DVD):
    # the standard Redfish boot override is NOT honoured by this iDRAC at
    # boot time — the OEM channel is the only one that works for VirtualCD.
    import_one_time_virtualcd_boot(manager)
    print(SEPARATOR)

    _timing_pause(
        "after boot order set (before power cycle)",
        "IDRAC_DEPLOY_BEFORE_RESTART_SEC",
        10,
    )

    # 4 — Power cycle OFF -> ON. The staged one-time VirtualCD boot (and any
    # pending BIOS config jobs) are honoured on the power-ON transition only;
    # a warm ForceRestart is NOT honoured and boots the persistent disk-first
    # order instead (observed live on 2026-12-24: two consecutive disk boots
    # after ForceRestart with BootOnce=VCD-DVD staged; the Off->On cycle
    # booted the VirtualCD immediately after).
    power_cycle_for_boot_once(system)
    print("  Boot command sent.")
    _timing_pause("after power-on before polling power", "IDRAC_DEPLOY_AFTER_RESTART_SEC", 30)

    # 5 — Wait for power-on
    print("Waiting for server to power ON ...")
    for attempt in range(1, 31):
        system.invalidate()
        system.refresh(force=False)
        state = system.power_state
        if state == sushy.SYSTEM_POWER_STATE_ON:
            print("  Server is powered ON.")
            print(SEPARATOR)
            print("iDRAC operations complete. Server is booting from VirtualCD.")
            return
        print(f"  [{attempt}/30] state: {state}")
        time.sleep(10)

    raise InstallerError("Timeout waiting for server to power on")


# ---------------------------------------------------------------------------
# Wait for install-complete
# ---------------------------------------------------------------------------

def _stale_cluster_404_count(text: str) -> int:
    """Count cached-cluster-id 404s in ``wait-for`` log text.

    ``openshift-install agent wait-for install-complete`` resolves the
    cluster id from the infra-env id stored in the state file, then
    caches it in memory for the life of the process.  The state file
    holds only the infra-env id — no cluster id — so after the node
    reboots (fresh assisted-service DB, new cluster id) the process
    404-loops on the dead id forever, while a fresh process would
    re-resolve the current cluster by infra-env.  These log lines are
    the only symptom, and they only appear when the agent API is up
    (a down API produces connection errors instead).
    """
    return sum(
        1 for line in text.splitlines()
        if "Unable to retrieve cluster metadata" in line and "[404]" in line
    )


def _agent_api_up(workdir, args) -> bool:
    """True if the node agent API answers on the rendezvous IP (any HTTP status)."""
    node_ip = _rendezvous_ip_from_workdir(workdir) or _attr(args, "cluster_ip")
    if not node_ip:
        return False
    port = os.environ.get("AGENT_API_PORT", "8090")
    url = f"http://{node_ip}:{port}/api/assisted-install/v2/infra-envs"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=10) as resp:
            return getattr(resp, "status", 200) < 500
    except urllib.error.HTTPError:
        return True  # 401/404 still proves the service is up
    except Exception:
        return False


def _run_wait_for_install_complete(cmd, workdir, args) -> tuple[int, bool]:
    """Run one ``wait-for install-complete`` attempt, watching for stale-cluster 404s.

    Returns ``(returncode, stale_cluster)``.  If the installer log shows
    ``INSTALL_WAIT_STALE_CLUSTER_404S`` (default 20) cluster-metadata 404s
    for the cached id *and* the agent API is reachable, the process is
    polling a cluster that no longer exists (node reboot wiped the
    assisted-service DB): terminate it so the caller can restart it —
    a fresh process re-resolves the cluster by infra-env id.  Set
    ``INSTALL_WAIT_STALE_CLUSTER_404S=0`` to disable the watchdog.
    """
    log_path = Path(workdir) / ".openshift_install.log"
    threshold = _env_int("INSTALL_WAIT_STALE_CLUSTER_404S", 20, minimum=0)
    poll_sec = max(1, _env_int("INSTALL_WAIT_STALE_POLL_SEC", 10, minimum=1))
    try:
        offset = log_path.stat().st_size
    except OSError:
        offset = 0
    print(f"  > {' '.join(cmd)}")
    proc = subprocess.Popen(cmd)
    stale_count = 0
    while True:
        rc = proc.poll()
        if rc is not None:
            return rc, False
        if threshold > 0:
            try:
                with log_path.open("rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read()
                offset = log_path.stat().st_size
            except OSError:
                chunk = b""
            if chunk:
                stale_count += _stale_cluster_404_count(
                    chunk.decode("utf-8", errors="replace"))
                if stale_count >= threshold and _agent_api_up(workdir, args):
                    print(
                        f"  Stale cluster id: {stale_count} cluster-metadata 404s "
                        "while the agent API is up — the node likely rebooted "
                        "and the assisted-service DB was recreated with a new "
                        "cluster id. Restarting wait-for so it re-resolves "
                        "the cluster by infra-env id ...",
                        flush=True,
                    )
                    proc.terminate()
                    try:
                        proc.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=15)
                    return proc.returncode or -15, True
        time.sleep(poll_sec)


def _ensure_kubeconfig_reachable(kubeconfig_path, args=None):
    """Rewrite the kubeconfig server to the node IP when its FQDN won't resolve.

    On hosts-file based labs a renamed cluster (e.g. sno -> sno-hub) needs a
    matching resolver entry on every client. The runner often lags behind,
    which blinds ``openshift-install wait-for`` (it resolves the kubeconfig
    server per poll) and every day-2 ``oc`` call. Rather than blocking the
    run, rewrite the server URL to the rendezvous IP with
    ``insecure-skip-tls-verify`` (the served cert chain has no IP SAN and
    sends the service cert when no SNI is present). A ``.bak-fqdn`` copy is
    kept next to the original. No-op when the FQDN already resolves.
    """
    server = _kubeconfig_api_server(kubeconfig_path)
    if not server:
        return False
    host = urlparse(server).hostname
    if not host:
        return False
    try:
        socket.gethostbyname(host)
        return False  # resolves fine — nothing to do
    except OSError:
        pass
    ip = None
    workdir = str(Path(kubeconfig_path).parent.parent)
    ip = _rendezvous_ip_from_workdir(workdir)
    if not ip and args is not None:
        ip = getattr(args, "cluster_ip", None) or DEFAULTS.get("cluster_ip")
    if not ip:
        ip = DEFAULTS.get("cluster_ip")
    if not ip:
        return False

    backup = Path(str(kubeconfig_path) + ".bak-fqdn")
    if not backup.exists():
        shutil.copy2(kubeconfig_path, backup)
    lines = Path(kubeconfig_path).read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if "certificate-authority-data" in line or "certificate-authority:" in line:
            continue
        if line.strip().startswith("server:") and host in line:
            out.append(f"    server: https://{ip}:6443")
            out.append("    insecure-skip-tls-verify: true")
        else:
            out.append(line)
    Path(kubeconfig_path).write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"WARNING: kubeconfig server '{host}' does not resolve locally — "
          f"rewrote {kubeconfig_path} to https://{ip}:6443 "
          "(insecure-skip-tls-verify; FQDN copy kept as .bak-fqdn).",
          flush=True)
    return True


def _cluster_operators_green(kubeconfig_path) -> bool | None:
    """True when every ClusterOperator is Available and none Degraded.

    Returns None when the check itself cannot run (API down / oc failure) —
    callers must treat that as "unknown", not "unhealthy".
    """
    try:
        data = _oc_json(kubeconfig_path, "get", "clusteroperators", "-o", "json")
    except Exception:
        return None
    items = data.get("items") if isinstance(data, dict) else None
    if not items:
        return None
    for item in items:
        name = item.get("metadata", {}).get("name", "?")
        conds = {
            c.get("type"): c.get("status")
            for c in item.get("status", {}).get("conditions", []) or []
        }
        if conds.get("Available") != "True":
            print(f"  operator {name}: Available={conds.get('Available')}")
            return False
        if conds.get("Degraded") == "True":
            print(f"  operator {name}: Degraded=True")
            return False
    return True


def cmd_wait_install(args):
    workdir = _attr(args, "workdir")
    installer = _attr(args, "installer")
    attempts = max(1, int(getattr(args, "install_wait_attempts", _default_install_wait_attempts())))

    if not Path(installer).exists():
        raise InstallerError(f"Installer not found: {installer}")

    kubeconfig = Path(workdir) / "auth" / "kubeconfig"
    os.environ["KUBECONFIG"] = str(kubeconfig.resolve())

    # DNS-blind-runner fallback: rewrite the kubeconfig to the node IP when
    # the cluster FQDN does not resolve on this machine (lab /etc/hosts lag).
    if kubeconfig.is_file():
        _ensure_kubeconfig_reachable(kubeconfig, args)

    # Installed-cluster completion path: when the cluster API is serving and
    # every operator is Available (none Degraded), the installation IS
    # complete regardless of openshift-install's sweep — which can never
    # pass on a settled cluster because operators keep re-asserting
    # evaluation conditions ("EvaluationConditionsDetected=Unknown/NoData")
    # that the installer's strict health check rejects. This also makes
    # re-dispatched runs converge instead of burning their wait attempts.
    if os.environ.get("IDRAC_DEPLOY_SKIP_IF_UP", "1").lower() in ("1", "true", "yes"):
        if kubeconfig.is_file() and _cluster_api_ready(args):
            green = _cluster_operators_green(kubeconfig)
            if green:
                print("Cluster API serving and all ClusterOperators Available "
                      "— declaring installation complete.")
                print("Installation complete!")
                _warn_kubeconfig_dns(kubeconfig)
                _eject_virtual_media_best_effort(args, label="install-complete")
                return
            if green is False:
                print("Cluster already serving but some operators are not "
                      "Available/Degraded — falling through to wait-for.")

    cmd = [installer, "agent", "wait-for", "install-complete", "--dir", workdir]
    for attempt in range(1, attempts + 1):
        # On retries, wait until API is stably up so we do not restart the
        # installer's ~40m cluster-init window while the SNO node is rebooting.
        if attempt > 1 and kubeconfig.is_file():
            wait_for_api_ready(
                kubeconfig,
                workdir=workdir,
                args=args,
                label="API (pre-retry)",
            )
        print(f"Waiting for install-complete (attempt {attempt}/{attempts}) ...")
        rc, stale_cluster = _run_wait_for_install_complete(cmd, workdir, args)
        if rc == 0 and not stale_cluster:
            print("Installation complete!")
            _warn_kubeconfig_dns(kubeconfig)
            # Safe to detach now: image write + post-install reboot are
            # done, so no live-ISO loop reads remain.  Best-effort.
            _eject_virtual_media_best_effort(args, label="install-complete")
            return
        if attempt >= attempts:
            raise subprocess.CalledProcessError(rc or 1, cmd)
        if stale_cluster:
            print(
                "Install wait restarted after stale-cluster detection; "
                "next attempt re-resolves the cluster by infra-env id.",
                flush=True,
            )
        else:
            outage = _install_log_suggests_api_outage(workdir)
            if outage:
                print(
                    "Install wait failed while installer logs show API connectivity "
                    "loss (no route to host / connection refused / similar). "
                    "This is common during SNO MachineConfig reboot; waiting for "
                    "API recovery before retry ...",
                    flush=True,
                )
            print(
                f"Install wait exited {rc} (openshift-install allows ~90m per attempt). "
                "Cluster may still be reconciling MachineConfig; retrying ...",
                flush=True,
            )
        if kubeconfig.is_file():
            wait_for_api_ready(
                kubeconfig,
                workdir=workdir,
                args=args,
                label="API (post-failure)",
            )
            maybe_remediate_machine_config(kubeconfig, args)


def cmd_remediate_mco(args):
    """Run machine-config remediation against workdir/auth/kubeconfig."""
    kubeconfig = Path(_attr(args, "workdir")).resolve() / "auth" / "kubeconfig"
    if not kubeconfig.is_file():
        raise InstallerError(f"Kubeconfig not found: {kubeconfig}")
    os.environ["KUBECONFIG"] = str(kubeconfig)
    wait_for_api_ready(kubeconfig, workdir=_attr(args, "workdir"), args=args, label="API")
    if not maybe_remediate_machine_config(kubeconfig, args):
        print("No machine-config remediation was needed or possible.")


def cmd_wait_install_maybe_remediate(args):
    """Run install-complete waits; if they fail but kubeconfig exists, remediate MCO/CSRs
    and run extra wait rounds.
    """
    workdir = _attr(args, "workdir")
    kubeconfig = Path(workdir).resolve() / "auth" / "kubeconfig"
    try:
        cmd_wait_install(args)
    except CalledProcessError:
        remediation = _remediation_install_attempts(args)
        if remediation < 1 or not kubeconfig.is_file():
            raise
        print(SEPARATOR)
        print(
            "[Remediation] Primary install-complete waits failed; "
            "waiting for API readiness before MCO remediation / extra waits."
        )
        wait_for_api_ready(
            kubeconfig,
            workdir=workdir,
            args=args,
            label="API (remediation)",
        )
        maybe_remediate_machine_config(kubeconfig, args)
        print(SEPARATOR)
        print(
            "[Remediation] install-complete waits failed while a kubeconfig exists; "
            "machine-config remediation was attempted; running extra wait-for rounds."
        )
        print(
            f"[Remediation] Running {remediation} extra wait-for install-complete attempt(s); "
            f"Kubeconfig = {kubeconfig}",
            flush=True,
        )
        print(SEPARATOR)
        args.install_wait_attempts = remediation
        cmd_wait_install(args)


# ---------------------------------------------------------------------------
# Full end-to-end install
# ---------------------------------------------------------------------------

def cmd_install(args):
    iso_url = getattr(args, "iso_url", None)
    if not iso_url:
        remote_host = _attr(args, "remote_host")
        iso_url = f"http://{remote_host}:8080/OSs/agent.x86_64.iso"
    args.iso_url = iso_url

    steps = [
        ("Preflight checks", cmd_preflight),
        ("SSH key setup", cmd_ensure_ssh_key),
        ("Extract openshift-install", cmd_extract_installer),
        ("Prepare configurations", cmd_prepare_configs),
        ("Build agent ISO", cmd_build_iso),
        ("Copy ISO to webcache", cmd_copy_iso),
        ("Verify ISO signature on webcache", cmd_verify_iso),
        ("iDRAC deploy (eject -> insert -> one-time VirtualCD -> power-cycle)", cmd_deploy),
        ("Pin boot to disk (after ISO boot)", cmd_set_boot_disk_after_iso),
        ("Wait for install-complete", cmd_wait_install_maybe_remediate),
    ]
    total = len(steps)

    print(SEPARATOR)
    print("SNO OpenShift Installation")
    print(SEPARATOR)

    for i, (label, func) in enumerate(steps, 1):
        print(f"\n[{i}/{total}] {label}")
        print(SEPARATOR)
        func(args)
        print(SEPARATOR)

    print("\nInstallation finished successfully!")
    print(SEPARATOR)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        description="SNO OpenShift installer with iDRAC management via sushy (Redfish)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # Common options
    # NOTE: the Makefile bare-exports IDRAC_IP / IDRAC_USER, so under make
    # these can exist in the environment as EMPTY strings. Treat empty as
    # unset and fall back to the DEFAULTS (from config/sno-state.yaml), or
    # `make deploy` connects to an empty iDRAC address.
    parser.add_argument("--ip",
                        default=os.environ.get("IDRAC_IP") or DEFAULTS["idrac_ip"],
                        help="iDRAC IP address (env: IDRAC_IP)")
    parser.add_argument("--user",
                        default=os.environ.get("IDRAC_USER") or DEFAULTS["idrac_user"],
                        help="iDRAC username (env: IDRAC_USER)")
    parser.add_argument("--password", default=os.environ.get("IDRAC_PW"),
                        help="iDRAC password (env: IDRAC_PW)")
    parser.add_argument("--workdir", default=DEFAULTS["workdir"],
                        help="Working directory for build artifacts")
    parser.add_argument("--src-dir", dest="src_dir", default=DEFAULTS["src_dir"],
                        help="Source config directory (install-config, agent-config)")
    parser.add_argument("--ocp-version", dest="ocp_version", default=DEFAULTS["ocp_version"],
                        help="OpenShift version to install (X.Y.Z[-ec.N/-fc.N/-rc.N], "
                        f"e.g. 5.0.0-ec.6; default: {DEFAULTS['ocp_version']})")
    parser.add_argument("--release-image", dest="release_image",
                        default=os.environ.get("RELEASE_IMAGE"),
                        help="Full release image pullspec to extract openshift-install from "
                        "(overrides --ocp-version; env: RELEASE_IMAGE). Use for pre-GA, "
                        "mirrored, or CI images that do not follow the public quay tag pattern.")
    parser.add_argument("--installer", default=DEFAULTS["installer"],
                        help="Path to openshift-install binary")
    parser.add_argument("--remote-user", dest="remote_user", default=DEFAULTS["remote_user"],
                        help="Webcache host SSH user")
    parser.add_argument("--remote-host", dest="remote_host", default=DEFAULTS["remote_host"],
                        help="Webcache host IP/hostname")
    parser.add_argument("--remote-path", dest="remote_path", default=DEFAULTS["remote_path"],
                        help="Webcache host ISO destination path")
    parser.add_argument("--cluster-ip", dest="cluster_ip", default=DEFAULTS["cluster_ip"],
                        help="SNO node / rendezvous IP for API readiness probes "
                        f"(default: {DEFAULTS['cluster_ip']})")
    parser.add_argument("--ssh-key", dest="ssh_key", default=DEFAULTS["ssh_key"],
                        help="Path to SSH public key")
    parser.add_argument("--registry-auth", dest="registry_auth", default=DEFAULTS["registry_auth"],
                        help="Path to Docker/registry auth config.json")

    sub = parser.add_subparsers(dest="command")
    sub.required = True

    parser.add_argument(
        "--state",
        dest="state",
        default="config/sno-state.yaml",
        help="Path to the desired-state YAML (single source of truth). "
        "Overrides: OCP_VERSION, RELEASE_IMAGE, IDRAC_IP, IDRAC_USER, IDRAC_PW, "
        "IDRAC_DEPLOY_*_SEC.",
    )

    sub.add_parser("preflight", help="Check/install all prerequisites")
    sub.add_parser("ensure-ssh-key", help="Generate SSH key and copy to webcache host")
    sub.add_parser("extract-installer", help="Extract openshift-install from OCP release")
    sub.add_parser("prepare-configs", help="Prepare workdir with templated configs")
    sub.add_parser("build-iso", help="Build agent ISO (writes SHA-256 sidecar)")
    sub.add_parser(
        "copy-iso",
        help="Copy ISO + SHA-256 sidecar to webcache host via SCP, verify remotely")
    sub.add_parser(
        "verify-iso",
        help="Verify webcache ISO SHA-256 against build-time sidecar (pre-iDRAC gate)")

    sub.add_parser("status", help="Show iDRAC system status and virtual media")
    sub.add_parser("eject", help="Eject virtual media from VirtualCD slot")

    p_ins = sub.add_parser("insert", help="Insert ISO into VirtualCD slot")
    p_ins.add_argument("iso_url", help="HTTP URL to the ISO file")

    sub.add_parser("set-boot-cd", help="Set one-time boot to VirtualCD (Dell OEM)")
    sub.add_parser("set-boot-hdd", help="Set one-time boot to HDD (Dell OEM)")
    sub.add_parser("restart", help="Force-restart the server")
    sub.add_parser("power-on", help="Power on the server")
    sub.add_parser("power-off", help="Force power off the server")

    p_wait = sub.add_parser("wait-power-on", help="Wait for server to reach powered-on state")
    p_wait.add_argument("--attempts", type=int, default=30, help="Max poll attempts")
    p_wait.add_argument("--interval", type=int, default=10, help="Seconds between polls")

    p_dep = sub.add_parser("deploy", help="iDRAC full cycle: eject -> insert -> boot-cd -> restart -> wait")
    p_dep.add_argument("iso_url", help="HTTP URL to the ISO file")

    p_wi = sub.add_parser("wait-install", help="Wait for openshift-install agent install-complete")
    p_wi.add_argument(
        "--install-wait-attempts",
        dest="install_wait_attempts",
        type=int,
        default=_default_install_wait_attempts(),
        metavar="N",
        help="Retries for openshift-install wait-for install-complete (~90m each). "
        "Default: env INSTALL_WAIT_ATTEMPTS or 2.",
    )
    _add_mc_remediation_args(p_wi)
    _add_api_ready_args(p_wi)

    p_mco = sub.add_parser(
        "remediate-mco",
        help="Remediate stuck machine-config (annotations, CSRs, MCD restart)",
    )
    _add_mc_remediation_args(p_mco)
    _add_api_ready_args(p_mco)

    p_full = sub.add_parser("install", help="Full end-to-end SNO OpenShift installation")
    p_full.add_argument("--iso-url", dest="iso_url", default=None,
                        help="ISO URL for iDRAC (default: http://<remote-host>:8080/OSs/agent.x86_64.iso)")
    p_full.add_argument(
        "--install-wait-attempts",
        dest="install_wait_attempts",
        type=int,
        default=_default_install_wait_attempts(),
        metavar="N",
        help="Retries for openshift-install wait-for install-complete (~90m each). "
        "Default: env INSTALL_WAIT_ATTEMPTS or 2.",
    )
    p_full.add_argument(
        "--remediation-install-wait-attempts",
        dest="remediation_install_wait_attempts",
        type=int,
        default=None,
        metavar="N",
        help="After primary waits fail: if kubeconfig exists, retry install-complete "
        "up to N more times (~90m each). "
        "Default: env REMEDIATION_INSTALL_WAIT_ATTEMPTS or 0 (off).",
    )
    _add_mc_remediation_args(p_full)
    _add_api_ready_args(p_full)

    # `--state` must be usable on either side of the subcommand. The Makefile
    # lifecycle recipes (preflight, prepare-configs, build-iso, copy-iso,
    # verify-iso, insert, deploy, wait-install, ...) pass it AFTER the
    # subcommand, but argparse routes post-subcommand options to the
    # subparser, which did not know `--state` and aborted with exit 2
    # ("unrecognized arguments: --state ..."). Register `--state` on every
    # subparser with default=SUPPRESS so an after-form value lands in
    # args.state while a main-parser (before-form) value is never clobbered.
    for _sub_parser in sub.choices.values():
        _sub_parser.add_argument(
            "--state",
            dest="state",
            default=argparse.SUPPRESS,
            help="Path to the desired-state YAML (same as the top-level --state)",
        )

    return parser


def _add_mc_remediation_args(parser):
    parser.add_argument(
        "--skip-mc-remediation",
        dest="skip_mc_remediation",
        action="store_true",
        help="Do not run machine-config remediation (align annotations, approve CSRs, "
        "restart MCD) between install-complete wait attempts. Env: SKIP_MC_REMEDIATION=1.",
    )
    parser.add_argument(
        "--mc-remediation-wait-sec",
        dest="mc_remediation_wait_sec",
        type=int,
        default=None,
        metavar="SEC",
        help="Seconds to wait for machine-config recovery after remediation. "
        "Default: env MC_REMEDIATION_WAIT_SEC or 120.",
    )


def _add_api_ready_args(parser):
    parser.add_argument(
        "--api-ready-wait-sec",
        dest="api_ready_wait_sec",
        type=int,
        default=None,
        metavar="SEC",
        help="Max seconds to wait for kube-apiserver /readyz between install-complete "
        "retries (SNO reboot / no-route-to-host). Default: env API_READY_WAIT_SEC or 1800. "
        "Set 0 to disable.",
    )
    parser.add_argument(
        "--api-ready-poll-sec",
        dest="api_ready_poll_sec",
        type=int,
        default=None,
        metavar="SEC",
        help="Seconds between API readiness probes. "
        "Default: env API_READY_POLL_SEC or 15.",
    )
    parser.add_argument(
        "--api-ready-settle-sec",
        dest="api_ready_settle_sec",
        type=int,
        default=None,
        metavar="SEC",
        help="Seconds to settle after API is stably ready before retrying wait-for. "
        "Default: env API_READY_SETTLE_SEC or 90.",
    )
    parser.add_argument(
        "--api-ready-stable-polls",
        dest="api_ready_stable_polls",
        type=int,
        default=None,
        metavar="N",
        help="Consecutive successful /readyz polls required before settle. "
        "Default: env API_READY_STABLE_POLLS or 3.",
    )


DISPATCH = {
    "preflight": cmd_preflight,
    "ensure-ssh-key": cmd_ensure_ssh_key,
    "extract-installer": cmd_extract_installer,
    "prepare-configs": cmd_prepare_configs,
    "build-iso": cmd_build_iso,
    "copy-iso": cmd_copy_iso,
    "verify-iso": cmd_verify_iso,
    "status": cmd_status,
    "eject": cmd_eject,
    "insert": cmd_insert,
    "set-boot-cd": cmd_set_boot_cd,
    "set-boot-hdd": cmd_set_boot_hdd,
    "restart": cmd_restart,
    "power-on": cmd_power_on,
    "power-off": cmd_power_off,
    "wait-power-on": cmd_wait_power_on,
    "deploy": cmd_deploy,
    "wait-install": cmd_wait_install,
    "remediate-mco": cmd_remediate_mco,
    "install": cmd_install,
}


def main():
    parser = build_parser()
    args = parser.parse_args()
    # Single source of truth: load the desired-state spec and merge its
    # values over the built-in DEFAULTS. Process env vars still win over the
    # state file (see resolve_state), so CI can override OCP_VERSION etc.
    try:
        resolve_state(args)
    except InstallerError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    try:
        DISPATCH[args.command](args)
    except InstallerError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
