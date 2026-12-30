{{- define "kompass.gpuInventoryRequired" -}}
{{- $gpu := .Values.gpu -}}
{{- and .Values.rightsizing.gpu.enabled (or
      (index $gpu "kai-scheduler").enabled
      (index $gpu "gpu-fractioning").enabled
      (index $gpu "gpu-operator").enabled) -}}
{{- end -}}

{{- define "kompass.gpuKaiConfig" -}}
{{- $kai := index .Values.gpu "kai-scheduler" -}}
{{- $scheduler := "kai-scheduler" -}}
{{- $label := "kai.scheduler/queue" -}}
{{- $name := .Values.rightsizing.gpu.defaultQueue -}}
{{- $field := "rightsizing.gpu.defaultQueue" -}}
{{- if $kai.enabled -}}
  {{- $name = $kai.defaultQueue.childName -}}
  {{- $field = "gpu.kai-scheduler.defaultQueue.childName" -}}
  {{- $label = $kai.podgrouper.queueLabelKey | default $label -}}
{{- else -}}
  {{- if eq (toString $name) "" -}}{{- $name = "default-queue" -}}{{- end -}}
  {{- /* Offline renders use KAI defaults. Preflight checks them against the live Config. */ -}}
  {{- with lookup "kai.scheduler/v1" "Config" "" "kai-config" -}}
    {{- $scheduler = .spec.global.schedulerName | default $scheduler -}}
    {{- $label = .spec.global.queueLabelKey | default $label -}}
  {{- end -}}
{{- end -}}
{{- if or (not (kindIs "string" $name)) (gt (len $name) 63) (not (regexMatch "^[a-z0-9]([-a-z0-9]*[a-z0-9])?([.][a-z0-9]([-a-z0-9]*[a-z0-9])?)*$" $name)) -}}
  {{- fail (printf "KAI requires a GPU leaf queue. Pass --set-string %s=<queue-name> using a DNS subdomain of at most 63 characters for the Pod label." $field) -}}
{{- end -}}
{{- dict "schedulerName" $scheduler "queueLabelKey" $label "defaultQueue" $name | toJson -}}
{{- end -}}

{{- /* An empty list discovers all namespaces. Restricted discovery must still find local GPU components. */ -}}
{{- define "kompass.gpuMetricsNamespaces" -}}
{{- $namespaces := .Values.gpu.metrics.namespaces -}}
{{- if $namespaces -}}
  {{- $namespaces = append $namespaces .Release.Namespace | uniq -}}
{{- end -}}
{{- $namespaces | toJson -}}
{{- end -}}

{{- /* Keep vmagent discovery and the validator's live metrics check in sync. */ -}}
{{- define "kompass.dcgmDiscovery" -}}
{{- $metrics := .Values.gpu.metrics -}}
{{- $operator := index .Values.gpu "gpu-operator" -}}
{{- $external := not (and $operator.enabled $operator.dcgmExporter.enabled) -}}
{{- $service := $metrics.dcgmServiceName -}}
{{- if or (not (kindIs "string" $service)) (gt (len $service) 63) (not (regexMatch "^[a-z0-9]([-a-z0-9]*[a-z0-9])?$" $service)) -}}
  {{- fail "gpu.metrics.dcgmServiceName must be a Kubernetes Service name." -}}
{{- end -}}
{{- $namespaces := include "kompass.gpuMetricsNamespaces" . | fromJsonArray -}}
{{- $port := "gpu-metrics|(http-)?metrics|metrics-http|http" -}}
{{- if $external -}}
  {{- with $metrics.dcgmServiceNamespace -}}
    {{- if and $namespaces (not (has . $namespaces)) -}}
      {{- fail "gpu.metrics.dcgmServiceNamespace must be the release namespace or included in gpu.metrics.namespaces when discovery is restricted." -}}
    {{- end -}}
    {{- $namespaces = list . -}}
  {{- end -}}
  {{- $port = printf "(%s)?" $port -}}
  {{- with $metrics.dcgmServicePortName -}}{{- $port = regexQuoteMeta . -}}{{- end -}}
{{- else if or (ne $service "nvidia-dcgm-exporter") $metrics.dcgmServiceNamespace $metrics.dcgmServicePortName (ne $metrics.dcgmMetricsPath "/metrics") -}}
  {{- fail "Custom gpu.metrics.dcgm settings require an external DCGM Exporter." -}}
{{- end -}}
{{- if not (regexMatch "^/[a-zA-Z0-9_/-]+$" $metrics.dcgmMetricsPath) -}}
  {{- fail "gpu.metrics.dcgmMetricsPath must be an absolute metrics path such as /metrics." -}}
{{- end -}}
{{- dict "external" $external "serviceName" $service "namespaces" $namespaces
         "portRegex" $port "path" $metrics.dcgmMetricsPath | toJson -}}
{{- end -}}

{{- define "kompass.gpuScrapeJobs" -}}
{{- $dcgm := include "kompass.dcgmDiscovery" . | fromJson -}}
- job_name: "gpu-fractioning-metricsd"
  scrape_interval: {{ include "kompass.scrapeInterval" . }}
  kubernetes_sd_configs:
    - role: pod
      {{- with include "kompass.gpuMetricsNamespaces" . | fromJsonArray }}
      namespaces:
        names:
          {{- toYaml . | nindent 10 }}
      {{- end }}
  relabel_configs:
    - source_labels: [__meta_kubernetes_pod_label_app_kubernetes_io_component]
      regex: fractiond
      action: keep
    - source_labels: [__meta_kubernetes_pod_container_port_name]
      regex: metrics
      action: keep
    - source_labels: [__meta_kubernetes_pod_label_app_kubernetes_io_managed_by]
      regex: gpu-fractioning
      action: keep
    - source_labels: [__meta_kubernetes_namespace]
      target_label: namespace
    - source_labels: [__meta_kubernetes_pod_name]
      target_label: pod
    - source_labels: [__meta_kubernetes_pod_node_name]
      target_label: node

- job_name: "nvidia-dcgm-exporter"
  scrape_interval: {{ include "kompass.scrapeInterval" . }}
  {{- if ne $dcgm.path "/metrics" }}
  metrics_path: {{ $dcgm.path | quote }}
  {{- end }}
  kubernetes_sd_configs:
    - role: endpoints
      attach_metadata:
        node: true
      {{- with $dcgm.namespaces }}
      namespaces:
        names:
          {{- toYaml . | nindent 10 }}
      {{- end }}
  relabel_configs:
    - source_labels: [__meta_kubernetes_node_label_nvidia_com_gpu_sharing_strategy]
      target_label: nvidia_gpu_sharing_strategy
    {{- if $dcgm.external }}
    {{- /* An unnamed endpoint must not match extra container ports discovered on the Pod. */}}
    - source_labels: [__meta_kubernetes_endpoint_port_protocol]
      regex: TCP
      action: keep
    {{- end }}
    - source_labels: [__meta_kubernetes_service_name]
      regex: {{ $dcgm.serviceName | quote }}
      action: keep
    - source_labels: [__meta_kubernetes_endpoint_port_name]
      regex: {{ $dcgm.portRegex | quote }}
      action: keep
    - source_labels: [__meta_kubernetes_namespace]
      target_label: namespace
{{- end -}}
