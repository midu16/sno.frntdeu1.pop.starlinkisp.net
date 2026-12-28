#!/usr/bin/env python3
"""Functional tests for idrac_sushy.py — SNO OpenShift installer.

Run with:  pytest test_idrac_sushy.py -v
"""

import argparse
import json
import os
import subprocess
import sys
import textwrap
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import idrac_sushy


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def _real_ca_pem(tmp_path_factory):
    """A real self-signed PEM (the verified-TLS adapter actually loads it)."""
    ca = tmp_path_factory.mktemp("ca") / "idrac-ca.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-keyout", "/dev/null",
         "-out", str(ca), "-nodes", "-subj", "/CN=idrac-test", "-days", "1"],
        check=True, capture_output=True,
    )
    return ca


@pytest.fixture(autouse=True)
def idrac_ca_bundle(_real_ca_pem):
    """Provide a valid IDRAC_CA_BUNDLE + IDRAC_TLS_NAME for every test.

    connect() refuses to talk to the iDRAC without a CA bundle (INV-002:
    TLS verification is never disabled) and needs the certificate CN as
    the TLS name (the factory cert has no subjectAltName). The adapter
    performs a real ssl load_verify_locations on the bundle, so a real
    PEM is generated once per session. Tests that exercise the
    fail-closed paths override this with their own patch.dict.
    """
    env = {"IDRAC_CA_BUNDLE": str(_real_ca_pem), "IDRAC_TLS_NAME": "idrac-test"}
    with patch.dict(os.environ, env):
        yield str(_real_ca_pem)


@pytest.fixture
def default_args():
    """Minimal argparse-like namespace with all defaults populated."""
    return SimpleNamespace(
        ip="192.168.1.228",
        user="root",
        password="testpass",
        workdir="./workdir",
        src_dir="./abi-master-0",
        installer="./openshift-install",
        ocp_version="5.0.0-ec.6",
        release_image=None,
        remote_user="midu",
        remote_host="192.168.1.22",
        remote_path="/apps/webcache/OSs/",
        cluster_ip="192.168.1.133",
        ssh_key=str(Path.home() / ".ssh" / "id_ed25519.pub"),
        registry_auth=str(Path.home() / ".docker" / "config.json"),
        iso_url="http://192.168.1.22:8080/OSs/agent.x86_64.iso",
        attempts=30,
        interval=10,
        command="status",
        install_wait_attempts=2,
        remediation_install_wait_attempts=None,
        skip_mc_remediation=False,
        mc_remediation_wait_sec=None,
        api_ready_wait_sec=0,
        api_ready_poll_sec=1,
        api_ready_settle_sec=0,
        api_ready_stable_polls=1,
    )


@pytest.fixture
def src_tree(tmp_path):
    """Create a realistic source config tree under tmp_path."""
    src = tmp_path / "abi-master-0"
    openshift_dir = src / "openshift"
    openshift_dir.mkdir(parents=True)
    (openshift_dir / "crun.yaml").write_text("kind: MachineConfig\n")
    (openshift_dir / "pao.yaml").write_text("kind: Subscription\n")

    (src / "agent-config.yaml").write_text(textwrap.dedent("""\
        apiVersion: v1alpha1
        metadata:
          name: sno
        rendezvousIP: 192.168.1.133
    """))

    (src / "install-config.yaml").write_text(textwrap.dedent("""\
        apiVersion: v1
        baseDomain: frntdeu1.pop.starlinkisp.net
        metadata:
          name: sno
        pullSecret: '{"auths":{<pull_secret>}}'
        sshKey: 'ssh-ed25519 <ssh_key> <user>@<host>'
    """))

    return src


@pytest.fixture
def registry_auth_file(tmp_path):
    """Create a fake Docker config.json."""
    auth_file = tmp_path / "config.json"
    auth_file.write_text(json.dumps({
        "auths": {"quay.io": {"auth": "dGVzdDp0ZXN0"}}
    }))
    return auth_file


@pytest.fixture
def ssh_key_file(tmp_path):
    """Create a fake SSH public key file."""
    key_file = tmp_path / "id_ed25519.pub"
    key_file.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey user@host\n")
    return key_file


@pytest.fixture
def mock_sushy():
    """Create a mock sushy module with all needed constants and types."""
    mock = MagicMock()
    mock.VIRTUAL_MEDIA_CD = "CD"
    mock.VIRTUAL_MEDIA_HDD = "HDD"
    mock.SYSTEM_POWER_STATE_ON = "On"
    mock.SYSTEM_POWER_STATE_OFF = "Off"
    mock.RESET_TYPE_FORCE_RESTART = "ForceRestart"
    mock.RESET_TYPE_ON = "On"
    mock.RESET_TYPE_FORCE_OFF = "ForceOff"
    mock.exceptions = MagicMock()
    mock.exceptions.ServerSideError = type("ServerSideError", (Exception,), {})

    class FakeHTTPError(Exception):
        """Mimics sushy.exceptions.HTTPError: status_code on the exception."""

        def __init__(self, status_code):
            super().__init__(f"HTTP error {status_code}")
            self.status_code = status_code

    mock.exceptions.HTTPError = FakeHTTPError
    return mock


@pytest.fixture
def mock_idrac(mock_sushy):
    """Full iDRAC mock: root, manager, system, cd_device, oem."""
    system = MagicMock()
    system.model = "PowerEdge R640"
    system.power_state = mock_sushy.SYSTEM_POWER_STATE_ON

    cd_device = MagicMock()
    cd_device.media_types = [mock_sushy.VIRTUAL_MEDIA_CD]
    cd_device.inserted = False
    cd_device.image = None

    # Model real iDRAC behaviour: insert/eject flip the Redfish Inserted flag
    # that cmd_deploy checks before setting the one-time VirtualCD boot.
    def _insert(url):
        cd_device.inserted = True
        cd_device.image = url

    def _eject(*_a, **_k):
        cd_device.inserted = False
        cd_device.image = None

    cd_device.insert_media.side_effect = _insert
    cd_device.eject_media.side_effect = _eject

    oem = MagicMock()

    manager = MagicMock()
    manager.virtual_media.get_members.return_value = [cd_device]
    manager.get_oem_extension.return_value = oem

    manager_collection = MagicMock()
    manager_collection.get_members.return_value = [manager]
    system_collection = MagicMock()
    system_collection.get_members.return_value = [system]

    root = MagicMock()
    root.get_manager_collection.return_value = manager_collection
    root.get_system_collection.return_value = system_collection

    mock_sushy.Sushy.return_value = root

    return {
        "sushy": mock_sushy,
        "root": root,
        "manager": manager,
        "system": system,
        "cd_device": cd_device,
        "oem": oem,
    }


# ---------------------------------------------------------------------------
# Password management
# ---------------------------------------------------------------------------

class TestDecryptPassword:
    def test_file_not_found(self):
        with pytest.raises(idrac_sushy.InstallerError, match="not found"):
            idrac_sushy.decrypt_password("/nonexistent/idrac_pw.enc", "pass")

    def test_decrypt_success(self, tmp_path):
        plain = tmp_path / "plain.txt"
        plain.write_text("supersecret")
        enc = tmp_path / "idrac_pw.enc"
        subprocess.run(
            ["openssl", "enc", "-aes-256-cbc", "-salt", "-pbkdf2",
             "-in", str(plain), "-out", str(enc), "-pass", "pass:mypass"],
            check=True, capture_output=True,
        )
        result = idrac_sushy.decrypt_password(str(enc), passphrase="mypass")
        assert result == "supersecret"

    def test_decrypt_wrong_passphrase(self, tmp_path):
        plain = tmp_path / "plain.txt"
        plain.write_text("supersecret")
        enc = tmp_path / "idrac_pw.enc"
        subprocess.run(
            ["openssl", "enc", "-aes-256-cbc", "-salt", "-pbkdf2",
             "-in", str(plain), "-out", str(enc), "-pass", "pass:mypass"],
            check=True, capture_output=True,
        )
        with pytest.raises(idrac_sushy.InstallerError, match="Decrypt failed"):
            idrac_sushy.decrypt_password(str(enc), passphrase="wrongpass")


class TestResolvePassword:
    def test_from_args(self, default_args):
        default_args.password = "fromargs"
        assert idrac_sushy.resolve_password(default_args) == "fromargs"

    def test_from_env(self, default_args, monkeypatch):
        default_args.password = None
        monkeypatch.setenv("IDRAC_PW", "fromenv")
        assert idrac_sushy.resolve_password(default_args) == "fromenv"

    def test_from_encrypted_file(self, default_args, tmp_path, monkeypatch):
        default_args.password = None
        monkeypatch.delenv("IDRAC_PW", raising=False)
        plain = tmp_path / "plain.txt"
        plain.write_text("fromfile")
        enc = tmp_path / "idrac_pw.enc"
        subprocess.run(
            ["openssl", "enc", "-aes-256-cbc", "-salt", "-pbkdf2",
             "-in", str(plain), "-out", str(enc), "-pass", "pass:test"],
            check=True, capture_output=True,
        )
        monkeypatch.chdir(tmp_path)
        with patch.object(idrac_sushy, "decrypt_password",
                          wraps=lambda f, passphrase=None: "fromfile"):
            result = idrac_sushy.resolve_password(default_args)
        assert result == "fromfile"

    def test_no_password_available(self, default_args, tmp_path, monkeypatch):
        default_args.password = None
        monkeypatch.delenv("IDRAC_PW", raising=False)
        monkeypatch.chdir(tmp_path)
        with pytest.raises(idrac_sushy.InstallerError, match="No iDRAC password"):
            idrac_sushy.resolve_password(default_args)


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------

class TestCheckCommand:
    def test_existing_command(self):
        assert idrac_sushy.check_command("python3") is True

    def test_missing_command(self):
        assert idrac_sushy.check_command("nonexistent_tool_xyz") is False


class TestPreflight:
    # ensure_sshpass must be mocked: with check_command patched to False it
    # takes the real install path (sudo dnf/apt) which blocks on a password
    # prompt whenever the host sudo timestamp cache is cold — an environment
    # dependent hang, not test logic.
    @patch.object(idrac_sushy, "ensure_sshpass", return_value=True)
    @patch.object(idrac_sushy, "ensure_nmstatectl", return_value=True)
    @patch.object(idrac_sushy, "ensure_sushy", return_value=True)
    @patch.object(idrac_sushy, "check_command", return_value=True)
    def test_all_ok(self, mock_check, mock_sushy, mock_nm, mock_sshpass, default_args):
        idrac_sushy.cmd_preflight(default_args)

    @patch.object(idrac_sushy, "ensure_sshpass", return_value=True)
    @patch.object(idrac_sushy, "ensure_nmstatectl", return_value=True)
    @patch.object(idrac_sushy, "ensure_sushy", return_value=True)
    @patch.object(idrac_sushy, "check_command", return_value=False)
    def test_missing_tool_fails(self, mock_check, mock_sushy, mock_nm, mock_sshpass,
                                default_args):
        with pytest.raises(idrac_sushy.InstallerError, match="prerequisites"):
            idrac_sushy.cmd_preflight(default_args)


# ---------------------------------------------------------------------------
# SSH key
# ---------------------------------------------------------------------------

class TestEnsureSSHKey:
    @patch.object(idrac_sushy, "_forget_remote_ssh_host_key")
    @patch.object(idrac_sushy, "_forget_ssh_host_key")
    @patch.object(idrac_sushy, "_probe_passwordless_ssh", return_value=True)
    @patch.object(idrac_sushy, "run_cmd")
    def test_key_exists_passwordless_ok(self, mock_run, mock_probe, mock_forget_local, mock_forget_remote, default_args, ssh_key_file):
        # Passwordless .21 -> .22 already works: no ssh-copy-id needed.
        default_args.ssh_key = str(ssh_key_file)
        idrac_sushy.cmd_ensure_ssh_key(default_args)
        mock_run.assert_not_called()
        mock_probe.assert_called_once_with("midu", "192.168.1.22")
        mock_forget_local.assert_called_once_with("192.168.1.133")
        mock_forget_remote.assert_called_once()

    @patch.object(idrac_sushy, "_forget_remote_ssh_host_key")
    @patch.object(idrac_sushy, "_forget_ssh_host_key")
    @patch.object(idrac_sushy, "_probe_passwordless_ssh", return_value=False)
    @patch.object(idrac_sushy, "run_cmd")
    def test_key_exists_copies(self, mock_run, mock_probe, mock_forget_local, mock_forget_remote, default_args, ssh_key_file):
        # Probe fails (first-time exchange): falls back to ssh-copy-id.
        default_args.ssh_key = str(ssh_key_file)
        with patch.dict(os.environ, {"WEBCACHE_PW": ""}, clear=False):
            idrac_sushy.cmd_ensure_ssh_key(default_args)
        assert mock_run.call_count == 1
        copy_call = mock_run.call_args[0][0]
        assert "ssh-copy-id" in copy_call
        assert "midu@192.168.1.22" in copy_call
        mock_forget_local.assert_called_once_with("192.168.1.133")
        mock_forget_remote.assert_called_once()

    @patch.object(idrac_sushy, "check_command", return_value=True)
    @patch.object(idrac_sushy, "_forget_remote_ssh_host_key")
    @patch.object(idrac_sushy, "_forget_ssh_host_key")
    @patch.object(idrac_sushy, "_probe_passwordless_ssh", return_value=False)
    @patch.object(idrac_sushy, "run_cmd")
    def test_key_copies_with_webcache_pw(self, mock_run, mock_probe, mock_forget_local, mock_forget_remote, mock_check, default_args, ssh_key_file):
        # WEBCACHE_PW (never the iDRAC password) drives the sshpass path.
        default_args.ssh_key = str(ssh_key_file)
        with patch.dict(os.environ, {"WEBCACHE_PW": "wcpass"}, clear=False):
            idrac_sushy.cmd_ensure_ssh_key(default_args)
        assert mock_run.call_count == 1
        copy_call = mock_run.call_args[0][0]
        assert copy_call[0] == "sshpass"
        assert "ssh-copy-id" in copy_call

    @patch.object(idrac_sushy, "_forget_remote_ssh_host_key")
    @patch.object(idrac_sushy, "_forget_ssh_host_key")
    @patch.object(idrac_sushy, "_probe_passwordless_ssh", return_value=False)
    @patch.object(idrac_sushy, "run_cmd")
    def test_key_missing_generates_and_copies(self, mock_run, mock_probe, mock_forget_local, mock_forget_remote, default_args, tmp_path):
        key_path = tmp_path / "new_key.pub"
        default_args.ssh_key = str(key_path)
        with patch.dict(os.environ, {"WEBCACHE_PW": ""}, clear=False):
            idrac_sushy.cmd_ensure_ssh_key(default_args)
        assert mock_run.call_count == 2
        keygen_call = mock_run.call_args_list[0][0][0]
        assert "ssh-keygen" in keygen_call
        mock_forget_local.assert_called_once()
        mock_forget_remote.assert_called_once()


# ---------------------------------------------------------------------------
# Config templating
# ---------------------------------------------------------------------------

class TestTemplateInstallConfig:
    def test_replaces_placeholders(self, tmp_path, src_tree, registry_auth_file, ssh_key_file):
        dst = tmp_path / "install-config.yaml"
        idrac_sushy.template_install_config(
            src_tree / "install-config.yaml",
            dst,
            registry_auth_file,
            ssh_key_file,
        )
        content = dst.read_text()
        assert "<pull_secret>" not in content
        assert "<ssh_key>" not in content
        assert "quay.io" in content
        assert "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5" in content

    def test_preserves_other_fields(self, tmp_path, src_tree, registry_auth_file, ssh_key_file):
        dst = tmp_path / "install-config.yaml"
        idrac_sushy.template_install_config(
            src_tree / "install-config.yaml",
            dst,
            registry_auth_file,
            ssh_key_file,
        )
        content = dst.read_text()
        assert "baseDomain: frntdeu1.pop.starlinkisp.net" in content
        assert "name: sno" in content


# ---------------------------------------------------------------------------
# Prepare configs
# ---------------------------------------------------------------------------

class TestPrepareConfigs:
    def test_creates_workdir_and_copies(self, tmp_path, src_tree, registry_auth_file, ssh_key_file):
        workdir = tmp_path / "workdir"
        args = SimpleNamespace(
            workdir=str(workdir),
            src_dir=str(src_tree),
            registry_auth=str(registry_auth_file),
            ssh_key=str(ssh_key_file),
        )
        idrac_sushy.cmd_prepare_configs(args)

        assert (workdir / "openshift" / "crun.yaml").exists()
        assert (workdir / "openshift" / "pao.yaml").exists()
        assert (workdir / "agent-config.yaml").exists()
        ic = (workdir / "install-config.yaml").read_text()
        assert "quay.io" in ic

    def test_cleans_existing_workdir(self, tmp_path, src_tree, registry_auth_file, ssh_key_file):
        workdir = tmp_path / "workdir"
        workdir.mkdir()
        (workdir / "stale-file.txt").write_text("old data")

        args = SimpleNamespace(
            workdir=str(workdir),
            src_dir=str(src_tree),
            registry_auth=str(registry_auth_file),
            ssh_key=str(ssh_key_file),
        )
        idrac_sushy.cmd_prepare_configs(args)
        assert not (workdir / "stale-file.txt").exists()
        assert (workdir / "agent-config.yaml").exists()

    def test_missing_source_dir_fails(self, tmp_path, registry_auth_file, ssh_key_file):
        args = SimpleNamespace(
            workdir=str(tmp_path / "workdir"),
            src_dir=str(tmp_path / "nonexistent"),
            registry_auth=str(registry_auth_file),
            ssh_key=str(ssh_key_file),
        )
        with pytest.raises(idrac_sushy.InstallerError, match="not found"):
            idrac_sushy.cmd_prepare_configs(args)

    def test_missing_registry_auth_fails(self, tmp_path, src_tree, ssh_key_file):
        args = SimpleNamespace(
            workdir=str(tmp_path / "workdir"),
            src_dir=str(src_tree),
            registry_auth=str(tmp_path / "no_config.json"),
            ssh_key=str(ssh_key_file),
        )
        with pytest.raises(idrac_sushy.InstallerError, match="Registry auth not found"):
            idrac_sushy.cmd_prepare_configs(args)


# ---------------------------------------------------------------------------
# Extract installer
# ---------------------------------------------------------------------------

class TestExtractInstaller:
    @patch.object(idrac_sushy, "run_cmd")
    def test_extracts_installer(self, mock_run, default_args, registry_auth_file):
        default_args.registry_auth = str(registry_auth_file)
        mock_run.return_value = MagicMock(
            stdout="Pull From: quay.io/openshift-release-dev/ocp-release@sha256:abc123\n",
            returncode=0,
        )
        idrac_sushy.cmd_extract_installer(default_args)
        assert mock_run.call_count == 2
        first_call = mock_run.call_args_list[0][0][0]
        assert "oc" in first_call
        assert "release" in first_call
        assert "info" in first_call

    def test_release_image_from_version(self, default_args, monkeypatch):
        monkeypatch.delenv("RELEASE_IMAGE", raising=False)
        default_args.ocp_version = "5.0.0-ec.6"
        default_args.release_image = None
        assert idrac_sushy._resolve_release_image(default_args) == (
            "quay.io/openshift-release-dev/ocp-release:5.0.0-ec.6-x86_64"
        )

    def test_release_image_override_wins(self, default_args):
        default_args.ocp_version = "5.0.0-ec.6"
        default_args.release_image = "registry.example.com/ocp-release:custom-x86_64"
        assert idrac_sushy._resolve_release_image(default_args) == (
            "registry.example.com/ocp-release:custom-x86_64"
        )

    def test_release_image_env_override(self, default_args, monkeypatch):
        monkeypatch.setenv("RELEASE_IMAGE", "registry.example.com/env-image:tag")
        default_args.ocp_version = "5.0.0-ec.6"
        default_args.release_image = None
        assert idrac_sushy._resolve_release_image(default_args) == (
            "registry.example.com/env-image:tag"
        )

    def test_invalid_version_rejected(self, default_args, monkeypatch):
        monkeypatch.delenv("RELEASE_IMAGE", raising=False)
        default_args.ocp_version = "not-a-version"
        default_args.release_image = None
        with pytest.raises(idrac_sushy.InstallerError, match="Invalid OCP version"):
            idrac_sushy._resolve_release_image(default_args)

    @patch.object(idrac_sushy, "run_cmd")
    def test_no_digest_fails(self, mock_run, default_args, registry_auth_file):
        default_args.registry_auth = str(registry_auth_file)
        mock_run.return_value = MagicMock(stdout="some unrelated output\n", returncode=0)
        with pytest.raises(idrac_sushy.InstallerError, match="digest"):
            idrac_sushy.cmd_extract_installer(default_args)

    def test_missing_auth_file_fails(self, default_args, tmp_path):
        default_args.registry_auth = str(tmp_path / "nonexistent.json")
        with pytest.raises(idrac_sushy.InstallerError, match="Registry auth not found"):
            idrac_sushy.cmd_extract_installer(default_args)


# ---------------------------------------------------------------------------
# Build ISO
# ---------------------------------------------------------------------------

class TestBuildISO:
    @patch.object(idrac_sushy, "run_cmd")
    def test_build_success(self, mock_run, default_args, tmp_path):
        workdir = tmp_path / "workdir"
        workdir.mkdir()
        iso = workdir / "agent.x86_64.iso"
        iso.write_bytes(b"\x00" * 1024)
        default_args.workdir = str(workdir)
        installer = tmp_path / "openshift-install"
        installer.touch()
        default_args.installer = str(installer)

        idrac_sushy.cmd_build_iso(default_args)
        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        assert "agent" in cmd
        assert "create" in cmd
        assert "image" in cmd

    def test_missing_installer_fails(self, default_args, tmp_path):
        default_args.installer = str(tmp_path / "nonexistent")
        with pytest.raises(idrac_sushy.InstallerError, match="Installer not found"):
            idrac_sushy.cmd_build_iso(default_args)

    @patch.object(idrac_sushy, "run_cmd")
    def test_missing_iso_after_build_fails(self, mock_run, default_args, tmp_path):
        workdir = tmp_path / "workdir"
        workdir.mkdir()
        default_args.workdir = str(workdir)
        installer = tmp_path / "openshift-install"
        installer.touch()
        default_args.installer = str(installer)

        with pytest.raises(idrac_sushy.InstallerError, match="ISO not found"):
            idrac_sushy.cmd_build_iso(default_args)


# ---------------------------------------------------------------------------
# Copy ISO
# ---------------------------------------------------------------------------

class TestCopyISO:
    @patch.object(idrac_sushy, "_remote_verify_iso")
    @patch.object(idrac_sushy, "run_cmd")
    def test_copy_success(self, mock_run, mock_verify, default_args, tmp_path):
        workdir = tmp_path / "workdir"
        workdir.mkdir()
        (workdir / "agent.x86_64.iso").write_bytes(b"\x00" * 512)
        default_args.workdir = str(workdir)

        with patch.dict(os.environ, {"ISO_HTTP_PROBE": ""}, clear=False):
            idrac_sushy.cmd_copy_iso(default_args)
        assert mock_run.call_count == 2  # ISO + SHA-256 sidecar
        assert mock_run.call_args_list[0][0][0][0] == "scp"
        assert "midu@192.168.1.22:/apps/webcache/OSs/" in mock_run.call_args_list[0][0][0][-1]
        assert mock_run.call_args_list[1][0][0][-1].endswith("agent.x86_64.iso.sha256")
        mock_verify.assert_called_once()

    @patch.object(idrac_sushy, "_remote_verify_iso")
    @patch.object(idrac_sushy, "_timing_pause")
    @patch.object(idrac_sushy, "_probe_agent_iso_http")
    @patch.object(idrac_sushy, "run_cmd")
    def test_copy_runs_http_probe_when_enabled(self, mock_run, mock_probe, mock_pause, mock_verify, default_args, tmp_path):
        workdir = tmp_path / "workdir"
        workdir.mkdir()
        (workdir / "agent.x86_64.iso").write_bytes(b"\x00" * 512)
        default_args.workdir = str(workdir)
        default_args.iso_url = "http://192.168.1.22:8080/OSs/agent.x86_64.iso"

        with patch.dict(os.environ, {"ISO_HTTP_PROBE": "1"}, clear=False):
            idrac_sushy.cmd_copy_iso(default_args)
        mock_probe.assert_called_once_with(default_args.iso_url)

    def test_missing_iso_fails(self, default_args, tmp_path):
        default_args.workdir = str(tmp_path / "empty")
        with pytest.raises(idrac_sushy.InstallerError, match="ISO not found"):
            idrac_sushy.cmd_copy_iso(default_args)


# ---------------------------------------------------------------------------
# Verify ISO (pre-iDRAC signature gate)
# ---------------------------------------------------------------------------

class TestVerifyISO:
    def test_sha256_sidecar_format(self, tmp_path):
        iso = tmp_path / "agent.x86_64.iso"
        iso.write_bytes(b"abc")
        digest = idrac_sushy._sha256_file(iso)
        idrac_sushy._write_iso_sidecar(tmp_path, iso, digest)
        assert idrac_sushy._iso_sidecar_path(tmp_path).read_text() == (
            f"{digest}  agent.x86_64.iso\n"
        )

    @patch.object(idrac_sushy, "_remote_verify_iso")
    def test_verify_ok(self, mock_verify, default_args, tmp_path):
        (tmp_path / "agent.x86_64.iso").write_bytes(b"abc")
        default_args.workdir = str(tmp_path)
        idrac_sushy.cmd_verify_iso(default_args)
        mock_verify.assert_called_once()

    def test_verify_missing_iso_fails(self, default_args, tmp_path):
        default_args.workdir = str(tmp_path / "empty")
        with pytest.raises(idrac_sushy.InstallerError, match="ISO not found"):
            idrac_sushy.cmd_verify_iso(default_args)

    def test_remote_verify_failure_raises(self, default_args):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = type("R", (), {
                "returncode": 1, "stdout": "agent.x86_64.iso: FAILED\n", "stderr": "",
            })()
            with pytest.raises(idrac_sushy.InstallerError, match="signature verification failed"):
                idrac_sushy._remote_verify_iso(default_args)


# ---------------------------------------------------------------------------
# Wait install
# ---------------------------------------------------------------------------

class TestWaitInstall:
    # Hermetic guards: the completion short-circuit must never leak onto the
    # live network from unit tests.
    @pytest.fixture(autouse=True)
    def _no_live_probes(self):
        with patch.object(idrac_sushy, "_cluster_api_ready", return_value=False), \
             patch.object(idrac_sushy, "_cluster_operators_green", return_value=None), \
             patch.object(idrac_sushy, "_ensure_kubeconfig_reachable", return_value=False):
            yield

    @patch.object(idrac_sushy, "_eject_virtual_media_best_effort")
    @patch.object(idrac_sushy, "_run_wait_for_install_complete", return_value=(0, False))
    def test_wait_calls_installer(self, mock_run, mock_eject, default_args, tmp_path):
        installer = tmp_path / "openshift-install"
        installer.touch()
        default_args.installer = str(installer)
        default_args.workdir = str(tmp_path / "workdir")

        idrac_sushy.cmd_wait_install(default_args)
        cmd = mock_run.call_args[0][0]
        assert "wait-for" in cmd
        assert "install-complete" in cmd
        assert mock_run.call_count == 1

    @patch.object(idrac_sushy, "_eject_virtual_media_best_effort")
    @patch.object(idrac_sushy, "wait_for_api_ready", return_value=True)
    @patch.object(idrac_sushy, "_run_wait_for_install_complete")
    def test_wait_retries_on_failure(self, mock_run, mock_api, mock_eject, default_args, tmp_path):
        installer = tmp_path / "openshift-install"
        installer.touch()
        workdir = tmp_path / "workdir"
        (workdir / "auth").mkdir(parents=True)
        (workdir / "auth" / "kubeconfig").write_text(
            "apiVersion: v1\nclusters:\n- cluster:\n    server: https://192.168.1.133:6443\n"
        )
        default_args.installer = str(installer)
        default_args.workdir = str(workdir)
        default_args.install_wait_attempts = 2
        mock_run.side_effect = [(6, False), (0, False)]

        with patch.object(idrac_sushy, "maybe_remediate_machine_config") as mock_mco:
            idrac_sushy.cmd_wait_install(default_args)
            mock_mco.assert_called_once()
        assert mock_run.call_count == 2
        # post-failure + pre-retry
        assert mock_api.call_count == 2

    @patch.object(idrac_sushy, "wait_for_api_ready", return_value=True)
    @patch.object(idrac_sushy, "_run_wait_for_install_complete")
    def test_wait_raises_after_exhausting_attempts(self, mock_run, mock_api, default_args, tmp_path):
        installer = tmp_path / "openshift-install"
        installer.touch()
        default_args.installer = str(installer)
        default_args.workdir = str(tmp_path / "workdir")
        default_args.install_wait_attempts = 2
        mock_run.side_effect = [(6, False), (6, False)]

        with pytest.raises(subprocess.CalledProcessError):
            idrac_sushy.cmd_wait_install(default_args)
        assert mock_run.call_count == 2

    @patch.object(idrac_sushy, "_eject_virtual_media_best_effort")
    @patch.object(idrac_sushy, "_run_wait_for_install_complete")
    def test_wait_restarts_on_stale_cluster(self, mock_run, mock_eject, default_args, tmp_path):
        # Cached cluster id 404s (node reboot wiped the service DB):
        # restart wait-for without needing a kubeconfig; a fresh process
        # re-resolves the cluster by infra-env id from the state file.
        installer = tmp_path / "openshift-install"
        installer.touch()
        default_args.installer = str(installer)
        default_args.workdir = str(tmp_path / "workdir")
        default_args.install_wait_attempts = 2
        mock_run.side_effect = [(-15, True), (0, False)]

        idrac_sushy.cmd_wait_install(default_args)
        assert mock_run.call_count == 2

    @patch.object(idrac_sushy, "_run_wait_for_install_complete")
    def test_wait_raises_after_stale_attempts_exhausted(self, mock_run, default_args, tmp_path):
        installer = tmp_path / "openshift-install"
        installer.touch()
        default_args.installer = str(installer)
        default_args.workdir = str(tmp_path / "workdir")
        default_args.install_wait_attempts = 2
        mock_run.side_effect = [(-15, True), (-15, True)]

        with pytest.raises(subprocess.CalledProcessError):
            idrac_sushy.cmd_wait_install(default_args)
        assert mock_run.call_count == 2

    def test_stale_cluster_404_count(self):
        text = (
            'time="x" level=info msg="Unable to retrieve cluster metadata from '
            'Agent Rest API: [GET /v2/clusters/{cluster_id}][404] v2GetClusterNotFound"\n'
            'time="x" level=info msg="Unable to retrieve cluster metadata from '
            'Agent Rest API: [GET /v2/clusters/{cluster_id}][500] v2GetClusterInternalServerError"\n'
            'time="x" level=info msg="something else [404]"\n'
        )
        assert idrac_sushy._stale_cluster_404_count(text) == 1
        assert idrac_sushy._stale_cluster_404_count("") == 0

    def test_run_wait_for_install_complete_kills_stale_cluster(self, tmp_path, monkeypatch):
        # Fake wait-for process that never exits; its log grows with
        # cluster-metadata 404s and the agent API answers -> watchdog must
        # terminate it and report stale_cluster=True.
        monkeypatch.setenv("INSTALL_WAIT_STALE_CLUSTER_404S", "2")
        monkeypatch.setenv("INSTALL_WAIT_STALE_POLL_SEC", "1")
        log = tmp_path / ".openshift_install.log"
        log.write_text("")
        written = []

        def _poll():
            if not written:  # first poll: log has grown with two 404 lines
                written.append(True)
                log.write_text(
                    'msg="Unable to retrieve cluster metadata [GET /v2/clusters/x][404] v2GetClusterNotFound"\n'
                    'msg="Unable to retrieve cluster metadata [GET /v2/clusters/x][404] v2GetClusterNotFound"\n'
                )
            return None

        proc = MagicMock()
        proc.poll.side_effect = _poll
        proc.returncode = -15
        with patch.object(idrac_sushy.subprocess, "Popen", return_value=proc), \
             patch.object(idrac_sushy, "_agent_api_up", return_value=True):
            rc, stale = idrac_sushy._run_wait_for_install_complete(
                ["openshift-install", "agent", "wait-for"], str(tmp_path), MagicMock())
        assert stale is True
        assert rc == -15
        proc.terminate.assert_called_once()

    def test_missing_installer_fails(self, default_args, tmp_path):
        default_args.installer = str(tmp_path / "nonexistent")
        with pytest.raises(idrac_sushy.InstallerError, match="Installer not found"):
            idrac_sushy.cmd_wait_install(default_args)

    @patch.object(idrac_sushy, "wait_for_api_ready", return_value=True)
    @patch.object(idrac_sushy, "cmd_wait_install")
    def test_maybe_remediate_runs_second_wait_round(
        self, mock_inner, mock_api, default_args, tmp_path,
    ):
        installer = tmp_path / "openshift-install"
        installer.touch()
        workdir = tmp_path / "workdir"
        (workdir / "auth").mkdir(parents=True)
        (workdir / "auth" / "kubeconfig").write_text("kubeconfig-placeholder\n")
        default_args.installer = str(installer)
        default_args.workdir = str(workdir)
        default_args.install_wait_attempts = 2
        default_args.remediation_install_wait_attempts = 2

        mock_inner.side_effect = [
            subprocess.CalledProcessError(6, [str(installer)]),
            None,
        ]
        with patch.object(idrac_sushy, "maybe_remediate_machine_config") as mock_mco:
            idrac_sushy.cmd_wait_install_maybe_remediate(default_args)
            mock_mco.assert_called_once()
        assert mock_inner.call_count == 2
        mock_api.assert_called_once()

    def test_maybe_remediate_no_kubeconfig_reraises(self, default_args, tmp_path):
        installer = tmp_path / "openshift-install"
        installer.touch()
        default_args.installer = str(installer)
        default_args.workdir = str(tmp_path / "workdir")
        default_args.remediation_install_wait_attempts = 2
        err = subprocess.CalledProcessError(6, [str(installer)])
        with patch.object(idrac_sushy, "cmd_wait_install", side_effect=err):
            with pytest.raises(subprocess.CalledProcessError):
                idrac_sushy.cmd_wait_install_maybe_remediate(default_args)


class TestApiReadyGate:
    def test_kubeconfig_api_server_parse(self, tmp_path):
        kc = tmp_path / "kubeconfig"
        kc.write_text(
            "apiVersion: v1\nclusters:\n- cluster:\n"
            "    server: https://api.sno.frntdeu1.pop.starlinkisp.net:6443\n"
        )
        assert (
            idrac_sushy._kubeconfig_api_server(kc)
            == "https://api.sno.frntdeu1.pop.starlinkisp.net:6443"
        )

    def test_install_log_suggests_api_outage(self, tmp_path):
        workdir = tmp_path / "workdir"
        workdir.mkdir()
        (workdir / ".openshift_install.log").write_text(
            'dial tcp 192.168.1.133:6443: connect: no route to host\n'
        )
        assert idrac_sushy._install_log_suggests_api_outage(workdir) is True
        (workdir / ".openshift_install.log").write_text("all good\n")
        assert idrac_sushy._install_log_suggests_api_outage(workdir) is False

    def test_wait_for_api_ready_disabled(self, tmp_path, default_args):
        default_args.api_ready_wait_sec = 0
        kc = tmp_path / "kubeconfig"
        kc.write_text("clusters:\n- cluster:\n    server: https://127.0.0.1:6443\n")
        assert idrac_sushy.wait_for_api_ready(kc, args=default_args) is True

    @patch.object(idrac_sushy, "_any_api_ready")
    def test_wait_for_api_ready_stable_then_settle(self, mock_ready, tmp_path, default_args):
        default_args.api_ready_wait_sec = 30
        default_args.api_ready_poll_sec = 1
        default_args.api_ready_settle_sec = 0
        default_args.api_ready_stable_polls = 2
        mock_ready.side_effect = [
            (False, None),
            (True, "https://192.168.1.133:6443"),
            (True, "https://192.168.1.133:6443"),
        ]
        kc = tmp_path / "kubeconfig"
        kc.write_text("clusters:\n- cluster:\n    server: https://192.168.1.133:6443\n")
        with patch.object(idrac_sushy.time, "sleep") as mock_sleep:
            assert idrac_sushy.wait_for_api_ready(kc, args=default_args) is True
        assert mock_ready.call_count == 3
        # one poll sleep after the miss; settle is 0
        assert mock_sleep.call_count >= 1

    @patch.object(idrac_sushy, "_any_api_ready", return_value=(False, None))
    def test_wait_for_api_ready_timeout(self, mock_ready, tmp_path, default_args):
        default_args.api_ready_wait_sec = 2
        default_args.api_ready_poll_sec = 1
        default_args.api_ready_settle_sec = 0
        default_args.api_ready_stable_polls = 1
        kc = tmp_path / "kubeconfig"
        kc.write_text("clusters:\n- cluster:\n    server: https://192.168.1.133:6443\n")
        with patch.object(idrac_sushy.time, "sleep"):
            with patch.object(idrac_sushy.time, "monotonic", side_effect=[0, 0.5, 1.5, 2.5]):
                assert idrac_sushy.wait_for_api_ready(kc, args=default_args) is False


class TestMcRemediation:
    def test_matches_mcd_issue(self):
        assert idrac_sushy._matches_mcd_issue(
            "open /etc/machine-config-daemon/currentconfig: no such file"
        )
        assert not idrac_sushy._matches_mcd_issue("All is well")

    def test_maybe_remediate_runs_core_steps(self, tmp_path, default_args):
        kc = tmp_path / "kubeconfig"
        kc.write_text("api\n")
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    idrac_sushy,
                    "_machine_config_diagnostic_text",
                    return_value="currentconfig missing",
                )
            )
            stack.enter_context(patch.object(idrac_sushy, "_matches_mcd_issue", return_value=True))
            stack.enter_context(patch.object(idrac_sushy, "_co_machine_config_degraded", return_value=True))
            stack.enter_context(patch.object(idrac_sushy, "_mcp_master_needs_work", return_value=True))
            stack.enter_context(patch.object(idrac_sushy, "_parse_node_names_from_messages", return_value=[]))
            stack.enter_context(patch.object(idrac_sushy, "_master_node_names", return_value=["master-0"]))
            stack.enter_context(
                patch.object(idrac_sushy, "_pool_rendered_config", return_value="rendered-master-abc")
            )
            stack.enter_context(patch.object(idrac_sushy, "_machineconfig_exists", return_value=True))
            mock_align = stack.enter_context(
                patch.object(idrac_sushy, "_align_node_mc_annotations", return_value=True)
            )
            mock_csr = stack.enter_context(
                patch.object(idrac_sushy, "_approve_pending_csrs", return_value=2)
            )
            stack.enter_context(patch.object(idrac_sushy, "_workload_pinning_bytes", return_value=None))
            stack.enter_context(patch.object(idrac_sushy, "_clear_stale_node_mc_state", return_value=False))
            stack.enter_context(
                patch.object(
                    idrac_sushy,
                    "_oc_json",
                    return_value={"metadata": {"annotations": {}}},
                )
            )
            mock_mcd = stack.enter_context(
                patch.object(idrac_sushy, "_restart_mcd_pods", return_value=1)
            )
            stack.enter_context(patch.object(idrac_sushy, "_wait_machine_config_recovery"))
            stack.enter_context(patch.object(idrac_sushy.shutil, "which", return_value="/usr/bin/oc"))
            assert idrac_sushy.maybe_remediate_machine_config(kc, default_args) is True
        mock_csr.assert_called_once()
        mock_align.assert_called_once()
        mock_mcd.assert_called_once_with(str(kc.resolve()), ["master-0"])

    def test_maybe_remediate_skips_when_no_issue(self, tmp_path, default_args):
        kc = tmp_path / "kubeconfig"
        kc.write_text("api\n")
        with patch.object(idrac_sushy, "_matches_mcd_issue", return_value=False):
            assert idrac_sushy.maybe_remediate_machine_config(kc, default_args) is False

    def test_skip_mc_remediation_flag(self, default_args):
        default_args.skip_mc_remediation = True
        assert idrac_sushy._skip_mc_remediation(default_args) is True


# ---------------------------------------------------------------------------
# iDRAC operations (sushy)
# ---------------------------------------------------------------------------

class TestIDRACConnect:
    def test_connect_verifies_against_ca_bundle(self, mock_idrac, idrac_ca_bundle):
        env = {"IDRAC_CA_BUNDLE": idrac_ca_bundle,
               "IDRAC_TLS_NAME": "idrac-test"}
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]), \
                patch.dict(os.environ, env):
            root, manager, system = idrac_sushy.connect("1.2.3.4", "root", "pass")
        sushy_mod = mock_idrac["sushy"]
        conn = sushy_mod.connector.Connector.return_value
        sushy_mod.connector.Connector.assert_called_once_with(
            "https://idrac-test", verify=env["IDRAC_CA_BUNDLE"])
        sushy_mod.Sushy.assert_called_once_with(
            "https://idrac-test", username="root", password="pass",
            connector=conn,
        )
        conn._session.mount.assert_called_once()
        mounted_args = conn._session.mount.call_args[0]
        assert mounted_args[0] == "https://"
        assert root == mock_idrac["root"]
        assert manager == mock_idrac["manager"]
        assert system == mock_idrac["system"]

    def test_connect_fails_closed_without_tls_name(self, mock_idrac):
        with patch.dict(os.environ, {"IDRAC_TLS_NAME": ""}), \
                patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            with pytest.raises(idrac_sushy.InstallerError) as exc:
                idrac_sushy.connect("1.2.3.4", "root", "pass")
        assert "IDRAC_TLS_NAME" in str(exc.value)
        mock_idrac["sushy"].Sushy.assert_not_called()

    def test_assert_cert_fingerprint_rejects_mismatch(self):
        with pytest.raises(idrac_sushy.InstallerError):
            idrac_sushy._assert_cert_fingerprint(b"der-bytes", "0" * 64)

    def test_assert_cert_fingerprint_accepts_match(self):
        der = b"der-bytes"
        fp = __import__("hashlib").sha256(der).hexdigest()
        idrac_sushy._assert_cert_fingerprint(der, fp.upper())

    def test_connect_fails_closed_without_bundle(self, mock_idrac):
        with patch.dict(os.environ, {"IDRAC_CA_BUNDLE": ""}), \
                patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            with pytest.raises(idrac_sushy.InstallerError) as exc:
                idrac_sushy.connect("1.2.3.4", "root", "pass")
        assert "IDRAC_CA_BUNDLE" in str(exc.value)
        mock_idrac["sushy"].Sushy.assert_not_called()

    def test_connect_fails_closed_missing_bundle_file(self, mock_idrac, tmp_path):
        missing = tmp_path / "missing-ca.pem"
        with patch.dict(os.environ, {"IDRAC_CA_BUNDLE": str(missing)}), \
                patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            with pytest.raises(idrac_sushy.InstallerError):
                idrac_sushy.connect("1.2.3.4", "root", "pass")
        mock_idrac["sushy"].Sushy.assert_not_called()


class TestFindCDDevice:
    def test_finds_cd(self, mock_idrac):
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            cd = idrac_sushy.find_cd_device(mock_idrac["manager"])
        assert cd == mock_idrac["cd_device"]

    def test_returns_none_when_no_cd(self, mock_idrac):
        mock_idrac["cd_device"].media_types = ["Floppy"]
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            cd = idrac_sushy.find_cd_device(mock_idrac["manager"])
        assert cd is None


class TestRequireCD:
    def test_raises_when_no_cd(self, mock_idrac):
        mock_idrac["manager"].virtual_media.get_members.return_value = []
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            with pytest.raises(idrac_sushy.InstallerError, match="VirtualCD"):
                idrac_sushy.require_cd(mock_idrac["manager"])


class TestIDRACStatus:
    def test_prints_status(self, mock_idrac, default_args, capsys):
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            with patch.object(idrac_sushy, "connect",
                              return_value=(mock_idrac["root"], mock_idrac["manager"], mock_idrac["system"])):
                idrac_sushy.cmd_status(default_args)
        out = capsys.readouterr().out
        assert "PowerEdge R640" in out
        assert "On" in out


class TestIDRACEject:
    def test_eject_success(self, mock_idrac, default_args):
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            with patch.object(idrac_sushy, "connect",
                              return_value=(mock_idrac["root"], mock_idrac["manager"], mock_idrac["system"])):
                idrac_sushy.cmd_eject(default_args)
        mock_idrac["cd_device"].eject_media.assert_called_once()

    def test_eject_nothing_mounted(self, mock_idrac, default_args, capsys):
        ServerSideError = mock_idrac["sushy"].exceptions.ServerSideError
        mock_idrac["cd_device"].eject_media.side_effect = ServerSideError("no media")
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            with patch.object(idrac_sushy, "connect",
                              return_value=(mock_idrac["root"], mock_idrac["manager"], mock_idrac["system"])):
                idrac_sushy.cmd_eject(default_args)
        out = capsys.readouterr().out
        assert "nothing to eject" in out.lower()


class TestIDRACInsert:
    @patch("time.sleep")
    def test_insert_success(self, mock_sleep, mock_idrac, default_args):
        default_args.iso_url = "http://192.168.1.22:8080/OSs/agent.x86_64.iso"
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            with patch.object(idrac_sushy, "connect",
                              return_value=(mock_idrac["root"], mock_idrac["manager"], mock_idrac["system"])):
                idrac_sushy.cmd_insert(default_args)
        mock_idrac["cd_device"].insert_media.assert_called_once_with(default_args.iso_url)

    def test_insert_redfish_error(self, mock_idrac, default_args):
        ServerSideError = mock_idrac["sushy"].exceptions.ServerSideError
        mock_idrac["cd_device"].insert_media.side_effect = ServerSideError("Connection refused")
        default_args.iso_url = "http://192.168.1.22:8080/OSs/agent.x86_64.iso"
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            with patch.object(idrac_sushy, "connect",
                              return_value=(mock_idrac["root"], mock_idrac["manager"], mock_idrac["system"])):
                with pytest.raises(idrac_sushy.InstallerError, match="Virtual media insert failed"):
                    idrac_sushy.cmd_insert(default_args)


class TestIDRACSetBootCD:
    def test_set_boot_cd(self, mock_idrac, default_args):
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            with patch.object(idrac_sushy, "connect",
                              return_value=(mock_idrac["root"], mock_idrac["manager"], mock_idrac["system"])):
                idrac_sushy.cmd_set_boot_cd(default_args)
        mock_idrac["oem"].set_virtual_boot_device.assert_called_once_with(
            "CD", persistent=False, manager=mock_idrac["manager"],
        )


class TestIDRACSetBootHDD:
    def test_set_boot_hdd(self, mock_idrac, default_args):
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            with patch.object(idrac_sushy, "connect",
                              return_value=(mock_idrac["root"], mock_idrac["manager"], mock_idrac["system"])):
                idrac_sushy.cmd_set_boot_hdd(default_args)
        mock_idrac["oem"].set_virtual_boot_device.assert_called_once_with(
            "HDD", persistent=False, manager=mock_idrac["manager"],
        )


class TestPersistentBootDisk:
    SYSTEM_PATH = "/redfish/v1/Systems/System.Embedded.1"

    def test_set_persistent_boot_disk(self):
        system = MagicMock()
        system.path = self.SYSTEM_PATH
        system.boot.enabled = "Continuous"
        system.boot.target = "BootSource.HDD"
        enabled, target = idrac_sushy.set_persistent_boot_disk(system, persistent=True)
        system._conn.patch.assert_called_once_with(
            self.SYSTEM_PATH,
            data={"Boot": {"BootSourceOverrideEnabled": "Continuous",
                           "BootSourceOverrideTarget": "Hdd"}},
        )
        assert "Continuous" in enabled
        assert "HDD" in target

    def test_set_persistent_boot_disk_sushy_enum_repr(self):
        # Live iDRAC readback via sushy returns enum reprs, not plain
        # strings; verification must accept them (regression: a
        # case-sensitive "Continuous" check aborted run 50840666569
        # after the eject had already succeeded).
        system = MagicMock()
        system.path = self.SYSTEM_PATH
        system.boot.enabled = "BootSourceOverrideEnabled.CONTINUOUS"
        system.boot.target = "BootSource.HDD"
        enabled, target = idrac_sushy.set_persistent_boot_disk(system, persistent=True)
        assert "CONTINUOUS" in enabled
        assert "HDD" in target

    def test_clear_persistent_boot_disk(self):
        system = MagicMock()
        system.path = self.SYSTEM_PATH
        idrac_sushy.set_persistent_boot_disk(system, persistent=False)
        system._conn.patch.assert_called_once_with(
            self.SYSTEM_PATH,
            data={"Boot": {"BootSourceOverrideEnabled": "Disabled"}},
        )

    def test_persistent_boot_disk_verify_failure(self):
        system = MagicMock()
        system.path = self.SYSTEM_PATH
        system.boot.enabled = "Once"  # read-back did not stick
        system.boot.target = "BootSource.NONE"
        with pytest.raises(idrac_sushy.InstallerError, match="not applied"):
            idrac_sushy.set_persistent_boot_disk(system, persistent=True)


class TestWaitInstallShortCircuit:
    @patch.object(idrac_sushy, "_warn_kubeconfig_dns")
    @patch.object(idrac_sushy, "_eject_virtual_media_best_effort")
    @patch.object(idrac_sushy, "_cluster_operators_green", return_value=True)
    @patch.object(idrac_sushy, "_cluster_api_ready", return_value=True)
    @patch.object(idrac_sushy, "_run_wait_for_install_complete", return_value=(0, False))
    def test_wait_short_circuits_when_installed(self, mock_run, mock_api, mock_green,
                                                mock_eject, mock_dns, default_args, tmp_path):
        # Settled clusters re-assert evaluation conditions the installer's
        # strict sweep rejects; when the API serves and all operators are
        # Available the wait step must declare completion directly.
        installer = tmp_path / "openshift-install"
        installer.touch()
        workdir = tmp_path / "workdir"
        (workdir / "auth").mkdir(parents=True)
        (workdir / "auth" / "kubeconfig").write_text(
            "apiVersion: v1\nclusters:\n- cluster:\n    server: https://192.168.1.133:6443\n"
        )
        default_args.installer = str(installer)
        default_args.workdir = str(workdir)

        idrac_sushy.cmd_wait_install(default_args)
        mock_run.assert_not_called()          # no wait-for subprocess at all
        mock_eject.assert_called_once()       # media still ejected


class TestEnsureKubeconfigReachable:
    def test_rewrites_unresolvable_fqdn_to_ip(self, default_args, tmp_path):
        kc = tmp_path / "kubeconfig"
        kc.write_text(
            "apiVersion: v1\nclusters:\n- cluster:\n"
            "    server: https://api.sno-hub.frntdeu1.pop.starlinkisp.net:6443\n"
            "    certificate-authority-data: Zm9v\n"
        )
        with patch.object(idrac_sushy.socket, "gethostbyname", side_effect=OSError("nx")):
            changed = idrac_sushy._ensure_kubeconfig_reachable(kc, default_args)
        assert changed is True
        text = kc.read_text()
        assert "server: https://192.168.1.133:6443" in text
        assert "insecure-skip-tls-verify: true" in text
        assert "certificate-authority-data" not in text
        assert kc.with_suffix(".kubeconfig.bak-fqdn").exists() or \
            (tmp_path / "kubeconfig.bak-fqdn").exists()

    def test_noop_when_fqdn_resolves(self, default_args, tmp_path):
        kc = tmp_path / "kubeconfig"
        kc.write_text(
            "apiVersion: v1\nclusters:\n- cluster:\n"
            "    server: https://api.sno-hub.frntdeu1.pop.starlinkisp.net:6443\n"
        )
        with patch.object(idrac_sushy.socket, "gethostbyname", return_value="192.168.1.133"):
            changed = idrac_sushy._ensure_kubeconfig_reachable(kc, default_args)
        assert changed is False
        assert "api.sno-hub.frntdeu1" in kc.read_text()


class TestBootDiskAfterISO:
    def _opener(self, status=200, side_effect=None):
        resp = MagicMock()
        resp.status = status
        opener = MagicMock()
        if side_effect is not None:
            opener.open.side_effect = side_effect
        else:
            opener.open.return_value.__enter__.return_value = resp
        return opener

    def test_success_sets_override(self, default_args, monkeypatch):
        monkeypatch.setenv("IDRAC_ISO_BOOT_WAIT_SEC", "5")
        monkeypatch.setenv("IDRAC_ISO_BOOT_STABILIZE_SEC", "0")
        opener = self._opener()
        system = MagicMock()
        system.boot.enabled = "Continuous"
        system.boot.target = "BootSource.HDD"
        system.boot.boot_order = ["HardDisk.List.1-1", "Optical.iDRACVirtual.1-1"]
        with patch.object(idrac_sushy, "_cluster_api_ready", return_value=False), \
             patch.object(idrac_sushy.urllib.request, "build_opener", return_value=opener), \
             patch.object(idrac_sushy, "connect",
                          return_value=(MagicMock(), MagicMock(), system)):
            idrac_sushy.cmd_set_boot_disk_after_iso(default_args)
        # Disk-first already: no BootOrder PATCH; only the override PATCH.
        system._conn.patch.assert_called_once_with(
            system.path,
            data={"Boot": {"BootSourceOverrideEnabled": "Continuous",
                           "BootSourceOverrideTarget": "Hdd"}},
        )

    def test_agent_api_never_up_pins_boot_disk_anyway(self, default_args, monkeypatch):
        # Agent API never answers within the (tiny) wait window: the step must
        # warn and still pin boot to disk instead of hard-failing, so a missing
        # agent API never leaves the boot override unset (reboot loop risk).
        monkeypatch.setenv("IDRAC_ISO_BOOT_WAIT_SEC", "0")
        monkeypatch.setenv("IDRAC_ISO_BOOT_STABILIZE_SEC", "0")
        opener = self._opener(side_effect=OSError("connection refused"))
        system = MagicMock()
        system.boot.enabled = "Continuous"
        system.boot.target = "BootSource.HDD"
        system.boot.boot_order = ["HardDisk.List.1-1", "Optical.iDRACVirtual.1-1"]
        with patch.object(idrac_sushy.urllib.request, "build_opener", return_value=opener), \
             patch.object(idrac_sushy, "connect",
                          return_value=(MagicMock(), MagicMock(), system)):
            idrac_sushy.cmd_set_boot_disk_after_iso(default_args)
        # Boot override still applied despite the agent API being down.
        system._conn.patch.assert_any_call(
            system.path,
            data={"Boot": {"BootSourceOverrideEnabled": "Continuous",
                           "BootSourceOverrideTarget": "Hdd"}},
        )

    def test_http_error_counts_as_service_up(self, default_args, monkeypatch):
        # urlopen raises HTTPError for 401/404 — that still proves the
        # agent API answered, so the override must be applied.
        monkeypatch.setenv("IDRAC_ISO_BOOT_WAIT_SEC", "5")
        monkeypatch.setenv("IDRAC_ISO_BOOT_STABILIZE_SEC", "0")
        opener = self._opener(
            side_effect=idrac_sushy.urllib.error.HTTPError(
                "url", 401, "unauthorized", {}, None)
        )
        system = MagicMock()
        system.boot.enabled = "Continuous"
        system.boot.target = "BootSource.HDD"
        system.boot.boot_order = ["HardDisk.List.1-1", "Optical.iDRACVirtual.1-1"]
        with patch.object(idrac_sushy.urllib.request, "build_opener", return_value=opener), \
             patch.object(idrac_sushy, "connect",
                          return_value=(MagicMock(), MagicMock(), system)):
            idrac_sushy.cmd_set_boot_disk_after_iso(default_args)
        system._conn.patch.assert_called_once()

    def test_does_not_eject_media(self, default_args, monkeypatch):
        # Ejecting mid-install detaches the loop device backing the
        # live ISO rootfs (EIO on uncached execs).  Media must stay
        # attached until install-complete.
        monkeypatch.setenv("IDRAC_ISO_BOOT_WAIT_SEC", "5")
        monkeypatch.setenv("IDRAC_ISO_BOOT_STABILIZE_SEC", "0")
        opener = self._opener()
        system = MagicMock()
        system.boot.enabled = "Continuous"
        system.boot.target = "BootSource.HDD"
        system.boot.boot_order = ["HardDisk.List.1-1", "Optical.iDRACVirtual.1-1"]
        with patch.object(idrac_sushy.urllib.request, "build_opener", return_value=opener), \
             patch.object(idrac_sushy, "connect",
                          return_value=(MagicMock(), MagicMock(), system)), \
             patch.object(idrac_sushy, "require_cd") as mock_require_cd:
            idrac_sushy.cmd_set_boot_disk_after_iso(default_args)
        mock_require_cd.assert_not_called()

    def test_boot_order_disk_first_reorders(self):
        system = MagicMock()
        system.path = "/redfish/v1/Systems/System.Embedded.1"
        system.boot.boot_order = [
            "Optical.iDRACVirtual.1-1", "HardDisk.List.1-1", "NIC.Integrated.1-1-1",
        ]
        system._conn.patch.side_effect = lambda *a, **k: setattr(
            system.boot, "boot_order",
            ["HardDisk.List.1-1", "Optical.iDRACVirtual.1-1", "NIC.Integrated.1-1-1"])
        result = idrac_sushy.set_boot_order_disk_first(system)
        assert result[0] == "HardDisk.List.1-1"
        system._conn.patch.assert_called_once_with(
            system.path,
            data={"Boot": {"BootOrder": [
                "HardDisk.List.1-1", "Optical.iDRACVirtual.1-1", "NIC.Integrated.1-1-1"]}},
        )

    def test_boot_order_disk_first_noop_when_already_first(self):
        system = MagicMock()
        system.boot.boot_order = ["HardDisk.List.1-1", "Optical.iDRACVirtual.1-1"]
        result = idrac_sushy.set_boot_order_disk_first(system)
        assert result[0] == "HardDisk.List.1-1"
        system._conn.patch.assert_not_called()

    def test_boot_order_disk_first_verify_failure(self):
        system = MagicMock()
        system.boot.boot_order = ["Optical.iDRACVirtual.1-1", "HardDisk.List.1-1"]
        with pytest.raises(idrac_sushy.InstallerError, match="not applied"):
            idrac_sushy.set_boot_order_disk_first(system)


class TestIDRACRestart:
    def test_restart(self, mock_idrac, default_args):
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            with patch.object(idrac_sushy, "connect",
                              return_value=(mock_idrac["root"], mock_idrac["manager"], mock_idrac["system"])):
                idrac_sushy.cmd_restart(default_args)
        mock_idrac["system"].reset_system.assert_called_once_with("ForceRestart")


class TestIDRACPowerOn:
    def test_power_on(self, mock_idrac, default_args):
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            with patch.object(idrac_sushy, "connect",
                              return_value=(mock_idrac["root"], mock_idrac["manager"], mock_idrac["system"])):
                idrac_sushy.cmd_power_on(default_args)
        mock_idrac["system"].reset_system.assert_called_once_with("On")


class TestIDRACPowerOff:
    def test_power_off(self, mock_idrac, default_args):
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            with patch.object(idrac_sushy, "connect",
                              return_value=(mock_idrac["root"], mock_idrac["manager"], mock_idrac["system"])):
                idrac_sushy.cmd_power_off(default_args)
        mock_idrac["system"].reset_system.assert_called_once_with("ForceOff")


class TestIDRACWaitPowerOn:
    @patch("time.sleep")
    def test_immediate_power_on(self, mock_sleep, mock_idrac, default_args):
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            with patch.object(idrac_sushy, "connect",
                              return_value=(mock_idrac["root"], mock_idrac["manager"], mock_idrac["system"])):
                idrac_sushy.cmd_wait_power_on(default_args)

    @patch("time.sleep")
    def test_timeout_raises(self, mock_sleep, mock_idrac, default_args):
        mock_idrac["system"].power_state = "Off"
        default_args.attempts = 2
        default_args.interval = 0
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]):
            with patch.object(idrac_sushy, "connect",
                              return_value=(mock_idrac["root"], mock_idrac["manager"], mock_idrac["system"])):
                with pytest.raises(idrac_sushy.InstallerError, match="Timeout"):
                    idrac_sushy.cmd_wait_power_on(default_args)


class TestIDRACDeploy:
    def _run_deploy(self, args, mock_idrac):
        """Run cmd_deploy with hermetic patches for the boot orchestration.

        - readiness probes return False (never leak to a live network)
        - the OEM SCP import is mocked (its unit tests cover the real call)
        """
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]), \
             patch.object(idrac_sushy, "connect",
                          return_value=(mock_idrac["root"], mock_idrac["manager"],
                                        mock_idrac["system"])), \
             patch.object(idrac_sushy, "_cluster_api_ready", return_value=False), \
             patch.object(idrac_sushy, "_agent_api_up", return_value=False), \
             patch.object(idrac_sushy, "import_one_time_virtualcd_boot") as mock_import:
            idrac_sushy.cmd_deploy(args)
            return mock_import

    @staticmethod
    def _simulate_power_transition(system):
        """reset_system side effect: ForceOff flips state Off, On flips On."""
        def _reset(reset_type):
            if reset_type == "ForceOff":
                system.power_state = "Off"
            elif reset_type == "On":
                system.power_state = "On"
        return _reset

    @patch("time.sleep")
    def test_full_deploy_cycle(self, mock_sleep, mock_idrac, default_args):
        default_args.iso_url = "http://192.168.1.22:8080/OSs/agent.x86_64.iso"
        system = mock_idrac["system"]
        system.reset_system.side_effect = self._simulate_power_transition(system)

        mock_import = self._run_deploy(default_args, mock_idrac)

        mock_idrac["cd_device"].eject_media.assert_called_once()
        mock_idrac["cd_device"].insert_media.assert_called_once_with(default_args.iso_url)
        mock_import.assert_called_once_with(mock_idrac["manager"])
        calls = [c[0][0] for c in system.reset_system.call_args_list]
        # Power cycle, not a warm restart: BootOnce applies on power-ON only.
        assert calls == ["ForceOff", "On"]

    @patch("time.sleep")
    def test_deploy_skips_when_cluster_already_installed(self, mock_sleep, mock_idrac, default_args):
        default_args.iso_url = "http://192.168.1.22:8080/OSs/agent.x86_64.iso"
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]), \
             patch.object(idrac_sushy, "connect") as mock_connect, \
             patch.object(idrac_sushy, "_cluster_api_ready", return_value=True), \
             patch.object(idrac_sushy, "_agent_api_up", return_value=False):
            idrac_sushy.cmd_deploy(default_args)
        mock_connect.assert_not_called()
        mock_idrac["cd_device"].eject_media.assert_not_called()

    @patch("time.sleep")
    def test_deploy_skips_when_agent_iso_already_running(self, mock_sleep, mock_idrac, default_args):
        default_args.iso_url = "http://192.168.1.22:8080/OSs/agent.x86_64.iso"
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]), \
             patch.object(idrac_sushy, "connect") as mock_connect, \
             patch.object(idrac_sushy, "_cluster_api_ready", return_value=False), \
             patch.object(idrac_sushy, "_agent_api_up", return_value=True):
            idrac_sushy.cmd_deploy(default_args)
        mock_connect.assert_not_called()
        mock_idrac["cd_device"].eject_media.assert_not_called()

    @patch("time.sleep")
    def test_deploy_timeout_raises(self, mock_sleep, mock_idrac, default_args):
        default_args.iso_url = "http://192.168.1.22:8080/OSs/agent.x86_64.iso"
        mock_idrac["system"].power_state = "Off"
        with pytest.raises(idrac_sushy.InstallerError, match="Timeout"):
            self._run_deploy(default_args, mock_idrac)

    @patch("time.sleep")
    def test_deploy_polls_until_media_inserted(self, mock_sleep, mock_idrac, default_args):
        # BMC takes time to attach the ISO: Inserted flips False -> True
        # on the second refresh. Deploy must poll, not abort on first check.
        default_args.iso_url = "http://192.168.1.22:8080/OSs/agent.x86_64.iso"
        cd = mock_idrac["cd_device"]
        system = mock_idrac["system"]
        system.power_state = "Off"
        system.reset_system.side_effect = self._simulate_power_transition(system)
        states = iter([False, True])
        cd.inserted = False

        def _refresh(*_a, **_k):
            cd.inserted = next(states)

        cd.refresh.side_effect = _refresh
        with patch.dict(os.environ, {"IDRAC_DEPLOY_INSERT_VERIFY_SEC": "60"}, clear=False):
            self._run_deploy(default_args, mock_idrac)
        calls = [c[0][0] for c in system.reset_system.call_args_list]
        assert calls == ["On"]  # already OFF: only the power-ON half runs

    @patch("time.sleep")
    def test_deploy_media_never_inserted_raises(self, mock_sleep, mock_idrac, default_args):
        default_args.iso_url = "http://192.168.1.22:8080/OSs/agent.x86_64.iso"
        cd = mock_idrac["cd_device"]
        cd.insert_media.side_effect = None  # mount "succeeds" but flag never flips
        cd.inserted = False
        with patch.dict(os.environ, {"IDRAC_DEPLOY_INSERT_VERIFY_SEC": "0"}, clear=False):
            with pytest.raises(idrac_sushy.InstallerError, match="not inserted"):
                self._run_deploy(default_args, mock_idrac)

    @patch("time.sleep")
    def test_deploy_power_on_409_tolerated(self, mock_sleep, mock_idrac, default_args):
        # iDRAC answers 409 "Server is already powered ON" occasionally; the
        # power cycle must tolerate it and fall through to the ON poll.
        default_args.iso_url = "http://192.168.1.22:8080/OSs/agent.x86_64.iso"
        mock_idrac["system"].power_state = "Off"
        err = mock_idrac["sushy"].exceptions.HTTPError(409)
        mock_idrac["system"].reset_system.side_effect = [err]
        with pytest.raises(idrac_sushy.InstallerError, match="Timeout"):
            self._run_deploy(default_args, mock_idrac)
        calls = [c[0][0] for c in mock_idrac["system"].reset_system.call_args_list]
        assert calls == ["On"]

    @patch("time.sleep")
    def test_power_cycle_off_poll_timeout_raises(self, mock_sleep, mock_idrac):
        # Host stays ON after ForceOff (stuck relay): the bounded OFF poll
        # must raise instead of looping forever.
        system = mock_idrac["system"]
        with patch.object(idrac_sushy, "_get_sushy", return_value=mock_idrac["sushy"]), \
             patch.dict(os.environ, {"IDRAC_POWER_OFF_TIMEOUT_SEC": "20",
                                     "IDRAC_POWER_OFF_POLL_SEC": "10"}, clear=False):
            with pytest.raises(idrac_sushy.InstallerError, match="power OFF"):
                idrac_sushy.power_cycle_for_boot_once(system)
        system.reset_system.assert_called_once_with("ForceOff")

    @patch("time.sleep")
    def test_import_one_time_virtualcd_boot_success(self, mock_sleep, mock_idrac):
        manager = mock_idrac["manager"]
        oem = mock_idrac["oem"]
        manager.identity = "iDRAC.Embedded.1"
        job_resp = MagicMock()
        job_resp.json.return_value = {
            "Message": "Successfully imported and applied Server Configuration Profile."}
        oem._conn.get.return_value = job_resp
        with patch("sushy_oem_idrac.asynchronous.http_call",
                   return_value={"Id": "JID_981434281070"}) as mock_http:
            idrac_sushy.import_one_time_virtualcd_boot(manager)
        (conn, method, uri), kwargs = mock_http.call_args[0], mock_http.call_args[1]
        assert method == "post"
        buf = kwargs["data"]["ImportBuffer"]
        assert 'ServerBoot.1#BootOnce">Enabled' in buf
        assert "FirstBootDevice\">VCD-DVD" in buf
        assert "\n" not in buf  # insignificant whitespace breaks the iDRAC

    @patch("time.sleep")
    def test_import_one_time_virtualcd_boot_retries_then_raises(self, mock_sleep, mock_idrac):
        manager = mock_idrac["manager"]
        oem = mock_idrac["oem"]
        manager.identity = "iDRAC.Embedded.1"
        job_resp = MagicMock()
        job_resp.json.return_value = {
            "Message": "Unable to import the Server Configuration Profile from the network share."}
        oem._conn.get.return_value = job_resp
        with patch("sushy_oem_idrac.asynchronous.http_call",
                   return_value={"Id": "JID_1"}) as mock_http, \
             patch.dict(os.environ, {"IDRAC_POWER_CYCLE_GAP_SEC": "1"}, clear=False):
            with pytest.raises(idrac_sushy.InstallerError, match="Failed to stage"):
                idrac_sushy.import_one_time_virtualcd_boot(
                    manager, attempts=2, backoff_sec=0)
        assert mock_http.call_count == 2


# ---------------------------------------------------------------------------
# Full install orchestration
# ---------------------------------------------------------------------------

class TestInstall:
    def test_install_calls_all_steps_in_order(self, default_args):
        called = []

        def make_spy(name):
            def spy(args):
                called.append(name)
            return spy

        with patch.object(idrac_sushy, "cmd_preflight", make_spy("preflight")), \
             patch.object(idrac_sushy, "cmd_ensure_ssh_key", make_spy("ssh")), \
             patch.object(idrac_sushy, "cmd_extract_installer", make_spy("extract")), \
             patch.object(idrac_sushy, "cmd_prepare_configs", make_spy("configs")), \
             patch.object(idrac_sushy, "cmd_build_iso", make_spy("build")), \
             patch.object(idrac_sushy, "cmd_copy_iso", make_spy("copy")), \
             patch.object(idrac_sushy, "cmd_verify_iso", make_spy("verify")), \
             patch.object(idrac_sushy, "cmd_deploy", make_spy("deploy")), \
             patch.object(idrac_sushy, "cmd_set_boot_disk_after_iso", make_spy("bootdisk")), \
             patch.object(idrac_sushy, "cmd_wait_install_maybe_remediate", make_spy("wait")):
            idrac_sushy.cmd_install(default_args)

        assert called == ["preflight", "ssh", "extract", "configs", "build", "copy", "verify", "deploy", "bootdisk", "wait"]

    def test_install_sets_iso_url_from_remote_host(self, default_args):
        default_args.iso_url = None
        default_args.remote_host = "10.0.0.1"
        captured_args = {}

        def spy_deploy(args):
            captured_args["iso_url"] = args.iso_url

        with patch.object(idrac_sushy, "cmd_preflight", lambda a: None), \
             patch.object(idrac_sushy, "cmd_ensure_ssh_key", lambda a: None), \
             patch.object(idrac_sushy, "cmd_extract_installer", lambda a: None), \
             patch.object(idrac_sushy, "cmd_prepare_configs", lambda a: None), \
             patch.object(idrac_sushy, "cmd_build_iso", lambda a: None), \
             patch.object(idrac_sushy, "cmd_copy_iso", lambda a: None), \
             patch.object(idrac_sushy, "cmd_verify_iso", lambda a: None), \
             patch.object(idrac_sushy, "cmd_deploy", spy_deploy), \
             patch.object(idrac_sushy, "cmd_set_boot_disk_after_iso", lambda a: None), \
             patch.object(idrac_sushy, "cmd_wait_install_maybe_remediate", lambda a: None):
            idrac_sushy.cmd_install(default_args)

        assert captured_args["iso_url"] == "http://10.0.0.1:8080/OSs/agent.x86_64.iso"

    def test_install_stops_on_step_failure(self, default_args):
        def fail_extract(args):
            raise idrac_sushy.InstallerError("extract failed")

        with patch.object(idrac_sushy, "cmd_preflight", lambda a: None), \
             patch.object(idrac_sushy, "cmd_ensure_ssh_key", lambda a: None), \
             patch.object(idrac_sushy, "cmd_extract_installer", fail_extract):
            with pytest.raises(idrac_sushy.InstallerError, match="extract failed"):
                idrac_sushy.cmd_install(default_args)


# ---------------------------------------------------------------------------
# CLI argument parsing
# ---------------------------------------------------------------------------

class TestCLI:
    def _parse(self, argv):
        parser = idrac_sushy.build_parser()
        return parser.parse_args(argv)

    def test_parse_status(self):
        args = self._parse(["status"])
        assert args.command == "status"

    def test_parse_state_after_subcommand(self):
        # Makefile lifecycle form: `verify-iso --state <path>` (used to exit 2).
        args = self._parse(["verify-iso", "--state", "custom/state.yaml"])
        assert args.command == "verify-iso"
        assert args.state == "custom/state.yaml"

    def test_parse_state_before_subcommand(self):
        args = self._parse(["--state", "custom/state.yaml", "verify-iso"])
        assert args.command == "verify-iso"
        assert args.state == "custom/state.yaml"

    def test_parse_state_default(self):
        args = self._parse(["verify-iso"])
        assert args.state == "config/sno-state.yaml"

    def test_parse_empty_idrac_env_falls_back_to_defaults(self):
        # The Makefile bare-exports IDRAC_IP / IDRAC_USER; make passes them
        # as EMPTY strings. Empty must behave like unset (DEFAULTS win).
        with patch.dict(os.environ, {"IDRAC_IP": "", "IDRAC_USER": ""}):
            args = self._parse(["status"])
        assert args.ip == "192.168.1.228"
        assert args.user == "root"

    def test_parse_eject(self):
        args = self._parse(["eject"])
        assert args.command == "eject"

    def test_parse_insert(self):
        args = self._parse(["insert", "http://example.com/test.iso"])
        assert args.command == "insert"
        assert args.iso_url == "http://example.com/test.iso"

    def test_parse_set_boot_cd(self):
        args = self._parse(["set-boot-cd"])
        assert args.command == "set-boot-cd"

    def test_parse_set_boot_hdd(self):
        args = self._parse(["set-boot-hdd"])
        assert args.command == "set-boot-hdd"

    def test_parse_restart(self):
        args = self._parse(["restart"])
        assert args.command == "restart"

    def test_parse_power_on(self):
        args = self._parse(["power-on"])
        assert args.command == "power-on"

    def test_parse_power_off(self):
        args = self._parse(["power-off"])
        assert args.command == "power-off"

    def test_parse_wait_power_on_defaults(self):
        args = self._parse(["wait-power-on"])
        assert args.command == "wait-power-on"
        assert args.attempts == 30
        assert args.interval == 10

    def test_parse_wait_power_on_custom(self):
        args = self._parse(["wait-power-on", "--attempts", "5", "--interval", "2"])
        assert args.attempts == 5
        assert args.interval == 2

    def test_parse_deploy(self):
        args = self._parse(["deploy", "http://example.com/agent.iso"])
        assert args.command == "deploy"
        assert args.iso_url == "http://example.com/agent.iso"

    def test_parse_install(self):
        args = self._parse(["install"])
        assert args.command == "install"

    def test_parse_install_with_iso_url(self):
        args = self._parse(["install", "--iso-url", "http://custom/agent.iso"])
        assert args.iso_url == "http://custom/agent.iso"

    def test_parse_install_remediation(self):
        args = self._parse(["install", "--remediation-install-wait-attempts", "4"])
        assert args.command == "install"
        assert args.remediation_install_wait_attempts == 4

    def test_parse_preflight(self):
        args = self._parse(["preflight"])
        assert args.command == "preflight"

    def test_parse_ensure_ssh_key(self):
        args = self._parse(["ensure-ssh-key"])
        assert args.command == "ensure-ssh-key"

    def test_parse_extract_installer(self):
        args = self._parse(["extract-installer"])
        assert args.command == "extract-installer"

    def test_parse_prepare_configs(self):
        args = self._parse(["prepare-configs"])
        assert args.command == "prepare-configs"

    def test_parse_build_iso(self):
        args = self._parse(["build-iso"])
        assert args.command == "build-iso"

    def test_parse_copy_iso(self):
        args = self._parse(["copy-iso"])
        assert args.command == "copy-iso"

    def test_parse_wait_install(self):
        args = self._parse(["wait-install"])
        assert args.command == "wait-install"

    def test_parse_common_options(self):
        args = self._parse([
            "--ip", "10.0.0.1",
            "--user", "admin",
            "--password", "secret",
            "--workdir", "/tmp/work",
            "--ocp-version", "4.17.0",
            "status",
        ])
        assert args.ip == "10.0.0.1"
        assert args.user == "admin"
        assert args.password == "secret"
        assert args.workdir == "/tmp/work"
        assert args.ocp_version == "4.17.0"

    def test_parse_no_command_fails(self):
        with pytest.raises(SystemExit):
            self._parse([])

    def test_dispatch_table_complete(self):
        parser = idrac_sushy.build_parser()
        subparsers_actions = [
            action for action in parser._subparsers._actions
            if isinstance(action, argparse._SubParsersAction)
        ]
        registered_commands = set(subparsers_actions[0].choices.keys())
        dispatch_commands = set(idrac_sushy.DISPATCH.keys())
        assert registered_commands == dispatch_commands, (
            f"Mismatch: parser={registered_commands - dispatch_commands}, "
            f"dispatch={dispatch_commands - registered_commands}"
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class TestHelpers:
    def test_attr_returns_args_value(self, default_args):
        assert idrac_sushy._attr(default_args, "ip") == "192.168.1.228"

    def test_attr_falls_back_to_defaults(self):
        args = SimpleNamespace()
        assert idrac_sushy._attr(args, "remote_user") == "midu"

    def test_attr_returns_none_for_unknown(self):
        args = SimpleNamespace()
        assert idrac_sushy._attr(args, "nonexistent_key") is None

    @patch("subprocess.run")
    def test_run_cmd_string(self, mock_run):
        idrac_sushy.run_cmd("echo hello")
        mock_run.assert_called_once()
        assert mock_run.call_args[0][0] == ["echo", "hello"]

    @patch("subprocess.run")
    def test_run_cmd_list(self, mock_run):
        idrac_sushy.run_cmd(["ls", "-la"])
        mock_run.assert_called_once()
        assert mock_run.call_args[0][0] == ["ls", "-la"]

    @patch("subprocess.run")
    def test_run_cmd_capture(self, mock_run):
        idrac_sushy.run_cmd(["echo", "hi"], capture=True)
        kwargs = mock_run.call_args[1]
        assert kwargs["capture_output"] is True
        assert kwargs["text"] is True


class TestInstallerError:
    def test_is_exception(self):
        assert issubclass(idrac_sushy.InstallerError, Exception)

    def test_message(self):
        err = idrac_sushy.InstallerError("test message")
        assert str(err) == "test message"


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

class TestMain:
    def test_installer_error_exits_1(self):
        with patch.object(idrac_sushy, "build_parser") as mock_parser:
            mock_parser.return_value.parse_args.return_value = SimpleNamespace(command="preflight")
            with patch.dict(idrac_sushy.DISPATCH, {
                "preflight": MagicMock(side_effect=idrac_sushy.InstallerError("boom")),
            }):
                with pytest.raises(SystemExit) as exc_info:
                    idrac_sushy.main()
                assert exc_info.value.code == 1

    def test_success_exits_0(self):
        with patch.object(idrac_sushy, "build_parser") as mock_parser:
            mock_parser.return_value.parse_args.return_value = SimpleNamespace(command="preflight")
            with patch.dict(idrac_sushy.DISPATCH, {"preflight": MagicMock()}):
                idrac_sushy.main()
