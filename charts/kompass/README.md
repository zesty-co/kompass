# Kompass

## Install with an AI agent

Complete [Zesty onboarding](https://docs.zesty.co/docs/get-started-with-zesty).
Download the values file for your cluster from the installation wizard.
Use an agent that can run [Helm](https://helm.sh/docs/intro/install/) and
[kubectl](https://kubernetes.io/docs/tasks/tools/) on your machine.

Copy this prompt into the agent:

```text
Read https://raw.githubusercontent.com/zesty-co/kompass/main/charts/kompass/docs/install.md
and install Kompass using my Zesty-provided values file.
Ask for the file path and target Kubernetes context.
Validate required settings, including my Zesty organization ID.
Ask me for missing onboarding values before installing.
Install the chart and verify cluster identity, licensing, and deployment health.
```

Follow the [installation guide](docs/install.md) for manual installation, configuration checks,
verification, troubleshooting, and removal.

## Supported kinds

The umbrella chart owns `global.supportedKinds` (the built-in workload catalog) and
`global.additionalSupportedKinds` (an optional extension list, empty by default). It renders both
as separate YAML strings in the `Opaque` Secret named by `global.supportedKindsSecretName`,
defaulting to `kompass-supported-kinds`, in the Helm release namespace under keys `supportedKinds`
and `additionalSupportedKinds`. Each kind retains its `Group`, `Version`, `Kind`, `Alias`, and
`Properties` fields; `Resource` is optional.

## Product recording rules

The spoke chart mounts the base recording rules ConfigMap at `/config` and
projects product-owned recording-rules ConfigMaps into the shared
`/config/recording-rules` directory. `vmalert` uses flat `*.yaml` and `*.yml`
globs for both directories. Avoid recursive globs: Kubernetes ConfigMap
projected volumes expose timestamp and `..data` symlinks that recursive globs
can load more than once. Product ConfigMaps are optional so products can be
enabled independently. Use distinct YAML/YML data keys and unique rule-group
names across products.

The rightsizing chart publishes `kompass-vm-rightsizing-recording-rules` when
its `custom-recording-rules/` files contain rules. Its `rightsizing.yaml` is
currently empty, so the existing Rightsizing rules continue to come from the
base ConfigMap. The spoke also reserves `kompass-vm-insights-recording-rules`
and `kompass-vm-pod-placement-recording-rules` for those product charts.

## VictoriaMetrics topology selection

This chart can run VictoriaMetrics in one of two modes and route all traffic through VMAuth:

- Single-node (vmsingle)
- Cluster (vmselect/vminsert/vmstorage)

Pick the mode via `victoriaMetricsAuth.useSingle` and enable exactly one backend:

### Option A — Single-node

```yaml
victoriaMetricsAuth:
  useSingle: true

victoriaMetrics:
  enabled: true

victoriaMetricsCluster:
  enabled: false
```

### Option B — Cluster

```yaml
victoriaMetricsAuth:
  useSingle: false

victoriaMetrics:
  enabled: false

victoriaMetricsCluster:
  enabled: true
```

### Notes

#### VictoriaMetrics client endpoints

Both modes use `http://kompass-victoria-metrics-auth:8427` by default.
VMAuth takes its Service name from `global.victoriaMetricsNameOverride`.
Grafana, Insights and Rightsizing read `global.victoriaMetricsRemoteUrl` directly.
The vmagent and vmalert charts take literal URLs. Helm resolves YAML aliases before merging overrides.

To rename VMAuth, set the globals and enabled clients together in one values file:

```yaml
global:
  victoriaMetricsNameOverride: vm-alt
  victoriaMetricsRemoteUrl: &vmBase http://vm-alt:8427
  victoriaMetricsRemotePrometheusWriteUrl: &vmWrite http://vm-alt:8427/api/v1/write
victoriaMetricsAgent:
  remoteWrite:
    - url: *vmWrite
victoriaMetricsAlert:
  server:
    datasource:
      url: *vmBase
    remote:
      read:
        url: *vmBase
      write:
        url: *vmBase
```

Use the primary Service port. If VMAuth and its clients span namespaces, qualify the hostname in both URLs, for example `vm-alt.monitoring:8427`.
`global.namespaceOverride` can move VictoriaMetrics components while Insights and Rightsizing stay in the release namespace.
Before installation, create any additional namespaces. The chart places VMAuth's Secret and the required client ConfigMaps beside their workloads.
To move the storage cluster, set `victoriaMetricsCluster.namespaceOverride`. Keep vmselect, vminsert and vmstorage with their Services in that namespace.
To move vmalert and its ServiceAccount together, set `victoriaMetricsAlert.namespaceOverride`.
If Grafana's datasource sidecar watches the release namespace, the VictoriaMetrics datasource ConfigMap stays there.
Otherwise, include Grafana's namespace in `grafana.sidecar.datasources.searchNamespace` or leave it unset to use Grafana's namespace.
If you use optional product rules or scrape fragments, keep their consumers in the release namespace or provide those ConfigMaps in the target namespace.
If you set `victoriaMetricsAuth.fullnameOverride`, keep it consistent with the global name.

If you disable the VMAuth Service, you can use separate external query and ingestion endpoints.
If either vmagent or vmalert is enabled, override both global URLs together or keep both defaults.

- Set `victoriaMetricsAlert.server.datasource.url` and `victoriaMetricsAlert.server.remote.read.url` to `global.victoriaMetricsRemoteUrl`.
  If `remoteRead.disablePathAppend` is true, include `/api/v1/query` in both vmalert URLs.
  If `datasource.appendTypePrefix` is true, vmalert adds `/prometheus` to the datasource URL.
- Set `victoriaMetricsAlert.server.remote.write.url` to `global.victoriaMetricsRemotePrometheusWriteUrl` without the `/api/v1/write` suffix.
  If `remoteWrite.disablePathAppend` is true, supply the full write URL instead.
- Include the full write URL in `victoriaMetricsAgent.remoteWrite`. vmagent accepts additional destinations.
  If you override `remoteWrite.url` in `victoriaMetricsAgent.extraArgs`, include the full write URL in the comma-separated list.
  Use literal URL characters or percent encoding. Avoid backslash escapes in URLs.

If you change the global URLs, use `helm template` to check for mismatched client flags, including conflicting `extraArgs`.
These errors block installation and upgrades. `helm lint` only logs them.
With the default globals, you can still set independent client URLs.

#### Internal routing

- Service names used by internal routing are taken from `fullnameOverride` values and are required:
  - `victoriaMetrics.server.fullnameOverride`
  - `victoriaMetricsCluster.vmselect.fullnameOverride`
  - `victoriaMetricsCluster.vminsert.fullnameOverride`
- You can deploy both single-node and cluster VictoriaMetrics at the same time and use `victoriaMetricsAuth.useSingle` to route traffic to the correct one.

## Using pre-existing kube-state-metrics

When you already run kube-state-metrics (KSM), point Kompass to that service instead of installing KSM from this chart:

```yaml
kubeStateMetrics:
  enabled: false
  serviceName: kube-state-metrics
  serviceNamespace: monitoring
```

`kompass_rs_action_info` is produced by KSM `customResourceState`. External KSM must export both resource kinds with this configuration (the labels mirror this chart's values):

```yaml
customResourceState:
  enabled: true
  config:
    kind: CustomResourceStateMetrics
    spec:
      resources:
        - groupVersionKind:
            group: rightsizing.kompass.zesty.co
            kind: Action
            version: v1alpha1
          metricNamePrefix: kompass_rs
          commonLabels:
            cr_kind: Action
          labelsFromPath:
            namespace: [metadata, namespace]
            horizontal_scaling_policy: [status, activations, horizontalScaling, policyName]
            rightsizing_policy: [status, activations, rightsizing, policyName]
            phase: [status, phase]
            workload_name: [spec, workload, name]
            workload_kind: [spec, workload, kind]
            action_type: [spec, actionType]
          errorLogV: 10
          metrics:
            - name: action_info
              help: "Current Kompass Action activation and workload identity; gauge is CR generation"
              each:
                type: Gauge
                gauge:
                  path: [metadata, generation]
        - groupVersionKind:
            group: rightsizing.kompass.zesty.co
            kind: ClusterAction
            version: v1alpha1
          metricNamePrefix: kompass_rs
          commonLabels:
            cr_kind: ClusterAction
            namespace: ""
          labelsFromPath:
            horizontal_scaling_policy: [status, activations, horizontalScaling, policyName]
            rightsizing_policy: [status, activations, rightsizing, policyName]
            phase: [status, phase]
            workload_name: [spec, workload, name]
            workload_kind: [spec, workload, kind]
            action_type: [spec, actionType]
          errorLogV: 10
          metrics:
            - name: action_info
              help: "Current Kompass Action activation and workload identity; gauge is CR generation"
              each:
                type: Gauge
                gauge:
                  path: [metadata, generation]
```

Grant the external KSM service account this ClusterRole through your existing ClusterRoleBinding:

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: kube-state-metrics-kompass-actions
rules:
  - apiGroups: ["rightsizing.kompass.zesty.co"]
    resources: ["actions", "clusteractions"]
    verbs: ["list", "watch"]
```

One gauge per current CR uses `metadata.generation`; its numeric value is not an activation flag. `cr_kind` distinguishes Action from ClusterAction. `namespace` is explicitly empty for ClusterAction. `workload_kind`/`workload_name` identify the target; `phase`, `rightsizing_policy`, and `horizontal_scaling_policy` describe current status activations. Missing activation paths become empty labels. The intended Grafana consumer constructs `namespace;name;lowercase-kind` for Action and `name;lowercase-kind` for ClusterAction. Its intended activation precedence is: a `Completed` or `Failed` CR is Inactive, even if `rightsizing_policy` is nonempty; otherwise, a nonempty `rightsizing_policy` means Active; otherwise, an unactivated `Pending`/`InProgress` CR means Pending. An absent CR is Inactive. The Grafana consumer implementation is outside this repository, so its behavior has not been verified against this precedence. Deleted CRs cease to indicate management after ordinary scrape staleness.

Insights uses `global.readScope` (default `cluster`) to control wildcard reads.
`cluster` enables wildcard reads; `supportedKinds` omits the wildcard. In both
modes, Insights retains its explicit discovery permissions and grants get, list,
and watch for `global.supportedKinds` and `global.additionalSupportedKinds`.
Each entry may specify `Resource`; otherwise the resource name is formed by
lowercasing `Kind` and appending `s`. Set `Resource` for irregular plurals.
The former `insights.clusterRole.fullRO` value no longer controls these permissions.
