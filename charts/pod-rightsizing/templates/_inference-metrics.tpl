{{/* Validate one customer/automatic inference scrape rule before rendering jobs. */}}
{{- define "pod-rightsizing.inference.validateRule" -}}
{{- $rule := .rule -}}
{{- $key := .key -}}
{{- include "pod-rightsizing.validateScrapeConfig" . -}}
{{- if and (hasKey $rule "port") (hasKey $rule "portName") -}}
{{- fail (printf "%s cannot set both port and portName" $key) -}}
{{- end -}}
{{- if hasKey $rule "port" -}}
{{- if or (not (regexMatch "^[0-9]+$" (toString $rule.port))) (lt (int $rule.port) 1) (gt (int $rule.port) 65535) -}}
{{- fail (printf "%s.port must be an integer between 1 and 65535" $key) -}}
{{- end -}}
{{- end -}}
{{- if and (hasKey $rule "portName") (or (not (kindIs "string" $rule.portName)) (empty $rule.portName)) -}}
{{- fail (printf "%s.portName must be a non-empty string" $key) -}}
{{- end -}}
{{- range $field, $_ := $rule.tlsConfig -}}
{{- if ne $field "insecureSkipVerify" -}}
{{- fail (printf "%s.tlsConfig only supports insecureSkipVerify" $key) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* Each job computes the same first matching rule. Namespace constraints are part
of selection, so an earlier rule in another namespace cannot shadow this job.
Use ordinary relabel actions, compatible with Prometheus and vmagent. */}}
{{- define "pod-rightsizing.inference.selection" -}}
{{- range $index, $rule := .rules }}
- target_label: __tmp_inference_candidate
  replacement: ""
{{- $namespacePattern := ".*" -}}
{{- with $rule.namespaces -}}
{{- $patterns := list -}}
{{- range . -}}{{- $patterns = append $patterns (regexQuoteMeta .) -}}{{- end -}}
{{- $namespacePattern = printf "(%s)" (join "|" $patterns) -}}
{{- end -}}
{{- $groups := list -}}
{{- if $rule.automatic -}}
{{- $groups = list
    (dict (printf "__meta_kubernetes_pod_annotation_kompass_zesty_co_%s_auto_discovered" $.engine) "true")
    (dict "__meta_kubernetes_pod_name" (printf ".*%s.*" $.engine)) -}}
{{- else -}}
{{- range $kind := list "labels" "annotations" -}}
{{- $group := dict -}}
{{- range $name, $value := (get $rule $kind | default dict) -}}
{{- $prefix := ternary "label" "annotation" (eq $kind "labels") -}}
{{- $_ := set $group (printf "__meta_kubernetes_pod_%s_%s" $prefix (regexReplaceAll "[^a-zA-Z0-9_]" $name "_")) (regexQuoteMeta (toString $value)) -}}
{{- end -}}
{{- if $group -}}{{- $groups = append $groups $group -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- range $group := $groups }}
- source_labels:
    - __meta_kubernetes_namespace
    {{- range $name := keys $group | sortAlpha }}
    - {{ $name }}
    {{- end }}
  regex: {{ $patterns := list $namespacePattern }}{{ range $name := keys $group | sortAlpha }}{{ $patterns = append $patterns (get $group $name) }}{{ end }}{{ join ";" $patterns | quote }}
  target_label: __tmp_inference_candidate
  replacement: {{ toString (add $index 1) | quote }}
{{- end }}
{{- with $rule.namespacesToExclude }}
- source_labels: [__meta_kubernetes_namespace]
  regex: {{ $patterns := list }}{{ range . }}{{ $patterns = append $patterns (regexQuoteMeta .) }}{{ end }}{{ join "|" $patterns | quote }}
  target_label: __tmp_inference_candidate
  replacement: ""
{{- end }}
{{- if $rule.automatic }}
- source_labels: [__meta_kubernetes_pod_annotation_prometheus_io_scrape]
  regex: "(?i:false)"
  target_label: __tmp_inference_candidate
  replacement: ""
{{- end }}
- source_labels: [__tmp_inference_selected, __tmp_inference_candidate]
  regex: ";(.+)"
  target_label: __tmp_inference_selected
  replacement: "$1"
{{- end -}}
{{- end -}}
