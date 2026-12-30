{{/* Shared checks for JVM and inference scrape rules. Automatic inference uses engine discovery. */}}
{{- define "pod-rightsizing.validateScrapeConfig" -}}
{{- $rule := .rule -}}
{{- $key := .key -}}
{{- if not (kindIs "map" $rule) -}}
{{- fail (printf "%s must be a map" $key) -}}
{{- end -}}
{{- if and (not .automatic) (not (or $rule.labels $rule.annotations)) -}}
{{- fail (printf "%s must define labels or annotations" $key) -}}
{{- end -}}
{{- range $field := list "labels" "annotations" -}}
{{- if hasKey $rule $field -}}
{{- if not (kindIs "map" (get $rule $field)) -}}
{{- fail (printf "%s.%s must be a map" $key $field) -}}
{{- end -}}
{{- range $name, $value := get $rule $field -}}
{{- if or (empty $name) (kindIs "invalid" $value) (kindIs "map" $value) (kindIs "slice" $value) -}}
{{- fail (printf "%s.%s must contain non-empty keys and scalar values" $key $field) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- range $field := list "namespaces" "namespacesToExclude" "scrapeInterval" "path" "scheme" -}}
{{- if and (hasKey $rule $field) (empty (get $rule $field)) -}}
{{- fail (printf "%s.%s cannot be empty" $key $field) -}}
{{- end -}}
{{- end -}}
{{- range $field := list "namespaces" "namespacesToExclude" -}}
{{- if and (hasKey $rule $field) (not (kindIs "slice" (get $rule $field))) -}}
{{- fail (printf "%s.%s must be a list" $key $field) -}}
{{- end -}}
{{- range (get $rule $field | default list) -}}
{{- if or (not (kindIs "string" .)) (empty .) -}}
{{- fail (printf "%s.%s must contain non-empty strings" $key $field) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if and $rule.namespaces $rule.namespacesToExclude -}}
{{- fail (printf "%s cannot set both namespaces and namespacesToExclude" $key) -}}
{{- end -}}
{{- if and (hasKey $rule "path") (or (not (kindIs "string" $rule.path)) (not (hasPrefix "/" $rule.path))) -}}
{{- fail (printf "%s.path must start with /" $key) -}}
{{- end -}}
{{- if hasKey $rule "scrapeInterval" -}}
{{/* Keep units in descending order. Each number can include a decimal fraction. */}}
{{- $duration := "^(Ny)?(Nw)?(Nd)?(Nh)?(Nm)?(Ns)?(Nms)?$" | replace "N" "[0-9]+([.][0-9]+)?" -}}
{{- $interval := $rule.scrapeInterval -}}
{{- if or (not (kindIs "string" $interval)) (not (regexMatch $duration $interval)) (not (regexMatch "[1-9]" $interval)) -}}
{{- fail (printf "%s.scrapeInterval must be a duration such as 30s or 1m" $key) -}}
{{- end -}}
{{- end -}}
{{- if and (hasKey $rule "scheme") (not (has (toString $rule.scheme) (list "http" "https"))) -}}
{{- fail (printf "%s.scheme must be either http or https" $key) -}}
{{- end -}}
{{- if hasKey $rule "tlsConfig" -}}
{{- if not (kindIs "map" $rule.tlsConfig) -}}
{{- fail (printf "%s.tlsConfig must be a map" $key) -}}
{{- end -}}
{{- if and (hasKey $rule.tlsConfig "insecureSkipVerify") (not (kindIs "bool" $rule.tlsConfig.insecureSkipVerify)) -}}
{{- fail (printf "%s.tlsConfig.insecureSkipVerify must be a boolean" $key) -}}
{{- end -}}
{{- end -}}
{{- end -}}
