{{/*
Helper templates for the Kompass Bridge component.
*/}}

{{/*
Short component name.
*/}}
{{- define "kompass.bridge.name" -}}
kompass-bridge
{{- end -}}

{{/*
Fully qualified name for Bridge resources.
*/}}
{{- define "kompass.bridge.fullname" -}}
{{- printf "%s-bridge" (include "prefix.name" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
Selector labels for Bridge pods.
*/}}
{{- define "kompass.bridge.selectorLabels" -}}
app.kubernetes.io/name: {{ include "kompass.bridge.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/*
Required labels for Bridge resources and pods.
*/}}
{{- define "kompass.bridge.requiredLabels" -}}
app.kubernetes.io/part-of: kompass
{{- end -}}

{{/*
Common labels for Bridge resources.
*/}}
{{- define "kompass.bridge.labels" -}}
helm.sh/chart: {{ include "kompass.chart" . }}
{{ include "kompass.bridge.selectorLabels" . }}
app.kubernetes.io/component: bridge
{{ include "kompass.bridge.requiredLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/*
Resolved container image reference.
Falls back to .Chart.AppVersion when image.tag is empty.
*/}}
{{- define "kompass.bridge.image" -}}
{{- $img := (index .Values "kompass-bridge" "image") | default (dict) -}}
{{- $registry := $img.registry | default "" -}}
{{- $repository := $img.repository | default "" -}}
{{- $tag := default .Chart.AppVersion $img.tag -}}
{{- if $registry -}}
{{- $repository = printf "%s/%s" $registry $repository -}}
{{- end -}}
{{- with .Values.global.zestyImageRegistry -}}
{{- $repository = printf "%s/%s" (trimSuffix "/" .) (regexReplaceAll `^([^/]*[.:][^/]*|localhost)/` $repository "") -}}
{{- end -}}
{{- $ref := printf "%s:%v" $repository $tag -}}
{{- $locks := index (.Chart.Annotations | default dict) "zesty.co/staging-images" | default "{}" | mustFromJson -}}
{{- $ref }}{{ with index $locks $ref }}@{{ . }}{{ end -}}
{{- end -}}

{{/*
Kompass Bridge service
*/}}
{{- define "kompass.bridge.service" -}}
{{- (index .Values.global "kompass-bridge").name -}}
{{- end -}}

{{/* Release-specific Lease for actor cleanup leadership. */}}
{{- define "kompass.bridge.cleanupLeaderElectionID" -}}
{{- $bridge := index .Values "kompass-bridge" -}}
{{- $suffix := $bridge.manager.leaderElection.idSuffix | default "kompass-bridge-actor-cleanup" -}}
{{- printf "%s-%s" .Release.Name $suffix | trunc 63 | trimSuffix "-" -}}
{{- end -}}
