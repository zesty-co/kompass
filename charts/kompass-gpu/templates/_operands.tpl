{{/* Shared by lifecycle ownership checks and named RBAC grants. */}}
{{- define "kompass.gpu.operands" -}}
{{- range .desired }}
{{- $spec := .spec }}
{{- if eq .kind "ClusterPolicy" }}
{{- $runtime := default "nvidia" $spec.operator.runtimeClass | quote }}
{{- $catalog := $.chart.Files.Get "files/nvidia-operands.yaml" | replace "FILLED_BY_OPERATOR" $runtime | fromYaml }}
{{- if or (empty $catalog.operands) (ne $catalog.version (index $.chart.Subcharts "gpu-operator").Chart.Version) }}
{{- fail "Missing or stale GPU Operator catalog. Run sh scripts/ci/chart-publish.sh prepare-gpu charts/kompass-gpu" }}
{{- end }}
{{ toYaml $catalog.operands }}
{{- else if eq .kind "GpuFractioningConfig" }}
- {owner: GpuFractioningConfig, api: apps/v1, resources: [daemonsets], names: [gpu-fractioning-fractiond, gpu-fractioning-mpsd]}
{{- else if eq .kind "Config" }}
{{- $reservation := $spec.binder.resourceReservation }}
{{- $scale := $spec.nodeScaleAdjuster }}
- {owner: Config, api: v1, resources: [serviceaccounts], helmManaged: true,
   namespace: {{ $reservation.namespace | quote }}, names: [{{ default "kai-resource-reservation" $reservation.serviceAccountName | quote }}]}
{{- if $scale.service.enabled }}
- {owner: Config, api: v1, resources: [serviceaccounts], namespace: {{ $scale.args.nodeScaleNamespace | quote }},
   names: [{{ default "kai-scale-adjust" $scale.args.nodeScaleServiceAccount | quote }}]}
{{- end }}
- {owner: Config, api: apps/v1, resources: [deployments],
   names: &kai [admission, binder, pod-grouper, podgroup-controller, queue-controller{{ if $scale.service.enabled }}, node-scale-adjuster{{ end }}]}
- {owner: Config, api: v1, resources: [serviceaccounts], names: *kai}
- {owner: Config, api: v1, resources: [serviceaccounts], names: [scheduler, numa-placement-exporter]}
- {owner: Config, api: apps/v1, resources: [daemonsets], names: [numa-placement-exporter]}
# KAI may deprecate an existing Prometheus even if monitoring is disabled.
- {owner: Config, api: monitoring.coreos.com/v1, resources: [prometheuses], names: [prometheus]}
{{- if $spec.prometheus }}
- {owner: Config, api: monitoring.coreos.com/v1, resources: [servicemonitors], names: [queue-controller, kube-state-metrics]}
- {owner: Config, api: v1, resources: [serviceaccounts], names: [prometheus]}
- {owner: Config, api: v1, resources: [services], names: [usage-prometheus]}
{{- end }}
- {owner: Config, api: v1, resources: [services],
   names: [{{ default "admission" $spec.admission.serviceName | quote }}, binder, podgroup-controller, queue-controller]}
- {owner: Config, api: policy/v1, resources: [poddisruptionbudgets], names: *kai}
- {owner: Config, api: v1, resources: [secrets],
   names: [kai-admission-webhook-tls-secret, podgroup-webhook-tls-secret, queue-webhook-tls-secret]}
- {owner: Config, api: admissionregistration.k8s.io/v1, cluster: true, resources: [mutatingwebhookconfigurations],
   names: [{{ default "mutating-kai-admission" $spec.admission.mutatingWebhookConfigurationName | quote }}]}
- {owner: Config, api: admissionregistration.k8s.io/v1, cluster: true, resources: [validatingwebhookconfigurations],
   names: [{{ default "validating-kai-admission" $spec.admission.validatingWebhookConfigurationName | quote }},
           kai-podgroup-validation-v2alpha2, kai-queue-validation-v2]}
{{- if ($spec.global.vpa | default dict).enabled }}
- {owner: Config, api: autoscaling.k8s.io/v1, resources: [verticalpodautoscalers], names: *kai}
{{- end }}
{{- else if eq .kind "SchedulingShard" }}
{{- $name := printf "kai-scheduler-%s" .metadata.name }}
- {owner: SchedulingShard, api: apps/v1, resources: [deployments], names: &shard [{{ $name | quote }}]}
- {owner: SchedulingShard, api: v1, resources: [configmaps, services], names: *shard}
- {owner: SchedulingShard, api: policy/v1, resources: [poddisruptionbudgets], names: *shard}
- {owner: SchedulingShard, api: discovery.k8s.io/v1, resources: [endpointslices], names: [{{ printf "%s-leader" $name | quote }}]}
- {owner: SchedulingShard, api: autoscaling.k8s.io/v1, resources: [verticalpodautoscalers], names: *shard}
{{- end }}
{{- end }}
{{- end }}

{{- define "kompass.gpu.operandRules" -}}
{{- range .operands }}
{{- if eq $.cluster (or (default false .cluster) (ne (default $.namespace .namespace) $.namespace)) }}
- apiGroups: [{{ if eq .api "v1" }}""{{ else }}{{ first (splitList "/" .api) | quote }}{{ end }}]
  resources: {{ .resources | toJson }}
  resourceNames: {{ .names | toJson }}
  verbs: ["get"]
{{- end }}
{{- end }}
{{- end }}
