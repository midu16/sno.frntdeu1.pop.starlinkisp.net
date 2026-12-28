# OpenShift Single Node OpenShift (SNO) Configuration

This directory contains the configuration files for deploying an OpenShift Single Node OpenShift cluster named `sno-hub` on the `frntdeu1.pop.starlinkisp.net` domain.

## Overview

This SNO configuration is designed for a single master node deployment with various operators and customizations pre-installed. The cluster is configured with:

- **Base Domain**: `frntdeu1.pop.starlinkisp.net`
- **Cluster Name**: `sno-hub`
- **Node Hostname**: `master-0`
- **Network**: `192.168.1.0/24` with static IP `192.168.1.133`
- **Architecture**: AMD64

## Architecture Diagram

```mermaid
graph TB
    subgraph "External Network"
        GW[Gateway<br/>192.168.1.1]
        DNS[DNS Server<br/>192.168.1.22]
        NTP[NTP Server<br/>192.168.1.21]
    end

    subgraph "SNO Cluster: sno-hub.frntdeu1.pop.starlinkisp.net"
        subgraph "master-0 Node (192.168.1.133)"
            subgraph "Control Plane"
                API[OpenShift API Server]
                ETCD[etcd]
                SCHED[Scheduler]
                CM[Controller Manager]
            end
            
            subgraph "Worker Components"
                KUBELET[kubelet]
                CRIO[CRI-O Runtime]
                OVN[OVN Kubernetes<br/>Networking]
            end
            
            subgraph "Installed Operators"
                ARGO[ArgoCD<br/>GitOps]
                LOG[OpenShift Logging<br/>ELK Stack]
                LVM[LVM Storage]
                PTP[Precision Time Protocol]
                SRIOV[SR-IOV]
                QUAY[Red Hat Quay]
                MINIO[MinIO Object Storage]
            end
            
            subgraph "Storage"
                ROOT[Root Device<br/>/dev/disk/by-path/pci-0000:02:00.0-scsi-0:0:0:0]
                LVMVOL[LVM Volumes]
                MINIOPV[MinIO PVC<br/>50Gi]
            end
            
            subgraph "Network Interface"
                ENI[eno1np0<br/>84:16:0c:2a:83:fe]
            end
        end
    end

    subgraph "Cluster Networks"
        MACHINE[Machine Network<br/>192.168.1.0/24]
        CLUSTER[Cluster Network<br/>10.128.0.0/14]
        SERVICE[Service Network<br/>172.30.0.0/16]
    end

    subgraph "External Services"
        RHREG[Red Hat Registries<br/>registry.redhat.io<br/>quay.io]
        RHCONNECT[Red Hat Connect<br/>registry.connect.redhat.com]
    end

    %% Network Connections
    ENI --> GW
    ENI --> DNS
    ENI --> NTP
    
    %% Internal Connections
    API --> ETCD
    API --> SCHED
    API --> CM
    KUBELET --> CRIO
    CRIO --> OVN
    
    %% Operator Connections
    ARGO --> API
    LOG --> API
    LVM --> LVMVOL
    MINIO --> MINIOPV
    SRIOV --> ENI
    
    %% Storage Connections
    ROOT --> LVMVOL
    LVMVOL --> MINIOPV
    
    %% Registry Connections
    CRIO --> RHREG
    CRIO --> RHCONNECT
    
    %% Network Assignments
    ENI -.-> MACHINE
    OVN -.-> CLUSTER
    OVN -.-> SERVICE

    %% Styling
    classDef controlPlane fill:#e1f5fe
    classDef worker fill:#f3e5f5
    classDef operator fill:#e8f5e8
    classDef storage fill:#fff3e0
    classDef network fill:#fce4ec
    classDef external fill:#f5f5f5

    class API,ETCD,SCHED,CM controlPlane
    class KUBELET,CRIO,OVN worker
    class ARGO,LOG,LVM,PTP,SRIOV,QUAY,MINIO operator
    class ROOT,LVMVOL,MINIOPV storage
    class ENI,MACHINE,CLUSTER,SERVICE network
    class GW,DNS,NTP,RHREG,RHCONNECT external
```

## Directory Structure

```
abi-master-0/
├── agent-config.yaml          # Agent-based installer node config (kind: AgentConfig)
├── install-config.yaml        # OpenShift installation configuration
├── extra-manifests/           # Additional operators and configurations
│   ├── node-exporter-zoneinfo/ # Supplementary node_exporter (own kustomization)
│   ├── operator-config/       # Operator configuration manifests
│   └── operator-install/      # Operator installation manifests
├── gitops/                    # Hub ArgoCD Applications + ArgoCD controller patch
└── openshift/                 # OpenShift-specific MachineConfigs
```

The ZTP configuration layer (`sno-hub-config/`) and the numbered Day-2
operator deployment stack (`sno-hub-deployment/`) live at the repository
root, next to this directory.

## Configuration Files

### Core Configuration

- **`agent-config.yaml`**: Assisted Installer configuration defining the single master node with network settings, NTP sources, and hardware specifications
- **`install-config.yaml`**: OpenShift installation configuration with cluster networking, platform settings, and authentication

### Extra Manifests

#### Operator Install (`extra-manifests/operator-install/`)

The following operators are configured for installation:

1. **`99_01_argo.yaml`** - ArgoCD GitOps Operator

The numbered Day-2 operator subscriptions live in the repo-root
`sno-hub-deployment/` directory (LVMS `99_03`, ACM `99_06`, MinIO
`99_07`, MCE `99_11`, TALM `99_13`, plus dormant logging/PTP/SR-IOV/
Lightspeed/RHOAI/SNR/cert-manager entries that are currently commented
out of its `kustomization.yaml`).

#### Operator Configuration (`extra-manifests/operator-config/`)

- **`lvms-lvm-cluster.yaml`** - LVM Storage cluster configuration
- **`monitoring-config-cm.yaml`** - Monitoring configuration
- **`sriov-config-netdevice-eno2np1.yaml`** - SR-IOV network device configuration
- **`supported-nic-ids.yaml`** - Supported SR-IOV NIC identifiers

A supplementary node_exporter (zoneinfo collectors) is provided under
`extra-manifests/node-exporter-zoneinfo/` with its own kustomization;
the hub ArgoCD Applications and the ArgoCD controller patch live under
`gitops/`.

### OpenShift Configurations (`openshift/`)

Various OpenShift-specific configurations including:

- **Container Runtime**: CRI-O capabilities and configuration
- **Networking**: DHCP disable, cluster network checks
- **Performance**: Workload partitioning, accelerated container startup
- **System**: Chrony configuration, kdump, systemd pstore
- **Kernel Modules**: MPLS, SCTP module loading
- **Power Management**: Power save settings

## Network Configuration

- **Management Network**: `192.168.1.0/24`
- **Node IP**: `192.168.1.133`
- **Gateway**: `192.168.1.1`
- **DNS Server**: `192.168.1.22` (local dnsmasq; the gateway `192.168.1.1` remains the default route)
- **NTP Server**: `192.168.1.21`
- **Interface**: `eno1np0` (MAC: `84:16:0c:2a:83:fe`)

## Storage Configuration

- **Root Device**: `/dev/disk/by-path/pci-0000:02:00.0-scsi-0:0:0:0`
- **LVM Storage**: Configured for local storage management
- **MinIO**: 50Gi persistent volume for object storage

## Deployment

This configuration is designed to work with the Assisted Installer for OpenShift. The files should be used with the appropriate installation scripts in the parent directory.

## Security Notes

- The pull secret and SSH key are **referenced** by local path and resolved at run time — never committed (INV-004: zero secrets in git)
- SSH public keys are referenced by path and injected at install time
- FIPS mode is disabled by default
- Various security-related configurations are applied through the OpenShift manifests

## Monitoring and Observability

- OpenShift Logging (ELK Stack) is configured
- Cluster monitoring is enabled
- MinIO provides object storage for logs and metrics

## GitOps Integration

ArgoCD is configured to enable GitOps workflows for cluster management and application deployment.

## Customizations

This SNO configuration includes several customizations:

- CPU partitioning mode set to `AllNodes`
- Hyperthreading enabled
- OVN Kubernetes networking
- Various performance optimizations
- Custom kernel modules and system configurations

## Usage

Refer to the main project README.md for deployment instructions and usage examples.
