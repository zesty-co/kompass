{{/* VictoriaMetrics helpers */}}

{{/*
Generate VM single service name
*/}}
{{- define "kompass.victoria-metrics.vmsingle.service.name" -}}
{{ required "values.victoriaMetrics.server.fullnameOverride is required" .Values.victoriaMetrics.server.fullnameOverride }}
{{- end -}}

{{/*
Generate VM single url
*/}}
{{- define "kompass.victoria-metrics.vmsingle.url" -}}
{{- $url := printf "http://%s:8428" (include "kompass.victoria-metrics.vmsingle.service.name" .) -}}
{{- include "kompass.victoria-metrics.backendURL" (dict "root" . "appKey" "server" "url" $url) -}}
{{- end -}}

{{/*
Generate VM cluster vmselect service name
*/}}
{{- define "kompass.victoria-metrics.vmcluster.vmselect.service.name" -}}
{{ required "values.victoriaMetricsCluster.vmselect.fullnameOverride is required" .Values.victoriaMetricsCluster.vmselect.fullnameOverride }}
{{- end -}}

{{/*
Generate VM cluster vmselect url
*/}}
{{- define "kompass.victoria-metrics.vmcluster.vmselect.tenant.url" -}}
http://{{ include "kompass.victoria-metrics.vmcluster.vmselect.service.name" . }}:8481/select/0:0
{{- end -}}

{{/*
Generate VM cluster vmselect url
*/}}
{{- define "kompass.victoria-metrics.vmcluster.vmselect.url" -}}
{{ include "kompass.victoria-metrics.vmcluster.vmselect.route" . }}/prometheus
{{- end -}}

{{- define "kompass.victoria-metrics.vmcluster.vmselect.route" -}}
{{- $url := include "kompass.victoria-metrics.vmcluster.vmselect.tenant.url" . -}}
{{- include "kompass.victoria-metrics.backendURL" (dict "root" . "appKey" "vmselect" "url" $url) -}}
{{- end -}}

{{/*
Generate VM cluster vminsert service name
*/}}
{{- define "kompass.victoria-metrics.vmcluster.vminsert.service.name" -}}
{{ required "values.victoriaMetricsCluster.vminsert.fullnameOverride is required" .Values.victoriaMetricsCluster.vminsert.fullnameOverride }}
{{- end -}}

{{/*
Generate VM cluster vminsert url
*/}}
{{- define "kompass.victoria-metrics.vmcluster.vminsert.url" -}}
{{- $url := printf "http://%s:8480/insert/0:0/prometheus" (include "kompass.victoria-metrics.vmcluster.vminsert.service.name" .) -}}
{{- include "kompass.victoria-metrics.backendURL" (dict "root" . "appKey" "vminsert" "url" $url) -}}
{{- end -}}

{{/* High level helper*/}}

{{/* VMAuth and the migration Job can reach a managed backend from different namespaces. */}}
{{- define "kompass.victoria-metrics.backendURL" -}}
{{- $charts := .root.Subcharts -}}
{{- $chart := ternary $charts.victoriaMetrics $charts.victoriaMetricsCluster (eq .appKey "server") -}}
{{- $host := (urlParse .url).hostname -}}
{{- $url := .url -}}
{{- if and $chart (index $chart.Values .appKey).enabled (not (contains "." $host)) -}}
  {{- $ns := include "vm.namespace" (dict "helm" $chart "appKey" .appKey) -}}
  {{- $authNs := .root.Release.Namespace -}}
  {{- with $charts.victoriaMetricsAuth -}}{{- $authNs = include "vm.namespace" . -}}{{- end -}}
  {{- if or (ne $authNs $ns) (ne .root.Release.Namespace $ns) -}}
    {{- $url = replace (print "://" $host ":") (print "://" $host "." $ns ":") .url -}}
  {{- end -}}
{{- end -}}
{{- $url -}}
{{- end -}}

{{/* Use the VMAuth chart's naming context and primary HTTP Service port for clients and scrapes. */}}
{{- define "kompass.victoria-metrics.auth.service" -}}
{{- $ctx := dict "helm" .Subcharts.victoriaMetricsAuth "kindOverride" "vmauth" -}}
{{- $auth := .Values.victoriaMetricsAuth -}}
{{- $primary := dict "name" "http" "value" ($auth.extraArgs | default dict).httpListenAddr -}}
{{- $primaryIndex := 0 -}}
{{- if not $primary.value -}}
  {{- range $i, $listener := $auth.http -}}
    {{- if $listener.primary -}}{{- $primary = $listener -}}{{- $primaryIndex = $i -}}{{- end -}}
  {{- end -}}
{{- end -}}
{{- /* VMAuth pairs each effective --tls flag with the listener at the same index. */ -}}
{{- $tls := list -}}
{{- range include "vmauth.args" $ctx | fromYamlArray -}}
  {{- if eq . "--tls" -}}
    {{- $tls = append $tls true -}}
  {{- else if hasPrefix "--tls=" . -}}
    {{- range splitList "," (trimPrefix "--tls=" .) -}}
      {{- $tls = append $tls (has (lower .) (list "true" "t" "1")) -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- $override := get ($auth.service.portOverrides | default dict) $primary.name | default dict -}}
{{- $port := coalesce $override.port $auth.service.servicePort (include "vm.port.from.flag" (dict "flag" $primary.value "default" "8427")) -}}
name: {{ include "vm.plain.fullname" $ctx | quote }}
namespace: {{ include "vm.namespace" $ctx | quote }}
port: {{ $port | quote }}
scheme: {{ ternary "https" "http" (and (gt (len $tls) $primaryIndex) (index $tls $primaryIndex)) }}
{{- end -}}

{{/*
vmagent's flagutil.ArrayString splits on commas outside quotes and balanced
brackets. A URL inside another destination's query string is not a writer.
*/}}
{{- define "kompass.victoria-metrics.writeURLs" -}}
{{- $urls := list -}}
{{- $pairs := dict "[" "]" "(" ")" "{" "}" -}}
{{- $closing := list -}}
{{- $item := "" -}}
{{- range regexFindAll `"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^"'\[\](){},]+|.` (printf "%s," .) -1 -}}
  {{- if and (eq . ",") (empty $closing) -}}
    {{- if and (hasPrefix `"` $item) (hasSuffix `"` $item) -}}
      {{- /* Keep unsupported escapes literal. In particular, Go does not unquote \/ as JSON does. */ -}}
      {{- $item = trimPrefix `"` $item | trimSuffix `"` | replace `\"` `"` | replace `\\` `\` -}}
    {{- else if and (hasPrefix "'" $item) (hasSuffix "'" $item) -}}
      {{- $item = trimPrefix "'" $item | trimSuffix "'" | replace `\'` `'` | replace `\\` `\` -}}
    {{- end -}}
    {{- $urls = append $urls $item -}}
    {{- $item = "" -}}
  {{- else -}}
    {{- if hasKey $pairs . -}}
      {{- $closing = append $closing (get $pairs .) -}}
    {{- else if and $closing (eq . (last $closing)) -}}
      {{- $closing = initial $closing -}}
    {{- end -}}
    {{- $item = print $item . -}}
  {{- end -}}
{{- end -}}
{{- toJson $urls -}}
{{- end -}}

{{- define "kompass.validate.victoriaMetricsEndpoints" -}}
{{- /* The cluster dependency places all Services in its chart namespace, even when a pod overrides it. */ -}}
{{- with .Subcharts.victoriaMetricsCluster -}}
  {{- $ns := include "vm.namespace" . -}}
  {{- $cluster := .Values -}}
  {{- range $key := list "vmselect" "vminsert" "vmstorage" -}}
    {{- $app := merge (deepCopy (index $cluster $key)) ($cluster.common | default dict) -}}
    {{- if and $app.enabled $app.service.enabled $app.namespaceOverride (ne $app.namespaceOverride $ns) -}}
      {{- fail (printf "victoriaMetricsCluster.%s pods in %s cannot be selected by the Service in %s. Remove component and common namespace overrides and use victoriaMetricsCluster.namespaceOverride" $key $app.namespaceOverride $ns) -}}
    {{- end -}}
    {{- if and (eq $key "vminsert") $app.enabled $app.relabel.enabled -}}
      {{- /* The cluster chart overwrites this flag after it merges extraArgs. */ -}}
      {{- $path := ($app.extraArgs | default dict).relabelConfig -}}
      {{- if and $path (ne (toString $path) "/relabelconfig/relabel.yml") -}}
        {{- fail "Remove victoriaMetricsCluster.vminsert.extraArgs.relabelConfig or set it to /relabelconfig/relabel.yml. For custom rules, set victoriaMetricsCluster.vminsert.relabel.configMap." -}}
      {{- end -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- $name := .Values.global.victoriaMetricsNameOverride -}}
{{- $base := .Values.global.victoriaMetricsRemoteUrl -}}
{{- $write := .Values.global.victoriaMetricsRemotePrometheusWriteUrl -}}
{{- $agent := .Values.victoriaMetricsAgent.enabled -}}
{{- $alert := .Values.victoriaMetricsAlert.enabled -}}
{{- $worker := false -}}
{{- with index .Subcharts "kompass-insights" -}}
  {{- $policy := (.Values.internal | default dict).dynamicPolicy | default dict -}}
  {{- $worker = not (empty $policy.imageTag) -}}
{{- end -}}
{{- $writer := or $agent $alert $worker -}}
{{- $defaultName := "kompass-victoria-metrics-auth" -}}
{{- $defaultBase := printf "http://%s:8427" $defaultName -}}
{{- if or (not (kindIs "string" $base)) (empty (trim $base)) -}}
  {{- fail "global.victoriaMetricsRemoteUrl must be a non-empty URL" -}}
{{- else if and $writer (or (not (kindIs "string" $write)) (empty (trim $write))) -}}
  {{- fail "global.victoriaMetricsRemotePrometheusWriteUrl must be a non-empty URL" -}}
{{- else -}}
  {{- $customBase := ne $base $defaultBase -}}
  {{- $customWrite := and $writer (ne $write (printf "%s/api/v1/write" $defaultBase)) -}}
  {{- $agentCtx := dict "helm" .Subcharts.victoriaMetricsAgent "kindOverride" "vmagent" -}}
  {{- $alertCtx := dict "helm" .Subcharts.victoriaMetricsAlert "appKey" "server" "kindOverride" "vmalert" -}}
  {{/* Rightsizing consumes the query URL in the release namespace even with rightsizing.enabled=false. */}}
  {{- $namespaces := list .Release.Namespace -}}
  {{- if and $agent $agentCtx.helm -}}
    {{- $namespaces = append $namespaces (include "vm.namespace" $agentCtx) -}}
  {{- end -}}
  {{- if and $alert $alertCtx.helm -}}
    {{- $alertNs := include "vm.namespace" $alertCtx -}}
    {{- $accountNs := include "vm.namespace" $alertCtx.helm -}}
    {{- if and $alertCtx.helm.Values.serviceAccount.create (ne $alertNs $accountNs) -}}
      {{- fail (printf "vmalert in %s cannot use its chart-managed ServiceAccount in %s. Remove the server namespace override and set victoriaMetricsAlert.namespaceOverride instead" $alertNs $accountNs) -}}
    {{- end -}}
    {{- $namespaces = append $namespaces $alertNs -}}
  {{- end -}}
  {{- if and .Values.grafana.enabled .Values.grafana.deployDataSource .Subcharts.grafana -}}
    {{- $namespaces = append $namespaces (include "grafana.namespace" .Subcharts.grafana) -}}
  {{- end -}}
  {{- if and .Values.victoriaMetricsAuth.enabled (.Values.victoriaMetricsAuth.service).enabled -}}
    {{- $service := include "kompass.victoria-metrics.auth.service" . | fromYaml -}}
    {{- $namespaces = append $namespaces $service.namespace -}}
    {{- if or (not (kindIs "string" $name)) (not (regexMatch `^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$` $name)) -}}
      {{- fail "global.victoriaMetricsNameOverride must be a DNS label of 1 to 63 characters" -}}
    {{- else if and (ne $name $defaultName) (ne $service.name $name) -}}
      {{- fail "Remove victoriaMetricsAuth.fullnameOverride or set it to global.victoriaMetricsNameOverride" -}}
    {{- end -}}
    {{- $pattern := printf `^https?://%s(\.%s(\.svc(\.[a-z0-9.-]+)?)?)?:%s/?$` (regexQuoteMeta $service.name) (regexQuoteMeta $service.namespace) (regexQuoteMeta $service.port) -}}
    {{- if not (regexMatch $pattern $base) -}}
      {{- $host := ternary (printf "%s.%s" $service.name $service.namespace) $service.name (gt (len (uniq $namespaces)) 1) -}}
      {{- fail (printf "Set global.victoriaMetricsRemoteUrl to the VMAuth Service URL (http://%s:%s) and global.victoriaMetricsRemotePrometheusWriteUrl to that URL plus /api/v1/write" $host $service.port) -}}
    {{- else if and $writer (ne $write (printf "%s/api/v1/write" (trimSuffix "/" $base))) -}}
      {{- fail "Set global.victoriaMetricsRemotePrometheusWriteUrl to global.victoriaMetricsRemoteUrl plus /api/v1/write" -}}
    {{- end -}}
  {{- else if and $writer (ne $customBase $customWrite) -}}
    {{- fail "With external VMAuth and an active writer, override both global.victoriaMetricsRemoteUrl and global.victoriaMetricsRemotePrometheusWriteUrl or keep both defaults" -}}
  {{- end -}}
  {{- $namespaces = uniq $namespaces -}}
  {{- if gt (len $namespaces) 1 -}}
    {{- $shortName := `^[A-Za-z0-9-]+$` -}}
    {{- if or (regexMatch $shortName (urlParse $base).hostname) (and $writer (regexMatch $shortName (urlParse $write).hostname)) -}}
      {{- fail (printf "VictoriaMetrics spans namespaces %s. Use namespace-qualified hosts (<service>.<namespace>) in global.victoriaMetricsRemoteUrl and, for active writers, global.victoriaMetricsRemotePrometheusWriteUrl" (join ", " $namespaces)) -}}
    {{- end -}}
  {{- end -}}

  {{/* The charts do not template URL values. Check their effective flags, including extraArgs precedence. */}}
  {{- $errors := list -}}
  {{- if and $agent $customWrite -}}
    {{- $prefix := "--remoteWrite.url=" -}}
    {{- $found := false -}}
    {{- range include "vmagent.args" $agentCtx | fromYamlArray -}}
      {{- if and (hasPrefix $prefix .) (has $write (include "kompass.victoria-metrics.writeURLs" (trimPrefix $prefix .) | fromJsonArray)) -}}
        {{- $found = true -}}
        {{- break -}}
      {{- end -}}
    {{- end -}}
    {{- if not $found -}}
      {{- $errors = append $errors "set at least one victoriaMetricsAgent.remoteWrite[].url to global.victoriaMetricsRemotePrometheusWriteUrl" -}}
    {{- end -}}
  {{- end -}}
  {{- if and $alert $customBase -}}
    {{- /* vmalert uses scalar Go flags: a bare boolean is true and the last occurrence wins. */ -}}
    {{- $flags := dict -}}
    {{- range include "vmalert.args" $alertCtx | fromYamlArray -}}
      {{- $arg := splitn "=" 2 (trimPrefix "--" .) -}}
      {{- $_ := set $flags $arg._0 ($arg._1 | default "true") -}}
    {{- end -}}
    {{- $truthy := list "true" "t" "1" -}}
    {{- $fullRead := has (lower (get $flags "remoteRead.disablePathAppend")) $truthy -}}
    {{- $fullWrite := has (lower (get $flags "remoteWrite.disablePathAppend")) $truthy -}}
    {{- $prefix := has (lower (get $flags "datasource.appendTypePrefix")) $truthy -}}
    {{- $readSuffix := ternary "/api/v1/query" "" $fullRead -}}
    {{- $expectedRead := print (trimSuffix "/" $base) $readSuffix -}}
    {{- range $flag, $path := dict "datasource" "datasource" "remoteRead" "remote.read" -}}
      {{- $url := trimSuffix "/" (get $flags (printf "%s.url" $flag)) -}}
      {{- if and (eq $flag "datasource") $prefix -}}{{- $url = print $url "/prometheus" -}}{{- end -}}
      {{- if ne $url $expectedRead -}}
        {{- $hint := ternary " plus /api/v1/query" "" $fullRead -}}
        {{- $errors = append $errors (printf "set victoriaMetricsAlert.server.%s.url to global.victoriaMetricsRemoteUrl%s" $path $hint) -}}
      {{- end -}}
    {{- end -}}
    {{- $expectedWrite := urlParse $write -}}
    {{- $actualWrite := urlParse (get $flags "remoteWrite.url") -}}
    {{- if not $fullWrite -}}
      {{- if not (hasSuffix "/api/v1/write" $expectedWrite.path) -}}
        {{- fail "global.victoriaMetricsRemotePrometheusWriteUrl path must end with /api/v1/write unless vmalert sets remoteWrite.disablePathAppend=true" -}}
      {{- end -}}
      {{- $_ := set $expectedWrite "path" (trimSuffix "/api/v1/write" $expectedWrite.path) -}}
    {{- end -}}
    {{- $_ := set $actualWrite "path" (trimSuffix "/" $actualWrite.path) -}}
    {{- if not (deepEqual $actualWrite $expectedWrite) -}}
      {{- $hint := ternary "" " without /api/v1/write" $fullWrite -}}
      {{- $errors = append $errors (printf "set victoriaMetricsAlert.server.remote.write.url to global.victoriaMetricsRemotePrometheusWriteUrl%s" $hint) -}}
    {{- end -}}
  {{- end -}}
  {{- if $errors -}}
    {{- fail (printf "VictoriaMetrics endpoint mismatch: %s. Remove conflicting extraArgs." (join "; " $errors)) -}}
  {{- end -}}
{{- end -}}
{{- end -}}

{{/*
Validate VM topology for VMAuth routing
*/}}
{{- define "kompass.victoria-metrics.auth.topology.validate" -}}
{{- if .Values.victoriaMetricsAuth.enabled -}}
{{- if .Values.victoriaMetricsAuth.useSingle -}}
{{- if not .Values.victoriaMetrics.enabled -}}
{{- fail "invalid VictoriaMetrics topology: victoriaMetricsAuth.useSingle=true requires victoriaMetrics.enabled=true" -}}
{{- end -}}
{{- else -}}
{{- if not .Values.victoriaMetricsCluster.enabled -}}
{{- fail "invalid VictoriaMetrics topology: victoriaMetricsAuth.useSingle=false requires victoriaMetricsCluster.enabled=true" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Generate VM select endpoint
*/}}
{{- define "kompass.victoria-metrics.select.endpoint" -}}
{{- if .Values.victoriaMetricsAuth.useSingle -}}
{{ include "kompass.victoria-metrics.vmsingle.url" . }}
{{- else -}}
{{ include "kompass.victoria-metrics.vmcluster.vmselect.url" . }}
{{- end -}}
{{- end -}}

{{/*
Generate VM insert endpoint
*/}}
{{- define "kompass.victoria-metrics.insert.endpoint" -}}
{{- if .Values.victoriaMetricsAuth.useSingle -}}
{{ include "kompass.victoria-metrics.vmsingle.url" . }}
{{- else -}}
{{ include "kompass.victoria-metrics.vmcluster.vminsert.url" . }}
{{- end -}}
{{- end -}}

{{/*
Generate VMUI endpoint
*/}}
{{- define "kompass.victoria-metrics.vmui.endpoint" -}}
{{- if .Values.victoriaMetricsAuth.useSingle -}}
{{ include "kompass.victoria-metrics.vmsingle.url" . }}
{{- else -}}
{{ include "kompass.victoria-metrics.vmcluster.vmselect.route" . }}
{{- end -}}
{{- end -}}
