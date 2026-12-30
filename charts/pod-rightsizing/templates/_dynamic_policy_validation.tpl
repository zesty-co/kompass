{{/* The dynamic policies reserve the lowest precedence in each Policy API group. */}}
{{- define "pod-rightsizing.validate.dynamicPolicyPriority" -}}
{{- if and .Release.IsUpgrade (ne .Values.actionTaker.enableWebhooks false) -}}
{{- $dynamicPolicyName := "dynamic-policy" -}}
{{- $reservedPriority := "9223372036854775807" -}}
{{- range $apiVersion := list "rightsizing.kompass.zesty.co/v1alpha1" "horizontalscaling.kompass.zesty.co/v1alpha1" -}}
{{- if $.Capabilities.APIVersions.Has (printf "%s/Policy" $apiVersion) -}}
{{- range (lookup $apiVersion "Policy" "" "").items -}}
{{- if and (ne .metadata.name $dynamicPolicyName) (eq (toString .spec.priority) $reservedPriority) -}}
{{- fail (printf "Policy %s in %s uses priority %s reserved for %s; change its priority and retry the Helm upgrade" .metadata.name $apiVersion $reservedPriority $dynamicPolicyName) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
