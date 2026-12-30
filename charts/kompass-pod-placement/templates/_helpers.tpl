{{/*
Helper template
*/}}
{{- define "kompass-pod-placement.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "kompass-pod-placement.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- printf "%s" $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "kompass-pod-placement.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimAll "._-" }}
{{- end }}

{{/*
Required labels for pod-placement resources and pods.
*/}}
{{- define "kompass-pod-placement.requiredLabels" -}}
app.kubernetes.io/part-of: kompass
{{- end -}}

{{/*
Common labels
*/}}
{{- define "kompass-pod-placement.labels" -}}
{{- include "kompass-pod-placement.selectorLabels" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ include "kompass-pod-placement.chart" . }}
{{ include "kompass-pod-placement.requiredLabels" . }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "kompass-pod-placement.selectorLabels" -}}
app.kubernetes.io/name: {{ include "kompass-pod-placement.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Render affinity configuration
*/}}
{{- define "kompass-pod-placement.affinity" -}}
{{- if .Values.affinity -}}
{{- toYaml .Values.affinity -}}
{{- else -}}
podAntiAffinity:
  preferredDuringSchedulingIgnoredDuringExecution:
    - weight: 100
      podAffinityTerm:
        labelSelector:
          matchLabels:
            {{- include "kompass-pod-placement.selectorLabels" . | nindent 12 }}
        topologyKey: kubernetes.io/hostname
{{- end }}
{{- end }}

{{/*
Create image reference
*/}}
{{- define "kompass-pod-placement.image" -}}
{{- $repository := .Values.image.registry -}}
{{- with .Values.global.zestyImageRegistry -}}
{{- $repository = printf "%s/%s" (trimSuffix "/" .) (regexReplaceAll `^([^/]*[.:][^/]*|localhost)/` $repository "") -}}
{{- end -}}
{{- $ref := printf "%s:%v" $repository (default .Chart.AppVersion .Values.image.tag) -}}
{{- $locks := index (.Chart.Annotations | default dict) "zesty.co/staging-images" | default "{}" | mustFromJson -}}
{{- $ref }}{{ with index $locks $ref }}@{{ . }}{{ end -}}
{{- end }}

{{- define "kompass-pod-placement.webhook.certificateName" -}}
{{ include "kompass-pod-placement.fullname" . }}-webhook-cert
{{- end }}
