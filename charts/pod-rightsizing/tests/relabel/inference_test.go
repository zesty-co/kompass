package relabeltest

import (
	"bytes"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/prometheus/prometheus/model/labels"
	"github.com/prometheus/prometheus/model/relabel"
	"gopkg.in/yaml.v2"
)

type scrapeJob struct {
	Name      string `yaml:"job_name"`
	Path      string `yaml:"metrics_path"`
	Scheme    string `yaml:"scheme"`
	Interval  string `yaml:"scrape_interval"`
	Discovery []struct {
		AttachMetadata struct {
			Node bool `yaml:"node"`
		} `yaml:"attach_metadata"`
		Namespaces struct {
			Names []string `yaml:"names"`
		} `yaml:"namespaces"`
	} `yaml:"kubernetes_sd_configs"`
	Rules       []*relabel.Config `yaml:"relabel_configs"`
	MetricRules []*relabel.Config `yaml:"metric_relabel_configs"`
}

func render(t *testing.T, values string) ([]scrapeJob, error) {
	return renderScrapeKey(t, values, "inference.yaml")
}

func renderScrapeKey(t *testing.T, values, key string) ([]scrapeJob, error) {
	t.Helper()
	chart, err := filepath.Abs("../..")
	if err != nil {
		t.Fatal(err)
	}
	// Helm treats commas in a -f argument as file separators. Test names can
	// contain commas, so use a stable temp-directory prefix rather than t.TempDir.
	dir, err := os.MkdirTemp("", "inference-relabel-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(dir) })
	file := filepath.Join(dir, "values.yaml")
	defaults := filepath.Join(dir, "defaults.yaml")
	if err := os.WriteFile(defaults, []byte("gpu:\n  enabled: true\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(file, []byte(values), 0600); err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command("helm", "template", "ci", chart, "-f", defaults,
		"-f", filepath.Join(chart, "tests/render/fixtures/guardian-request-ceilings-values.yaml"),
		"-f", file, "--show-only", "templates/config/custom-scrape.yaml")
	// Helm warnings belong in diagnostics, not in the YAML we parse.
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	data, err := cmd.Output()
	if err != nil {
		return nil, fmt.Errorf("helm: %w: %s", err, stderr.String())
	}
	if stderr.Len() > 0 {
		t.Logf("helm: %s", stderr.String())
	}
	var cm struct {
		Data map[string]string `yaml:"data"`
	}
	if err := yaml.Unmarshal(data, &cm); err != nil {
		t.Fatal(err)
	}
	var jobs []scrapeJob
	if err := yaml.Unmarshal([]byte(cm.Data[key]), &jobs); err != nil {
		t.Fatal(err)
	}
	for _, j := range jobs {
		if len(j.MetricRules) != 0 {
			t.Fatalf("%s filters exposed metrics", j.Name)
		}
	}
	return jobs, nil
}

func mustRender(t *testing.T, values string) []scrapeJob {
	t.Helper()
	jobs, err := render(t, values)
	if err != nil {
		t.Fatal(err)
	}
	return jobs
}

func pod(name string, overrides map[string]string) map[string]string {
	result := map[string]string{
		"__address__": "10.0.0.1:9090", "__meta_kubernetes_pod_ip": "10.0.0.1",
		"__meta_kubernetes_pod_name": name, "__meta_kubernetes_namespace": "production",
		"__meta_kubernetes_pod_uid": "pod-uid", "__meta_kubernetes_pod_node_name": "gpu-node",
		"__meta_kubernetes_pod_phase": "Running", "__meta_kubernetes_pod_container_init": "false",
		"__meta_kubernetes_pod_container_name": "model", "__meta_kubernetes_pod_container_port_name": "metrics",
		"__meta_kubernetes_pod_container_port_number": "9090", "__meta_kubernetes_pod_container_port_protocol": "TCP",
	}
	for k, v := range overrides {
		result[k] = v
	}
	return result
}

// Execute the generated configuration using Prometheus' real relabel engine.
// Identical final label sets represent one vmagent scrape target.
func targets(jobs []scrapeJob, discovered ...map[string]string) []map[string]string {
	result := []map[string]string{}
	seen := map[string]bool{}
	for _, j := range jobs {
		for _, p := range discovered {
			if len(j.Discovery) > 0 && len(j.Discovery[0].Namespaces.Names) > 0 {
				allowed := false
				for _, ns := range j.Discovery[0].Namespaces.Names {
					allowed = allowed || ns == p["__meta_kubernetes_namespace"]
				}
				if !allowed {
					continue
				}
			}
			base := map[string]string{"job": j.Name, "__metrics_path__": j.Path, "__scheme__": j.Scheme}
			for k, v := range p {
				base[k] = v
			}
			out, keep := relabel.Process(labels.FromMap(base), j.Rules...)
			if !keep {
				continue
			}
			key := out.String()
			if !seen[key] {
				result = append(result, out.Map())
				seen[key] = true
			}
		}
	}
	return result
}

func checkOne(t *testing.T, jobs []scrapeJob, p map[string]string, expected map[string]string) {
	t.Helper()
	got := targets(jobs, p)
	if len(got) != 1 {
		t.Fatalf("expected one target, got %#v", got)
	}
	for k, v := range expected {
		if got[0][k] != v {
			t.Errorf("%s: got %q, want %q", k, got[0][k], v)
		}
	}
	for k := range got[0] {
		if strings.HasPrefix(k, "__meta_") || strings.HasPrefix(k, "__tmp_") {
			t.Errorf("discovery label leaked: %s", k)
		}
	}
}

func TestInferenceAutomaticDiscovery(t *testing.T) {
	jobs := mustRender(t, "{}")
	for _, tc := range []struct{ name, engine, port string }{
		{"my-vllm-model-123", "vllm", "8000"}, {"my-sglang-model-456", "sglang", "30000"},
	} {
		t.Run(tc.engine, func(t *testing.T) {
			annotation := "__meta_kubernetes_pod_annotation_kompass_zesty_co_" + tc.engine + "_auto_discovered"
			checkOne(t, jobs, pod("model-server", map[string]string{annotation: "true"}), map[string]string{
				"job": tc.engine + "-auto", "__address__": "10.0.0.1:" + tc.port,
			})
			checkOne(t, jobs, pod(tc.name, nil), map[string]string{
				"job": tc.engine + "-auto", "engine": tc.engine, "__address__": "10.0.0.1:" + tc.port,
				"__metrics_path__": "/metrics", "__scheme__": "http", "namespace": "production",
				"pod": tc.name, "pod_uid": "pod-uid", "node": "gpu-node", "container": "",
			})
		})
	}
	for _, j := range jobs {
		if j.Interval != "30s" {
			t.Errorf("unexpected interval: %s", j.Interval)
		}
	}
	for _, tc := range []struct {
		name      string
		overrides map[string]string
	}{
		{"unrelated-pod", nil},
		{"model-disabled", map[string]string{"__meta_kubernetes_pod_annotation_kompass_zesty_co_vllm_auto_discovered": "false"}},
		{"model-opt-out", map[string]string{"__meta_kubernetes_pod_annotation_kompass_zesty_co_sglang_auto_discovered": "true", "__meta_kubernetes_pod_annotation_prometheus_io_scrape": "false"}},
		{"vllm-completed", map[string]string{"__meta_kubernetes_pod_phase": "Succeeded"}},
		{"vllm-init", map[string]string{"__meta_kubernetes_pod_container_init": "true"}},
		{"sglang-pending", map[string]string{"__meta_kubernetes_pod_phase": "Pending"}},
		{"vllm-opt-out", map[string]string{"__meta_kubernetes_pod_annotation_prometheus_io_scrape": "false"}},
		{"sglang-opt-out", map[string]string{"__meta_kubernetes_pod_annotation_prometheus_io_scrape": "False"}},
		{"vllm-no-ip", map[string]string{"__meta_kubernetes_pod_ip": ""}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := targets(jobs, pod(tc.name, tc.overrides)); len(got) != 0 {
				t.Fatalf("unexpected targets: %#v", got)
			}
		})
	}
}

func TestInferenceRenderWithKubeconfigWarnings(t *testing.T) {
	// Helm 3.16 (used by CI) warns on stderr for group-readable kubeconfigs.
	// Those warnings must not become part of the rendered YAML.
	kubeconfig := filepath.Join(t.TempDir(), "config")
	if err := os.WriteFile(kubeconfig, []byte("apiVersion: v1\nkind: Config\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(kubeconfig, 0640); err != nil {
		t.Fatal(err)
	}
	t.Setenv("KUBECONFIG", kubeconfig)
	jobs := mustRender(t, "{}")
	checkOne(t, jobs, pod("vllm-model", nil), map[string]string{"job": "vllm-auto"})
}

func TestInferenceEndpointAnnotationsAndIPv6(t *testing.T) {
	jobs := mustRender(t, "{}")
	checkOne(t, jobs, pod("vllm-custom", map[string]string{
		"__meta_kubernetes_pod_ip":                              "2001:db8::1",
		"__meta_kubernetes_pod_annotation_prometheus_io_port":   "8443",
		"__meta_kubernetes_pod_annotation_prometheus_io_path":   "/custom",
		"__meta_kubernetes_pod_annotation_prometheus_io_scheme": "https",
	}), map[string]string{"__address__": "[2001:db8::1]:8443", "__metrics_path__": "/custom", "__scheme__": "https"})
	for _, invalidPort := range []string{"0", "65536", "70000", "-1", "not-a-port"} {
		checkOne(t, jobs, pod("vllm-custom", map[string]string{"__meta_kubernetes_pod_annotation_prometheus_io_port": invalidPort}), map[string]string{"__address__": "10.0.0.1:8000"})
	}
}

func TestInferenceMultiPortAndUndeclaredPorts(t *testing.T) {
	jobs := mustRender(t, "{}")
	first := pod("vllm-model", nil)
	sidecar := pod("vllm-model", map[string]string{
		"__address__": "10.0.0.1:8081", "__meta_kubernetes_pod_container_name": "sidecar",
		"__meta_kubernetes_pod_container_port_name": "admin", "__meta_kubernetes_pod_container_port_number": "8081",
	})
	noPorts := pod("vllm-model", map[string]string{
		"__address__": "10.0.0.1", "__meta_kubernetes_pod_container_port_name": "", "__meta_kubernetes_pod_container_port_number": "",
	})
	if got := targets(jobs, first, sidecar, noPorts); len(got) != 1 {
		t.Fatalf("duplicate targets: %#v", got)
	}
	checkOne(t, jobs, noPorts, map[string]string{"__address__": "10.0.0.1:8000", "container": ""})
}

const customerValues = `gpuMetrics:
  vllm:
    scrapeConfigs:
      - labels: {app: model-server, tier: inference}
        annotations: {"monitoring.example.com/scrape": true}
        namespaces: [production]
        port: 9000
        path: /explicit
        scheme: https
      - labels: {app: model-server}
        namespaces: [production]
        port: 9001
`

func TestInferenceCustomerSelectionAndPrecedence(t *testing.T) {
	jobs := mustRender(t, customerValues)
	for _, tc := range []struct {
		name         string
		overrides    map[string]string
		job, address string
	}{
		{"all-labels", map[string]string{"__meta_kubernetes_pod_label_app": "model-server", "__meta_kubernetes_pod_label_tier": "inference"}, "vllm-custom-1", "10.0.0.1:9000"},
		{"annotation-alone", map[string]string{"__meta_kubernetes_pod_annotation_monitoring_example_com_scrape": "true"}, "vllm-custom-1", "10.0.0.1:9000"},
		{"partial-labels-match-second-rule", map[string]string{"__meta_kubernetes_pod_label_app": "model-server"}, "vllm-custom-2", "10.0.0.1:9001"},
		{"matching-name-falls-back", nil, "vllm-auto", "10.0.0.1:8000"},
		{"custom-before-discovery", map[string]string{"__meta_kubernetes_pod_label_app": "model-server", "__meta_kubernetes_pod_annotation_kompass_zesty_co_vllm_auto_discovered": "true"}, "vllm-custom-2", "10.0.0.1:9001"},
		{"earlier-rule-in-different-namespace", map[string]string{"__meta_kubernetes_pod_label_app": "model-server", "__meta_kubernetes_namespace": "other"}, "vllm-auto", "10.0.0.1:8000"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := pod("vllm-model", tc.overrides)
			checkOne(t, jobs, p, map[string]string{"job": tc.job, "__address__": tc.address})
		})
	}
	p := pod("custom-name", map[string]string{
		"__meta_kubernetes_pod_annotation_monitoring_example_com_scrape": "true",
		"__meta_kubernetes_pod_annotation_prometheus_io_port":            "8123",
		"__meta_kubernetes_pod_annotation_prometheus_io_path":            "/annotation",
		"__meta_kubernetes_pod_annotation_prometheus_io_scheme":          "http",
		"__meta_kubernetes_pod_annotation_prometheus_io_scrape":          "false",
	})
	checkOne(t, jobs, p, map[string]string{"job": "vllm-custom-1", "__address__": "10.0.0.1:9000", "__metrics_path__": "/explicit", "__scheme__": "https"})
	if got := targets(jobs, pod("custom-name", map[string]string{"__meta_kubernetes_pod_label_tier": "inference"})); len(got) != 0 {
		t.Fatalf("partial label match accepted: %#v", got)
	}
}

func TestInferenceLiteralSelectors(t *testing.T) {
	jobs := mustRender(t, `gpuMetrics:
  vllm:
    autoDiscovery: {enabled: false}
    scrapeConfigs:
      - labels: {"example.com/model": "model.v1+"}
        annotations: {one: a, two: b}
`)
	for _, overrides := range []map[string]string{
		{"__meta_kubernetes_pod_label_example_com_model": "model.v1+"},
		{"__meta_kubernetes_pod_annotation_one": "a", "__meta_kubernetes_pod_annotation_two": "b"},
	} {
		checkOne(t, jobs, pod("custom", overrides), map[string]string{"job": "vllm-custom-1"})
	}
	for _, overrides := range []map[string]string{
		{"__meta_kubernetes_pod_label_example_com_model": "modelXv111"},
		{"__meta_kubernetes_pod_annotation_one": "a"},
	} {
		if got := targets(jobs, pod("custom", overrides)); len(got) != 0 {
			t.Fatalf("nonliteral or partial match: %#v", got)
		}
	}
}

func TestInferenceNamespaceScopes(t *testing.T) {
	jobs := mustRender(t, `gpuMetrics:
  vllm:
    autoDiscovery: {namespaces: [inference]}
    scrapeConfigs:
      - labels: {app: model}
        namespacesToExclude: [excluded]
  sglang:
    autoDiscovery: {namespacesToExclude: [excluded]}
`)
	for _, name := range []string{"vllm-model", "sglang-model"} {
		if got := targets(jobs, pod(name, map[string]string{"__meta_kubernetes_namespace": "excluded", "__meta_kubernetes_pod_label_app": "model"})); len(got) != 0 {
			t.Fatalf("excluded namespace scraped: %#v", got)
		}
		checkOne(t, jobs, pod(name, map[string]string{"__meta_kubernetes_namespace": "inference"}), map[string]string{"job": strings.Split(name, "-")[0] + "-auto"})
	}
	if got := targets(jobs, pod("vllm-model", nil)); len(got) != 0 {
		t.Fatalf("outside allowlist: %#v", got)
	}
	checkOne(t, jobs, pod("custom", map[string]string{"__meta_kubernetes_pod_label_app": "model"}), map[string]string{"job": "vllm-custom-1"})
}

func TestInferenceNamedPort(t *testing.T) {
	jobs := mustRender(t, `gpuMetrics:
  sglang:
    scrapeConfigs:
      - labels: {app: engine}
        portName: metrics
`)
	p := pod("sglang-model", map[string]string{"__meta_kubernetes_pod_label_app": "engine"})
	checkOne(t, jobs, p, map[string]string{"job": "sglang-custom-1", "__address__": "10.0.0.1:9090", "container": "model"})
	for _, overrides := range []map[string]string{
		{"__meta_kubernetes_pod_container_port_name": "admin"},
		{"__meta_kubernetes_pod_container_port_protocol": "UDP"},
		{"__meta_kubernetes_pod_container_port_name": ""},
	} {
		overrides["__meta_kubernetes_pod_label_app"] = "engine"
		if got := targets(jobs, pod("sglang-model", overrides)); len(got) != 0 {
			t.Fatalf("wrong endpoint or auto fallback: %#v", got)
		}
	}
}

func TestSharedScrapeValidation(t *testing.T) {
	for _, tc := range []struct{ rule, message string }{
		{`{labels: {a: null}}`, "scalar values"},
		{`{labels: {a: b}, namespaces: [null]}`, "namespaces must contain non-empty strings"},
		{`{labels: {a: b}, path: relative}`, "path must start with /"},
		{`{labels: {a: b}, scrapeInterval: nonsense}`, "scrapeInterval must be a duration"},
		{`{labels: {a: b}, scrapeInterval: 0s}`, "scrapeInterval must be a duration"},
		{`{labels: {a: b}, scrapeInterval: 1s1h}`, "scrapeInterval must be a duration"},
		{`{labels: {app: [java]}}`, "scalar values"},
		{`{annotations: {app: {name: java}}}`, "scalar values"},
		{`{labels: {a: b}, namespaces: ['']}`, "namespaces must contain non-empty strings"},
		{`{labels: {a: b}, namespacesToExclude: [7]}`, "namespacesToExclude must contain non-empty strings"},
	} {
		t.Run(tc.rule, func(t *testing.T) {
			for _, config := range []string{
				"jvmMetrics: {enabled: true, scrapeConfigs: [%s]}",
				"gpuMetrics: {vllm: {scrapeConfigs: [%s]}}",
				"gpuMetrics: {sglang: {scrapeConfigs: [%s]}}",
			} {
				_, err := render(t, fmt.Sprintf(config, tc.rule))
				if err == nil || !strings.Contains(err.Error(), tc.message) {
					t.Errorf("%s: want %q, got %v", config, tc.message, err)
				}
			}
		})
	}
}

func TestInferenceInvalidConfiguration(t *testing.T) {
	for _, tc := range []struct{ rule, message string }{
		{`{}`, "must define labels or annotations"},
		{`{labels: wrong}`, "labels must be a map"},
		{`{labels: {a: b}, namespaces: []}`, "namespaces cannot be empty"},
		{`{labels: {a: b}, namespaces: production}`, "namespaces must be a list"},
		{`{labels: {a: b}, namespaces: [a], namespacesToExclude: [b]}`, "cannot set both namespaces"},
		{`{labels: {a: b}, port: 0}`, "port must be an integer"},
		{`{labels: {a: b}, port: 65536}`, "port must be an integer"},
		{`{labels: {a: b}, port: 1.5}`, "port must be an integer"},
		{`{labels: {a: b}, port: 8000, portName: metrics}`, "cannot set both port"},
		{`{labels: {a: b}, portName: ''}`, "portName must be a non-empty string"},
		{`{labels: {a: b}, scheme: ftp}`, "scheme must be either http or https"},
		{`{labels: {a: b}, tlsConfig: {insecureSkipVerify: 'yes'}}`, "insecureSkipVerify must be a boolean"},
		{`{labels: {a: b}, tlsConfig: {unknown: true}}`, "tlsConfig only supports"},
	} {
		t.Run(tc.rule, func(t *testing.T) {
			_, err := render(t, "gpuMetrics:\n  vllm:\n    scrapeConfigs:\n      - "+tc.rule+"\n")
			if err == nil || !strings.Contains(err.Error(), tc.message) {
				t.Fatalf("want %q, got %v", tc.message, err)
			}
		})
	}
}

func TestInferenceDisabledAndMetricsOnly(t *testing.T) {
	disabled := mustRender(t, "gpu:\n  enabled: false\njvmMetrics:\n  enabled: true\n  scrapeConfigs:\n    - labels: {app: java}\n")
	if len(disabled) != 0 {
		t.Fatal("GPU disabled but inference jobs rendered")
	}
	customOnly := mustRender(t, `gpuMetrics:
  vllm:
    autoDiscovery: {enabled: false}
    scrapeConfigs:
      - labels: {app: model}
  sglang:
    autoDiscovery: {enabled: false}
`)
	if len(customOnly) != 1 || customOnly[0].Name != "vllm-custom-1" {
		t.Fatalf("unexpected jobs: %#v", customOnly)
	}
	normal := mustRender(t, "{}")
	metricsOnly := mustRender(t, "gpu:\n  enabled: false\ngpuMetrics:\n  enabled: true\n")
	if !reflect.DeepEqual(normal, metricsOnly) {
		t.Fatal("stack and metrics-only jobs differ")
	}
}

func TestInferenceInvalidConfigShapes(t *testing.T) {
	for _, tc := range []struct{ values, message string }{
		{"gpuMetrics:\n  vllm: false\n", "gpuMetrics.vllm must be a map"},
		{"gpuMetrics:\n  sglang:\n    autoDiscovery: false\n", "gpuMetrics.sglang.autoDiscovery must be a map"},
		{"gpuMetrics:\n  vllm:\n    autoDiscovery: {enabled: 'false'}\n", "autoDiscovery.enabled must be a boolean"},
		{"gpuMetrics:\n  vllm:\n    scrapeConfigs: {}\n", "scrapeConfigs must be a list"},
		{"gpuMetrics:\n  sglang:\n    autoDiscovery: {scheme: ftp}\n", "gpuMetrics.sglang.autoDiscovery.scheme must be either http or https"},
	} {
		t.Run(tc.message, func(t *testing.T) {
			_, err := render(t, tc.values)
			if err == nil || !strings.Contains(err.Error(), tc.message) {
				t.Fatalf("want %q, got %v", tc.message, err)
			}
		})
	}
}

func TestDCGMDiscoveryPreservesExplicitNodeSharingState(t *testing.T) {
	jobs, err := renderScrapeKey(t, "gpu:\n  enabled: false\ngpuMetrics:\n  enabled: true\n", "gpu.yaml")
	if err != nil {
		t.Fatal(err)
	}
	var dcgm []scrapeJob
	for _, j := range jobs {
		if j.Name == "dcgm-exporter" {
			dcgm = append(dcgm, j)
		}
	}
	if len(dcgm) != 1 || len(dcgm[0].Discovery) != 1 || !dcgm[0].Discovery[0].AttachMetadata.Node {
		t.Fatalf("DCGM discovery must attach node metadata: %+v", dcgm)
	}
	for _, strategy := range []string{"none", "time-slicing", "mps", ""} {
		t.Run("sharing_"+strategy, func(t *testing.T) {
			discovery := pod("dcgm-exporter", map[string]string{"__meta_kubernetes_pod_label_app_kubernetes_io_name": "dcgm-exporter", "__meta_kubernetes_pod_label_app_kubernetes_io_component": "dcgm-exporter", "__meta_kubernetes_node_label_nvidia_com_gpu_sharing_strategy": strategy})
			got := targets(dcgm, discovery)
			if len(got) != 1 {
				t.Fatalf("source discovery must retain telemetry for all sharing states: %v", got)
			}
			if got[0]["nvidia_gpu_sharing_strategy"] != strategy {
				t.Errorf("sharing evidence got %q, want %q", got[0]["nvidia_gpu_sharing_strategy"], strategy)
			}
			if got[0]["exporter_pod"] != "dcgm-exporter" || got[0]["exporter_namespace"] != "production" {
				t.Fatalf("exporter identity changed: %v", got[0])
			}
		})
	}
}
