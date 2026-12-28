# SNO OpenShift Installer — Python automation
#
# The install pipeline and iDRAC (Redfish) control are implemented in Python:
#   idrac_sushy.py     — production CLI (subcommands, iDRAC virtual-media flow)
#   sno_installer/     — thin package over idrac_sushy.py (Settings + errors)
#   scripts/           — post-install / day-2 operators, MCO recovery, diagnostics
#
# This Makefile drives that CLI through a local virtualenv (.venv). `make deps`
# creates the venv and installs requirements.txt. No Go toolchain is required.

PYTHON      ?= python3
VENV        ?= .venv
VENV_PYTHON ?= $(VENV)/bin/python
PIP         ?= $(VENV_PYTHON) -m pip
STATE       ?= config/sno-state.yaml
REQS        = requirements.txt

# The installer is run directly (not installed), so we point at the script.
SNO         = $(VENV_PYTHON) idrac_sushy.py

# Release selection. OCP_VERSION (X.Y.Z[-ec/fc/rc.N]) maps to the public quay
# tag; RELEASE_IMAGE (full pullspec) wins and is used verbatim for CI
# nightlies / mirrored images that do not follow that pattern.
OCP_VERSION   ?=
OCP_FLAG      = $(if $(OCP_VERSION),--ocp-version $(OCP_VERSION),)
RELEASE_IMAGE ?=
RELEASE_FLAG  = $(if $(RELEASE_IMAGE),--release-image $(RELEASE_IMAGE),)

# Virtual media / deploy pacing and install-retry knobs consumed by the installer
# (see internal docs in idrac_sushy.py). Kept as plain exports so the running
# process sees them.
export IDRAC_PW
export IDRAC_IP
export IDRAC_USER
# First-time .21 -> .22 webcache key exchange only (never the iDRAC password).
export WEBCACHE_PW

# iDRAC TLS verification (INV-002): exported by the operator. The factory
# iDRAC certificate is self-signed with no subjectAltName, so verified TLS
# requires the exported CA bundle, its CN as the connection name, and
# (recommended) the certificate SHA-256 pin. See idrac_sushy.connect().
export IDRAC_CA_BUNDLE
export IDRAC_TLS_NAME
export IDRAC_CERT_SHA256

export INSTALL_WAIT_ATTEMPTS
export REMEDIATION_INSTALL_WAIT_ATTEMPTS
export API_READY_WAIT_SEC
export API_READY_POLL_SEC
export API_READY_SETTLE_SEC
export API_READY_STABLE_POLLS
export SKIP_MC_REMEDIATION
export MC_REMEDIATION_WAIT_SEC
export FIX_WORKLOAD_PINNING
export POST_COPY_ISO_SLEEP_SEC
export ISO_HTTP_PROBE
export IDRAC_DEPLOY_AFTER_EJECT_SEC
export IDRAC_DEPLOY_AFTER_INSERT_SEC
export IDRAC_DEPLOY_BEFORE_RESTART_SEC
export IDRAC_DEPLOY_AFTER_RESTART_SEC
export IDRAC_DEPLOY_INSERT_VERIFY_SEC

.DEFAULT_GOAL := help

.PHONY: help deps test test-verbose test-coverage lint clean tidy \
        install preflight ssh-key extract-installer prepare-configs \
        build-iso copy-iso verify-iso insert deploy wait-install wait-install-remediate \
        remediate-mco status eject set-boot-cd set-boot-hdd restart \
        power-on power-off wait-power-on diagnostics

# ---- Help --------------------------------------------------------------------

help:
	@echo ""
	@echo "SNO OpenShift Installer (Python) — Makefile targets"
	@echo ""
	@echo "  Setup"
	@echo "    deps             Create .venv and install requirements.txt"
	@echo "    clean            Remove .venv, caches, workdir, openshift-install"
	@echo ""
	@echo "  Full workflow"
	@echo "    install          Full end-to-end SNO installation (idempotent)"
	@echo ""
	@echo "  Individual steps"
	@echo "    preflight        Check prerequisites"
	@echo "    ssh-key          Generate SSH key and install on webcache host"
	@echo "    extract-installer  Extract openshift-install from the OCP release"
	@echo "    prepare-configs    Stage workdir with templated configs"
	@echo "    build-iso          Build the agent ISO"
	@echo "    copy-iso           SFTP the ISO to the webcache host (+ HTTP probe)"
	@echo "    insert <iso-url>   Mount virtual media from URL"
	@echo "    deploy <iso-url>   iDRAC: eject -> insert -> boot-cd -> restart -> wait"
	@echo "    wait-install       Wait for install-complete (API-ready gates)"
	@echo "    wait-install-remediate  wait-install + MCO remediation + extra rounds"
	@echo "    remediate-mco      Stuck-MachineConfig recovery procedure"
	@echo "    diagnostics        Collect install-failure artifact bundle"
	@echo ""
	@echo "  iDRAC operations"
	@echo "    status             Show model, power state, virtual media"
	@echo "    eject              Eject virtual media"
	@echo "    set-boot-cd        Set one-time boot to VirtualCD"
	@echo "    set-boot-hdd       Set one-time boot to HDD"
	@echo "    restart            Force-restart server"
	@echo "    power-on           Power on server"
	@echo "    power-off          Force power off server"
	@echo "    wait-power-on      Wait for power-on state"
	@echo ""
	@echo "  Testing / quality"
	@echo "    test             Run the pytest suite (test_idrac_sushy.py)"
	@echo "    test-verbose     pytest with -v"
	@echo "    test-coverage    pytest with coverage, build htmlcov/"
	@echo "    lint             flake8 style checks"
	@echo ""
	@echo "  Environment / Make variables"
	@echo "    IDRAC_PW           iDRAC password (required for iDRAC ops; never committed)"
	@echo "    IDRAC_IP           iDRAC IP (default 192.168.1.228, from the state)"
	@echo "    IDRAC_USER         iDRAC username (default root, from the state)"
	@echo "    STATE              desired-state YAML (default $(STATE))"
	@echo "    OCP_VERSION        OpenShift version X.Y.Z[-ec/fc/rc.N]"
	@echo "    RELEASE_IMAGE      release image pullspec override (CI nightlies)"
	@echo "    OCP_VERSION / RELEASE_IMAGE and the pacing/retry knobs above are passed through"
	@echo ""
	@echo "  Examples"
	@echo "    make deps"
	@echo "    make status IDRAC_PW='pass'"
	@echo "    make install IDRAC_PW='pass' OCP_VERSION=5.0.0-ec.6"
	@echo "    make install RELEASE_IMAGE=registry.example.com/ocp-release:5.0.0-ec.6-x86_64"
	@echo "    make deploy ISO_URL='http://192.168.1.22:8080/OSs/agent.x86_64.iso'"
	@echo ""

# ---- Setup -------------------------------------------------------------------

deps:
	@if [ ! -x "$(VENV_PYTHON)" ]; then \
		echo "Creating virtualenv at $(VENV) ..."; \
		$(PYTHON) -m venv $(VENV); \
	else \
		echo "Virtualenv $(VENV) already exists; refreshing pip ..."; \
	fi
	@echo "Installing $(REQS) ..."
	$(PIP) install --upgrade pip >/dev/null 2>&1 || true
	$(PIP) install -r $(REQS)

# ---- Full workflow -----------------------------------------------------------

# install runs the full end-to-end pipeline. It is idempotent (skips the
# destructive re-provision when a live cluster API is already reachable); delete
# workdir/ to force a clean reinstall.
install: deps
	$(SNO) $(OCP_FLAG) $(RELEASE_FLAG) --state $(STATE) $(EXTRA) install

# ---- Individual steps --------------------------------------------------------

preflight: deps
	$(SNO) preflight --state $(STATE)

ssh-key: deps
	$(SNO) ensure-ssh-key --state $(STATE)

extract-installer: deps
	$(SNO) $(OCP_FLAG) $(RELEASE_FLAG) --state $(STATE) extract-installer

prepare-configs: deps
	$(SNO) prepare-configs --state $(STATE)

build-iso: deps
	$(SNO) build-iso --state $(STATE)

copy-iso: deps
	$(SNO) copy-iso --state $(STATE)

verify-iso: deps
	$(SNO) verify-iso --state $(STATE)

# deploy / insert require the ISO URL (pass via ISO_URL).
insert: deps
	$(SNO) insert $(ISO_URL) --state $(STATE)

deploy: deps
	$(SNO) deploy $(ISO_URL) --state $(STATE)

wait-install: deps
	$(SNO) wait-install --state $(STATE)

wait-install-remediate: deps
	$(SNO) wait-install --state $(STATE)

# diagnostics collects the install-failure artifact bundle via the shell helper.
diagnostics:
	@chmod +x scripts/collect_abi_install_diagnostics.sh && scripts/collect_abi_install_diagnostics.sh

# ---- iDRAC operations --------------------------------------------------------

status: deps
	$(SNO) status --state $(STATE)

eject: deps
	$(SNO) eject --state $(STATE)

set-boot-cd: deps
	$(SNO) set-boot-cd --state $(STATE)

set-boot-hdd: deps
	$(SNO) set-boot-hdd --state $(STATE)

restart: deps
	$(SNO) restart --state $(STATE)

power-on: deps
	$(SNO) power-on --state $(STATE)

power-off: deps
	$(SNO) power-off --state $(STATE)

wait-power-on: deps
	$(SNO) wait-power-on --state $(STATE)

# ---- Testing / quality -------------------------------------------------------

test: deps
	$(VENV_PYTHON) -m pytest -q

test-verbose: deps
	$(VENV_PYTHON) -m pytest -v

test-coverage: deps
	$(VENV_PYTHON) -m pytest --cov=idrac_sushy --cov-report=html --cov-report=term -q
	@echo "HTML coverage in htmlcov/index.html"

lint: deps
	$(VENV_PYTHON) -m flake8 idrac_sushy.py sno_installer/ scripts/

# ---- Maintenance -------------------------------------------------------------

tidy: deps
	@echo "Dependencies pinned in $(REQS)."

clean:
	rm -rf .venv __pycache__ .pytest_cache htmlcov .coverage
	rm -rf workdir/ openshift-install
	find . -name '*.pyc' -delete 2>/dev/null || true
