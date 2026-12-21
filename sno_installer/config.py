"""Configuration resolution.

Reads ``config/sno-state.yaml`` (single source of truth) and exposes the
installer settings as a flat namespace, layering environment overrides and
CLI defaults on top of the state file so the Go-era installer and this Python
installer agree on every value.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

import yaml

from .errors import InstallerError


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge ``override`` into a copy of ``base``."""
    result = dict(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_state(state_path: str) -> Dict[str, Any]:
    """Load and validate the desired-state YAML."""
    path = Path(state_path)
    if not path.is_file():
        raise InstallerError(f"State file not found: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise InstallerError(f"Could not parse state file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise InstallerError(f"State file {path} must be a mapping")
    return data


def _get(state: Dict[str, Any], keys, default: Optional[str] = None) -> Optional[str]:
    node: Any = state
    for key in keys:
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return node if node is not None else default


@dataclass
class Settings:
    """Flat, resolved settings used throughout the installer."""

    # installer internals
    workdir: str = "./workdir"
    src_dir: str = "./abi-master-0"
    installer: str = "./openshift-install"
    ocp_version: str = "5.0.0-ec.6"
    release_image: Optional[str] = None

    # remote / webcache
    remote_user: str = "midu"
    remote_host: str = "192.168.1.22"
    remote_path: str = "/apps/webcache/OSs/"

    # cluster
    cluster_ip: str = "192.168.1.133"

    # secrets / keys (by path, never embedded)
    ssh_key: str = ""
    registry_auth: str = ""
    state_file: str = "config/sno-state.yaml"

    # iDRAC
    idrac_ip: str = "192.168.1.228"
    idrac_user: str = "root"
    idrac_password: Optional[str] = None
    idrac_password_env: str = "IDRAC_PW"
    idrac_password_file: str = "idrac_pw.enc"

    policy: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_state(cls, state: Dict[str, Any]) -> "Settings":
        spec = state.get("spec", {}) if isinstance(state.get("spec"), dict) else {}

        def g(keys, default=None):
            return _get(spec, keys, default)

        openshift = spec.get("openshift", {}) if isinstance(spec.get("openshift"), dict) else {}
        networking = spec.get("networking", {}) if isinstance(spec.get("networking"), dict) else {}
        idrac = spec.get("idrac", {}) if isinstance(spec.get("idrac"), dict) else {}
        webcache = spec.get("webcache", {}) if isinstance(spec.get("webcache"), dict) else {}
        installer = spec.get("installer", {}) if isinstance(spec.get("installer"), dict) else {}
        policy = spec.get("policy", {}) if isinstance(spec.get("policy"), dict) else {}

        return cls(
            workdir=installer.get("workDir") or "./workdir",
            src_dir=installer.get("srcDir") or "./abi-master-0",
            installer=installer.get("installer") or "./openshift-install",
            ocp_version=openshift.get("version") or "5.0.0-ec.6",
            release_image=openshift.get("releaseImage") or openshift.get("release_image"),
            remote_user=webcache.get("user") or "midu",
            remote_host=webcache.get("host") or "192.168.1.22",
            remote_path=webcache.get("remotePath") or "/apps/webcache/OSs/",
            cluster_ip=networking.get("nodeIP") or "192.168.1.133",
            ssh_key=(openshift.get("sshKey") or ""),
            registry_auth=(openshift.get("pullSecretFile") or ""),
            idrac_ip=idrac.get("host") or "192.168.1.228",
            idrac_user=idrac.get("user") or "root",
            idrac_password_env=idrac.get("passwordEnv") or "IDRAC_PW",
            idrac_password_file="idrac_pw.enc",
            policy=policy,
        )


def resolve_settings(
    state_path: str = "config/sno-state.yaml",
) -> Settings:
    """Load state and return resolved settings, applying env overrides."""
    state = load_state(state_path)
    settings = Settings.from_state(state)
    settings.state_file = state_path

    # Environment overrides — mirrors the Go installer's env precedence.
    if os.environ.get("IDRAC_IP"):
        settings.idrac_ip = os.environ["IDRAC_IP"]
    if os.environ.get("IDRAC_USER"):
        settings.idrac_user = os.environ["IDRAC_USER"]
    if os.environ.get("IDRAC_PW"):
        settings.idrac_password = os.environ["IDRAC_PW"]
    release_image = os.environ.get("RELEASE_IMAGE")
    if release_image:
        settings.release_image = release_image
    ocp_version = os.environ.get("OCP_VERSION")
    if ocp_version and not settings.release_image:
        settings.ocp_version = ocp_version
    return settings
