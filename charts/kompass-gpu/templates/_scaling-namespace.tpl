{{/* Invoked with the KAI subchart context by the version-checked archive adapter. */}}
{{- define "kompass.gpu.scalingNamespace" -}}
{{- if .Values.global.clusterAutoscaling -}}
{{- $name := .Values.nodescaleadjuster.scalingPodNamespace -}}
{{- $ns := lookup "v1" "Namespace" "" $name -}}
{{- $meta := $ns.metadata | default dict -}}
{{- $annotations := $meta.annotations | default dict -}}
{{- $owned := and (eq (index ($meta.labels | default dict) "app.kubernetes.io/managed-by") "Helm")
                  (eq (index $annotations "meta.helm.sh/release-name") .Release.Name)
                  (eq (index $annotations "meta.helm.sh/release-namespace") .Release.Namespace) -}}
{{- if or (not $ns) $owned }}
apiVersion: v1
kind: Namespace
metadata:
  name: {{ $name | quote }}
  annotations:
    helm.sh/resource-policy: keep
  {{- with .Values.nodescaleadjuster.labels }}
  labels:
    {{- toYaml . | nindent 4 }}
  {{- end }}
{{- end -}}
{{- end -}}
{{- end -}}
