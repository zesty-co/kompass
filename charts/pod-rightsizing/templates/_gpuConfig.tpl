{{- define "rightsizing.gpuConfig" -}}
{{- if gt (float64 .Values.gpu.recommendation.increaseKVUsageThreshold) 1.0 }}
{{- fail "gpu.recommendation.increaseKVUsageThreshold must be between 0 and 1" }}
{{- end }}
{{- if and .Values.gpu.engineScriptEnv.sglang (eq .Values.gpu.engineScriptEnv.sglang .Values.gpu.engineScriptEnv.sglangMemFractionStatic) }}
{{- fail "gpu.engineScriptEnv.sglang and gpu.engineScriptEnv.sglangMemFractionStatic must name different environment variables" }}
{{- end }}
gpu.engineScriptEnv.vllm: {{ .Values.gpu.engineScriptEnv.vllm | quote }}
gpu.engineScriptEnv.sglang: {{ .Values.gpu.engineScriptEnv.sglang | quote }}
gpu.engineScriptEnv.sglangMemFractionStatic: {{ .Values.gpu.engineScriptEnv.sglangMemFractionStatic | quote }}
{{- range $engine, $matchers := .Values.gpu.detector }}
gpuDetector.{{ $engine }}.images: {{ join "," $matchers.images | quote }}
gpuDetector.{{ $engine }}.commands: {{ join "," $matchers.commands | quote }}
{{- end }}
{{- range $key, $value := .Values.gpu.recommendation }}
gpuRecommendation.{{ $key }}: {{ $value | quote }}
{{- end }}
{{- end -}}
