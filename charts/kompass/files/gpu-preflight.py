#!/usr/bin/env python3
"""GPU preflight only: inspect dependencies and temporary node probes, never reconcile them."""
import http.client
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import ssl
import subprocess
import sys
import time
import tomllib
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


class PreflightError(RuntimeError):
    pass


def version(value):
    match = re.match(r"^v?(\d+)\.(\d+)\.(\d+)(?:$|[-+])", value or "")
    if not match or re.search(r"(?:alpha|beta|rc)", value, re.I):
        raise PreflightError(f"Cannot verify stable version from {value!r}")
    return tuple(map(int, match.groups()))


def resource_key(obj):
    meta = obj["metadata"]
    return obj["apiVersion"], obj["kind"], meta.get("namespace", ""), meta["name"]


def display(obj):
    meta = obj["metadata"]
    return f"{obj['kind']} {meta.get('namespace', '<cluster>')}/{meta['name']}"


def image_tag(image):
    if "@" in image or ":" not in image.rsplit("/", 1)[-1]:
        raise PreflightError(f"Cannot verify version of image {image!r}; use a versioned image tag")
    return image.rsplit(":", 1)[-1]


class API:
    def __init__(self, timeout):
        self.timeout = timeout
        root = Path("/var/run/secrets/kubernetes.io/serviceaccount")
        self.token_path = root / "token"
        self.context = ssl.create_default_context(cafile=str(root / "ca.crt"))
        host = os.environ["KUBERNETES_SERVICE_HOST"]
        if ":" in host:
            host = f"[{host}]"
        self.base = f"https://{host}:{os.environ.get('KUBERNETES_SERVICE_PORT_HTTPS', '443')}"

    def request(self, path, method="GET", body=None, raw=False, missing_ok=False):
        headers = {"Authorization": "Bearer " + self.token_path.read_text().strip()}
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                          headers=headers, method=method)
        try:
            with urlopen(request, context=self.context, timeout=self.timeout) as response:
                data = response.read().decode()
        except HTTPError as error:
            if missing_ok and error.code == 404:
                return None
            # Do not log API response bodies, tokens, or full manifests.
            raise PreflightError(f"Kubernetes API {method} {path}: HTTP {error.code}; check validator RBAC and probe Pod admission policies") from error
        except OSError as error:
            raise PreflightError(f"Kubernetes API {method} {path}: {error}") from error
        return data if raw else json.loads(data)

    def list(self, path, **selectors):
        items, token = [], ""
        while True:
            result = self.request(path + "?" + urlencode({"limit": 500, "continue": token, **selectors}))
            # Typed Kubernetes lists can omit TypeMeta on individual items.
            # Restore it from the response envelope before ownership indexing.
            list_kind = result.get("kind", "")
            item_kind = list_kind[:-4] if list_kind.endswith("List") and list_kind != "List" else None
            for item in result["items"]:
                for field, fallback in (("apiVersion", result.get("apiVersion")), ("kind", item_kind)):
                    if not item.get(field):
                        if not fallback:
                            name = item.get("metadata", {}).get("name", "<unknown>")
                            raise PreflightError(f"Kubernetes API list {path}: item {name} is missing {field}, and the list envelope cannot supply it")
                        item[field] = fallback
                items.append(item)
            token = result.get("metadata", {}).get("continue", "")
            if not token:
                return items


class Report:
    def __init__(self):
        self.errors = []

    def log(self, level, message):
        print(f"{level}: {message}", flush=True)
        if level == "FAIL":
            self.errors.append(message)


# Component identifiers use labels and image repository names, so custom release names work.
COMPONENTS = {
    "GPU Operator": ("gpu-operator", "enabled"),
    "KAI Scheduler": ("kai-scheduler", "enabled"),
    "GPU fractioning": ("gpu-fractioning", "enabled"),
    "DCGM Exporter": ("gpu-operator", "dcgmExporter"),
    "NFD": ("gpu-operator", "nfd"),
    "NVIDIA Container Toolkit": ("gpu-operator", "toolkit"),
    "NVIDIA Driver": ("gpu-operator", "driver"),
    "NVIDIA Device Plugin": ("gpu-operator", "devicePlugin"),
    "GPU Feature Discovery": ("gpu-operator", "gfd"),
    "MIG Manager": ("gpu-operator", "migManager"),
    "DCGM": ("gpu-operator", "dcgm"),
}


DCGM_CONTAINER_NAMES = ("dcgm-exporter", "nvidia-dcgm-exporter")


def classify(obj):
    if obj["kind"] in ("ClusterPolicy", "GPUCluster", "NVIDIADriver"):
        return "GPU Operator"
    if obj["kind"] == "GpuFractioningConfig":
        return "GPU fractioning"
    if obj["kind"] == "Config" and obj["apiVersion"].startswith("kai.scheduler/"):
        return "KAI Scheduler"
    labels = obj["metadata"].get("labels", {})
    app = labels.get("app", "")
    name = labels.get("app.kubernetes.io/name", "")
    spec = obj.get("spec", {})
    containers = spec.get("template", {}).get("spec", spec).get("containers", [])
    full_images = [c["image"] for c in containers]
    images = [image.split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0] for image in full_images]
    if "gpu-operator" in images or app == "gpu-operator" or name == "gpu-operator":
        return "GPU Operator"
    if ("dcgm-exporter" in images or app == "nvidia-dcgm-exporter" or name == "dcgm-exporter"
            or any(c.get("name") in DCGM_CONTAINER_NAMES for c in containers)):
        return "DCGM Exporter"
    if any("gpu-fractioning/" in i for i in full_images) or name == "gpu-fractioning" or labels.get("app.kubernetes.io/managed-by") == "gpu-fractioning":
        return "GPU fractioning"
    if any("kai-scheduler/" in i for i in full_images) or app == "kai-operator" or name == "kai-scheduler":
        return "KAI Scheduler"
    if "node-feature-discovery" in images or name.startswith("node-feature-discovery"):
        return "NFD"
    for component, image, label in (
        ("NVIDIA Container Toolkit", "container-toolkit", "nvidia-container-toolkit-daemonset"),
        ("NVIDIA Driver", "driver", "nvidia-driver-daemonset"),
        ("GPU Feature Discovery", "gpu-feature-discovery", "gpu-feature-discovery"),
        ("MIG Manager", "k8s-mig-manager", "nvidia-mig-manager"),
        ("DCGM", "dcgm", "nvidia-dcgm"),
    ):
        if app == label or image in images:
            return component
    return None


def installing(config, component):
    chart, flag = COMPONENTS[component]
    values = config["gpu"].get(chart, {})
    enabled = values.get("enabled", True)
    return enabled if flag == "enabled" else enabled and values.get(flag, {}).get("enabled", component != "DCGM")


def disable_value(component):
    chart, flag = COMPONENTS[component]
    return f"gpu.{chart}." + ("enabled=false" if flag == "enabled" else f"{flag}.enabled=false")


def owned_by_release(obj, objects, config, visited=None):
    visited = set() if visited is None else visited
    key = resource_key(obj)
    if key in visited:
        return False
    visited.add(key)
    annotations = obj["metadata"].get("annotations", {})
    # Lifecycle stamps the release on managed configurations at creation.
    release = annotations.get("meta.helm.sh/release-name")
    release_namespace = annotations.get("meta.helm.sh/release-namespace")
    if release is not None or release_namespace is not None:
        return release == config["releaseName"] and release_namespace == config["namespace"]
    # Operator-created DaemonSets usually have no Helm annotations. Follow their CR owner.
    for owner in obj["metadata"].get("ownerReferences", []):
        for namespace in (obj["metadata"].get("namespace", ""), ""):
            parent = objects.get((owner["apiVersion"], owner["kind"], namespace, owner["name"]))
            if parent and parent["metadata"].get("uid") == owner["uid"] and owned_by_release(parent, objects, config, visited):
                return True
    return False


def check_components(config, objects, report):
    exporter = config["gpu"].get("gpu-operator", {}).get("dcgmExporter", {})
    if installing(config, "DCGM Exporter"):
        target = exporter.get("version", "4.6.1-4.8.4-distroless")
        if problem := exporter_version_error(target):
            report.log("FAIL", f"Configured DCGM Exporter version {target}: {problem}")
    index = {resource_key(obj): obj for obj in objects}
    # Device plugins only conflict on nodes where both owners deploy.
    components = {name: [] for name in COMPONENTS if name != "NVIDIA Device Plugin"}
    for obj in objects:
        component = classify(obj)
        if component:
            components[component].append(obj)
    for component, found in components.items():
        enabled = installing(config, component)
        required = component in ("GPU Operator", "KAI Scheduler", "GPU fractioning", "DCGM Exporter")
        if enabled and not found:
            report.log("INFO", f"{component} not found; it will be installed by Kompass.")
        has_controller = False
        for obj in found:
            same_release = owned_by_release(obj, index, config)
            # Disabling the operand makes GPU Operator remove our current exporter.
            if component == "DCGM Exporter" and not enabled and same_release:
                continue
            if not same_release and enabled:
                report.log("FAIL", f"{component} already exists: {display(obj)}. Set {disable_value(component)} to reuse it; Kompass will not adopt it.")
            elif same_release and enabled:
                report.log("PASS", f"{display(obj)} belongs to this Kompass release; installation/upgrade can continue.")
            else:
                report.log("INFO", f"Reusing existing {component}: {display(obj)} ({'this release' if same_release else 'external owner'}).")
            if obj["kind"] not in ("Deployment", "DaemonSet"):
                continue
            has_controller = True
            if not enabled and required and component != "DCGM Exporter":
                ready = "numberReady" if obj["kind"] == "DaemonSet" else "readyReplicas"
                if not obj.get("status", {}).get(ready):
                    report.log("WARN", f"{display(obj)} has no Ready Pods. Check {component} readiness after rollout.")
            if component not in ("GPU Operator", "DCGM Exporter"):
                continue
            checked = False
            for container in obj["spec"]["template"]["spec"]["containers"]:
                basename = container["image"].rsplit("/", 1)[-1].split(":", 1)[0].split("@", 1)[0]
                expected = "gpu-operator" if component == "GPU Operator" else "dcgm-exporter"
                names = (expected,) if component == "GPU Operator" else DCGM_CONTAINER_NAMES
                if basename != expected and container.get("name") not in names:
                    continue
                if component == "DCGM Exporter" and not enabled:
                    env = {item["name"]: item.get("value") for item in container.get("env", [])}
                    # NVIDIA clears memory limits only when the request is zero and the limit is unset.
                    if (env.get("NVIDIA_VISIBLE_DEVICES") != "runtime.nvidia.com/gpu=all"
                            or env.get("NVIDIA_GPU_MEMORY_REQUEST") != "0" or "NVIDIA_GPU_MEMORY_LIMIT" in env):
                        report.log("WARN", f"{display(obj)}: cannot confirm the DCGM memory reset configuration. "
                                   "Stale GPU memory limits can cause incorrect metrics and missing recommendations. "
                                   "See External DCGM checks in docs/gpu-fractioning.md.")
                checked = True
                try:
                    tag = image_tag(container["image"])
                    if component == "GPU Operator":
                        problem = "" if version(tag) >= (26, 7, 0) else "GPU Operator requires version 26.7.0 or newer"
                    else:
                        problem = exporter_version_error(tag)
                    if not problem:
                        report.log("PASS", f"{display(obj)} uses compatible {component} image {container['image']}.")
                    elif same_release and enabled:
                        report.log("INFO", f"{display(obj)} has version {tag}; this release will update {component} to the validated chart version. Runtime readiness is not checked by preflight.")
                    else:
                        report.log("FAIL", f"{display(obj)} uses {component} version {tag}: {problem}. Update the external image before reuse.")
                except PreflightError as error:
                    report.log("FAIL", f"{display(obj)}: {error}")
            if not checked:
                report.log("FAIL", f"{display(obj)}: cannot identify the {component} container to verify its version; preserve the standard container name when mirroring images.")
        if component == "KAI Scheduler" and not enabled:
            # Match Action Taker's Deployment index, not just any KAI component.
            if not any(o["kind"] == "Deployment" and o["metadata"]["name"] == "kai-operator"
                       and o["metadata"].get("labels", {}).get("app") == "kai-operator"
                       and not o["metadata"].get("deletionTimestamp") for o in found):
                report.log("FAIL", "Action Taker requires Deployment/kai-operator with label app=kai-operator. "
                           "Restore the KAI operator before reusing this installation.")
        elif required and not enabled and not has_controller:
            report.log("FAIL", f"{component} is disabled in values, but no existing controller was found. Enable it or install a compatible external component.")
    return index


def exporter_version_error(tag):
    # NVIDIA tags contain DCGM version, exporter version and an optional platform.
    match = re.fullmatch(r"v?(\d+\.\d+\.\d+)-(\d+\.\d+\.\d+)(?:-[\w.-]+)?", str(tag))
    if not match or re.search(r"(?:alpha|beta|rc)", tag, re.I):
        return "cannot verify a stable DCGM-exporter version pair"
    if version(match[1]) < (4, 6, 0):
        return f"DCGM {match[1]} is below minimum 4.6.0"
    if version(match[2]) < (4, 8, 3):
        return f"DCGM Exporter {match[2]} is below minimum 4.8.3"
    return ""


def setting(obj, path, default=None):
    """Read optional CR fields, including null fields omitted by the API."""
    value = obj
    for key in path.split("."):
        if not isinstance(value, dict) or value.get(key) is None:
            return default
        value = value[key]
    return value


def external_requirement(report, obj, field, found, expected, fix):
    target = display(obj) if isinstance(obj, dict) else obj
    if found == expected and type(found) is type(expected):
        report.log("PASS", f"External {target}: {field}={json.dumps(found)}.")
    else:
        report.log("FAIL", f"External {target}: {field} requires {json.dumps(expected)}, "
                   f"found {json.dumps(found)}. Fix: {fix} Update the customer's Helm/GitOps source "
                   "and reconcile it, then retry Kompass. Kompass will not modify this external component.")


# The DaemonSet controller adds these tolerations to its Pods.
DAEMONSET_TAINTS = {
    ("node.kubernetes.io/not-ready", "NoExecute"),
    ("node.kubernetes.io/unreachable", "NoExecute"),
    ("node.kubernetes.io/disk-pressure", "NoSchedule"),
    ("node.kubernetes.io/memory-pressure", "NoSchedule"),
    ("node.kubernetes.io/pid-pressure", "NoSchedule"),
    ("node.kubernetes.io/unschedulable", "NoSchedule"),
}


def tolerates(taint, toleration):
    if toleration.get("effect") and toleration["effect"] != taint["effect"]:
        return False
    if toleration.get("key") and toleration["key"] != taint["key"]:
        return False
    if taint["effect"] == "NoExecute" and toleration.get("tolerationSeconds") is not None:
        return False
    operator = toleration.get("operator") or "Equal"
    return operator == "Exists" or (operator == "Equal" and toleration.get("key") == taint["key"]
                                    and toleration.get("value", "") == taint.get("value", ""))


def check_daemon_taints(node, tolerations, target, fix, report, host_network=False):
    for taint in setting(node, "spec.taints", []):
        key, effect = taint["key"], taint["effect"]
        if effect not in ("NoSchedule", "NoExecute") or (key, effect) in DAEMONSET_TAINTS:
            continue
        if host_network and (key, effect) == ("node.kubernetes.io/network-unavailable", "NoSchedule"):
            continue
        if not any(tolerates(taint, t) for t in tolerations):
            report.log("FAIL", f"GPU node {node['metadata']['name']}: {target} requires a permanent toleration for "
                       f"{key}={taint.get('value', '')}:{effect}. Fix: add key={key}, operator=Exists, effect={effect} "
                       f"to {fix} and retry Kompass.")


def external_daemons(config, objects, metrics_namespaces, report):
    daemons = []
    for component in ("fractiond", "mpsd"):
        matches = [obj for obj in objects if obj["kind"] == "DaemonSet" and
                   obj["metadata"].get("labels", {}).get("app.kubernetes.io/component") == component and
                   any(ref.get("controller") and ref.get("uid") == config["metadata"].get("uid")
                       for ref in obj["metadata"].get("ownerReferences", []))]
        external_requirement(report, config, f"owned {component} DaemonSet count", len(matches), 1,
                             f"Restore the external gpu-fractioning operator and wait for it to reconcile {component}.")
        if component == "fractiond" and metrics_namespaces and len(matches) == 1:
            namespace = matches[0]["metadata"]["namespace"]
            if namespace not in metrics_namespaces:
                report.log("FAIL", f"External fractiond runs in namespace {namespace!r} outside the scrape scope. "
                           "Add it to gpu.metrics.namespaces or leave the list empty to discover all namespaces.")
        daemons.extend(matches)
    return daemons


def check_external_queue(name, api, report):
    fix = "Pass --set-string rightsizing.gpu.defaultQueue=<existing-leaf-queue> with guaranteed GPU quota."
    try:
        queues = {q["metadata"]["name"]: q for q in api.list("/apis/scheduling.run.ai/v2/queues")}
    except PreflightError as error:
        report.log("FAIL", f"Cannot verify KAI queue {name!r}: {error}")
        return
    if any(setting(q, "spec.parentQueue") == name for q in queues.values()):
        report.log("FAIL", f"KAI queue {name!r} has child queues. {fix}")
        return
    current = name
    visited = set()
    while current:
        queue = queues.get(current)
        if queue is None or queue["metadata"].get("deletionTimestamp"):
            report.log("FAIL", f"KAI queue {name!r} requires queue {current!r}, which is missing or being deleted. {fix}")
            return
        if current in visited:
            report.log("FAIL", f"KAI queue {name!r} has a parent cycle at {current!r}. {fix}")
            return
        visited.add(current)
        quota = setting(queue, "spec.resources.gpu.quota", 0)
        if quota != -1 and quota <= 0:
            report.log("FAIL", f"KAI queue {current!r} has GPU quota {quota}. "
                       f"Queue {name!r} and its parents each need a positive GPU quota or -1 (unlimited). {fix}")
            return
        current = setting(queue, "spec.parentQueue")
    report.log("PASS", f"KAI leaf queue {name!r} and its parents have guaranteed GPU quota")


def check_external_configuration(config, objects, nodes, report):
    """Validate reused components only; managed resources may be provisioned later.

    Fields/defaults follow KAI v0.19.0 and gpu-fractioning v0.1.8. This checks
    configuration, not Pod readiness or the result of a future reconciliation.
    """
    if not installing(config, "GPU Operator"):
        policies = [o for o in objects if o["kind"] == "ClusterPolicy" and o["apiVersion"].startswith("nvidia.com/")]
        external_requirement(report, "GPU Operator", "ClusterPolicy count", len(policies), 1,
                             "Restore the external NVIDIA GPU Operator ClusterPolicy in device-plugin mode.")
        for policy in policies:
            release = policy["metadata"].get("annotations", {}).get("meta.helm.sh/release-name")
            owner = f"NVIDIA GPU Operator release {release}" if release else "NVIDIA GPU Operator configuration"
            external_requirement(report, policy, "spec.cdi.enabled", setting(policy, "spec.cdi.enabled", True), True,
                                 f"Set cdi.enabled=true in the {owner}.")
            external_requirement(report, policy, "spec.cdi.nriPluginEnabled", setting(policy, "spec.cdi.nriPluginEnabled", False), False,
                                 f"Set cdi.nriPluginEnabled=false in the {owner} and keep host NRI enabled for fractiond. "
                                 "Wait for the toolkit rollout and verify 'kubectl get runtimeclass nvidia'. "
                                 "KAI can then assign the class automatically to eligible fractional Pods.")
    if not installing(config, "NVIDIA Container Toolkit"):
        runtime_class = next((o for o in objects if o["kind"] == "RuntimeClass" and o["metadata"]["name"] == "nvidia"), {})
        external_requirement(report, "RuntimeClass/nvidia", "handler", runtime_class.get("handler", "<RuntimeClass missing>"), "nvidia",
                             "Configure the NVIDIA toolkit runtime-class mode and wait for its rollout. "
                             "Verify 'kubectl get runtimeclass nvidia -o yaml' shows handler: nvidia.")
    if not installing(config, "KAI Scheduler"):
        configs = [o for o in objects if o["kind"] == "Config" and
                   o["apiVersion"].startswith("kai.scheduler/") and o["metadata"]["name"] == "kai-config"]
        external_requirement(report, "KAI Scheduler", "Config/kai-config count", len(configs), 1,
                             "Create the KAI Config/kai-config CR using the external KAI chart "
                             "(kaiConfig.render=true for GitOps, or its config-deployer hook).")
        for obj in configs:
            for field, default in (("schedulerName", "kai-scheduler"), ("queueLabelKey", "kai.scheduler/queue")):
                live = setting(obj, "spec.global." + field, default)
                rendered = config["kai"][field]
                if live != rendered:
                    report.log("FAIL", f"KAI spec.global.{field} is {live!r} but Kompass rendered {rendered!r}. "
                               "Render Kompass with cluster access to read Config/kai-config and retry.")
            path = "spec.admission.gpuFractionRuntimeClassName"
            if setting(obj, path) is None and setting(obj, "spec.admission.gpuPodRuntimeClassName") is not None:
                path = "spec.admission.gpuPodRuntimeClassName"
            external_requirement(report, obj, path, setting(obj, path, "nvidia"), "nvidia",
                                 "Set admission.gpuFractionRuntimeClassName=nvidia in the KAI release so its webhook "
                                 "assigns the runtime class to new fractional Pods.")
            external_requirement(report, obj, "spec.global.gpuSharingMode",
                                 setting(obj, "spec.global.gpuSharingMode", "NonMemoryEnforced"), "NvFractions",
                                 "Set global.gpuSharingMode=NvFractions in the external KAI chart, "
                                 "or spec.global.gpuSharingMode=NvFractions in Config/kai-config.")
            # NvFractions deliberately defaults the legacy admission.gpuSharing
            # and binder gpusharing plugin to false. Do not require those flags.
            for component in ("admission", "binder", "scheduler", "podGrouper", "podGroupController", "queueController", "nodeScaleAdjuster"):
                path = f"spec.{component}.service.enabled"
                fix = ("Set global.clusterAutoscaling=true in the external KAI chart; "
                       if component == "nodeScaleAdjuster" else "")
                external_requirement(report, obj, path, setting(obj, path, True), True,
                                     fix + f"set {path}=true in Config/kai-config so the required service is enabled.")
            mode = setting(obj, "spec.global.gpuSharingMode")
            path = "spec.binder.plugins.nvfractions.enabled"
            external_requirement(report, obj, path, setting(obj, path, mode == "NvFractions"), True,
                                 "Remove the disabling binder.plugins.nvfractions override or set it to enabled=true.")

        shards = [o for o in objects if o["kind"] == "SchedulingShard" and o["apiVersion"].startswith("kai.scheduler/")]
        external_requirement(report, "KAI Scheduler", "SchedulingShard present", bool(shards), True,
                             "Enable defaultShard.enabled=true in the external KAI chart or create a SchedulingShard CR.")
        for shard in shards:
            for resource in ("cpu", "gpu"):
                path = f"spec.placementStrategy.{resource}"
                external_requirement(report, shard, path, setting(shard, path, "binpack"), "binpack",
                                     f"Set {path}=binpack on this shard (scheduler.placementStrategy=binpack "
                                     "for the chart's default shard).")
            # User plugin overrides take precedence over placementStrategy.
            for plugin, expected in (("gpupack", True), ("gpusharingorder", True), ("nodeplacement", True), ("gpuspread", False)):
                path = f"spec.plugins.{plugin}.enabled"
                external_requirement(report, shard, path, setting(shard, path, expected), expected,
                                     f"Remove the conflicting {plugin} plugin override or set {path}={str(expected).lower()}.")
            for resource in ("cpu", "gpu"):
                path = f"spec.plugins.nodeplacement.arguments.{resource}"
                external_requirement(report, shard, path, setting(shard, path, "binpack"), "binpack",
                                     f"Remove the conflicting nodeplacement arguments override or set {path}=binpack.")
            path = "spec.args.scheduler-conf"
            external_requirement(report, shard, path, setting(shard, path, "/etc/config/config.yaml"), "/etc/config/config.yaml",
                                 "Remove the scheduler-conf override so this shard uses the operator-generated "
                                 "configuration that preflight can validate.")

    if not installing(config, "GPU fractioning"):
        namespaces = config["gpu"]["gpu-fractioning"]["metricsNamespaces"]
        fractions = [o for o in objects if o["kind"] == "GpuFractioningConfig" and
                     o["apiVersion"].startswith("gpu-fractioning.kai.scheduler/")]
        external_requirement(report, "GPU fractioning", "GpuFractioningConfig present", bool(fractions), True,
                             "Create a GpuFractioningConfig CR through the external gpu-fractioning installation.")
        relevant = {}
        for node in nodes:
            labels = node["metadata"].get("labels", {})
            matches = [o for o in fractions if all(labels.get(k) == v for k, v in setting(o, "spec.nodeSelector", {}).items())]
            external_requirement(report, f"GPU node {node['metadata']['name']}", "matching GpuFractioningConfig count",
                                 len(matches), 1, "Provide exactly one GpuFractioningConfig whose spec.nodeSelector "
                                 "matches this GPU node. Resolve missing or overlapping selectors in the external installation; "
                                 "nodeSelector is immutable, so retargeting an existing CR requires a planned replacement.")
            for obj in matches:
                relevant.setdefault(resource_key(obj), []).append(node)
        for obj in fractions:
            matched_nodes = relevant.get(resource_key(obj), [])
            if not matched_nodes:
                continue
            for daemon in external_daemons(obj, objects, namespaces, report):
                spec = daemon["spec"]["template"]["spec"]
                for node in matched_nodes:
                    check_daemon_taints(node, spec.get("tolerations") or [], display(daemon),
                                        f"{display(obj)} spec.tolerations through the external gpu-fractioning "
                                        "release's daemonTolerations (requires a supporting operator and CRD)",
                                        report, spec.get("hostNetwork", False))
            meta = obj["metadata"]
            release = meta.get("annotations", {}).get("meta.helm.sh/release-name") or meta.get("labels", {}).get("app.kubernetes.io/instance")
            owner = f" (release {release})" if release else ""
            external_requirement(report, obj, "spec.runtimeClassName", setting(obj, "spec.runtimeClassName", "nvidia"), "nvidia",
                                 f"Set runtimeClassName=nvidia in the fractioning chart{owner}. "
                                 "Use gpu-fractioning.runtimeClassName=nvidia when bundled with KAI.")
            external_requirement(report, obj, "spec.fractioningAgent.annotationPrefix",
                                 setting(obj, "spec.fractioningAgent.annotationPrefix", "nvidia.com/container.") or "nvidia.com/container.",
                                 "nvidia.com/container.", "Restore fractioningAgent.annotationPrefix=nvidia.com/container. "
                                 "so fractiond reads the memory-cap annotations written by KAI NvFractions.")
            external_requirement(report, obj, "spec.metricsAgent.enabled", setting(obj, "spec.metricsAgent.enabled", False), True,
                                 "Set metricsAgent.enabled=true in the external gpu-fractioning chart "
                                 "or spec.metricsAgent.enabled=true in this CR.")
            external_requirement(report, obj, "spec.fractioningAgent.failOpen", setting(obj, "spec.fractioningAgent.failOpen", False), False,
                                 "Set fractioningAgent.failOpen=false in the external chart (spec.fractioningAgent.failOpen=false "
                                 "in this CR) so enforcement failures cannot silently admit uncapped containers.")

        operators = [o for o in objects if o["kind"] == "Deployment" and classify(o) == "GPU fractioning"]
        external_requirement(report, "GPU fractioning", "operator Deployment present", bool(operators), True,
                             "Restore the external gpu-fractioning operator Deployment; daemon Pods alone cannot reconcile configuration.")
        for obj in operators:
            containers = [c for c in setting(obj, "spec.template.spec.containers", []) if
                          c.get("name") in ("manager", "operator") or
                          c.get("image", "").split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0] == "operator"]
            external_requirement(report, obj, "identifiable operator container count", len(containers), 1,
                                 "Preserve the standard manager/operator container name when mirroring the operator image.")
            for container in containers:
                entries = [e for e in container.get("env", []) if e.get("name") == "SUPPORT_SM_SHARING"]
                enabled = "unknown (missing or indirect environment setting)"
                if len(entries) == 1 and "value" in entries[0]:
                    raw = entries[0]["value"]
                    if raw in ("1", "t", "T", "TRUE", "true", "True"):
                        enabled = True
                    elif raw in ("0", "f", "F", "FALSE", "false", "False"):
                        enabled = False
                    else:
                        enabled = f"invalid boolean {raw!r}"
                elif not entries and not container.get("envFrom"):
                    # Only infer the default for the pinned, inspected operator
                    # version. Unknown binaries must expose their intent explicitly.
                    try:
                        if version(image_tag(container["image"])) in ((0, 1, 6), (0, 1, 8)):
                            enabled = True
                    except PreflightError:
                        pass
                external_requirement(report, obj, f"container {container['name']} SUPPORT_SM_SHARING", enabled, True,
                                     "Set supportSmSharing=true in the external gpu-fractioning chart "
                                     "(gpu-fractioning.supportSmSharing=true when installed as a KAI subchart). "
                                     "Use an operator supporting SM sharing and expose SUPPORT_SM_SHARING=true directly "
                                     "in its container environment so preflight can verify it without reading Secrets.")


def daemonset_owner(pod, index):
    for owner in pod["metadata"].get("ownerReferences", []):
        if owner["kind"] == "DaemonSet":
            ds = index.get((owner["apiVersion"], "DaemonSet", pod["metadata"]["namespace"], owner["name"]))
            if ds and ds["metadata"]["uid"] == owner["uid"]:
                return ds


def driver_container(container):
    return re.search(r"/(?:driver|nvidia-driver):", container["image"])


def check_driver(config, node, result, objects, driver_pods, report):
    name = node["metadata"]["name"]
    driver = result.get("driverVersion")
    if driver and version(driver)[0] >= 615:
        report.log("PASS", f"Node {name}: loaded NVIDIA driver {driver} meets r615+.")
        return
    operator = config["gpu"].get("gpu-operator", {})
    settings = operator.get("driver", {})
    can_install = operator.get("enabled", True) and settings.get("enabled", True)
    labels = node["metadata"].get("labels", {})
    can_install = can_install and labels.get("nvidia.com/gpu.deploy.driver") != "false" and labels.get("nvidia.com/gpu.deploy.operands") != "false"
    if not can_install:
        report.log("FAIL", f"Node {name}: NVIDIA driver {driver or 'is missing'} does not meet r615+, and Kompass driver installation is disabled for this node. Upgrade through the driver owner or enable gpu.gpu-operator.driver.enabled.")
        return
    if not driver:
        report.log("INFO", f"Node {name}: driver missing; Kompass GPU Operator will install {settings['version']}. Loaded-driver readiness is deferred.")
        return
    managed = False
    for pod in driver_pods:
        if pod.get("spec", {}).get("nodeName") != name or pod.get("status", {}).get("phase") != "Running":
            continue
        ds = daemonset_owner(pod, objects)
        if not ds or not owned_by_release(ds, objects, config):
            continue
        for container in pod["spec"].get("containers", []):
            if driver_container(container):
                status = next((s for s in pod.get("status", {}).get("containerStatuses", []) if s["name"] == container["name"]), {})
                tag = image_tag(container["image"])
                managed = managed or bool(status.get("state", {}).get("running") and re.match(r"^" + re.escape(driver) + r"(?:-|$)", tag))
    if managed and settings.get("upgradePolicy", {}).get("autoUpgrade", True) and labels.get("nvidia.com/gpu-driver-upgrade.skip") != "true":
        report.log("INFO", f"Node {name}: driver {driver} is managed by this release; GPU Operator will upgrade it to {settings['version']}. Loaded-driver readiness is deferred.")
    else:
        report.log("FAIL", f"Node {name}: loaded driver {driver} is too old and has no verified Kompass-managed upgrade path. Host-installed drivers are not upgraded by GPU Operator; upgrade the host driver to r615+ or transition driver ownership during node maintenance.")


def plugin_container(pod):
    labels = pod["metadata"].get("labels", {})
    containers = pod["spec"]["containers"]
    for container in containers:
        # NVIDIA also ships MPS and GPU feature discovery in the plugin image.
        command = container.get("command", []) + container.get("args", [])
        if any("mps-control-daemon" in arg or "gpu-feature-discovery" in arg for arg in [container["name"], *command]):
            continue
        image = container["image"].rsplit("/", 1)[-1].split("@")[0].split(":")[0]
        if (image in ("k8s-device-plugin", "oke-public-k8s-device-plugin", "nvidia-device-plugin") or
                container["name"] in ("nvidia-device-plugin", "nvidia-gpu-device-plugin") or
                any(arg.endswith("nvidia-device-plugin") for arg in command)):
            return container
        if len(containers) == 1 and (labels.get("k8s-app") == "nvidia-gpu-device-plugin" or
                                     labels.get("app") == "nvidia-device-plugin-daemonset"):
            return container


def cdi_strategy(container):
    # Command-line flags override environment variables in the NVIDIA plugin.
    strategy = next((e.get("value", "") for e in container.get("env", []) if e["name"] == "DEVICE_LIST_STRATEGY"), "")
    args = container.get("command", []) + container.get("args", [])
    strategy = argument(args, ("--device-list-strategy",), strategy, last=True)
    return bool({"cdi-annotations", "cdi-cri"}.intersection(strategy.split(",")))


def check_plugin(config, name, pods, index, listening, report):
    managed = installing(config, "NVIDIA Device Plugin")
    owners = {}
    containers = []
    for pod in pods:
        if pod.get("status", {}).get("phase") in ("Failed", "Succeeded"):
            continue
        container = plugin_container(pod)
        if not container:
            continue
        source = daemonset_owner(pod, index) or pod
        owners[source["metadata"]["uid"]] = source
        containers.append(container)

    if not owners:
        if listening:
            report.log("FAIL", f"Node {name}: active nvidia-gpu.sock with unknown owner. Check host services and custom GPU plugins before retrying.")
        elif not managed:
            report.log("FAIL", f"Node {name}: no external NVIDIA device plugin found. Install a CDI-compatible plugin before reuse.")
        return
    if len(owners) > 1:
        names = ", ".join(sorted(map(display, owners.values())))
        report.log("FAIL", f"Node {name}: multiple NVIDIA device plugins: {names}. Keep only one owner.")
        return
    source = next(iter(owners.values()))
    local = owned_by_release(source, index, config)
    if managed and not local:
        report.log("FAIL", f"Node {name}: external NVIDIA device plugin {display(source)}. Exclude this node from the existing plugin "
                   "or set gpu.gpu-operator.devicePlugin.enabled=false to reuse a CDI-compatible plugin. "
                   "See Device plugin ownership in docs/gpu-fractioning.md.")
    elif not managed:
        if local:
            report.log("FAIL", f"Node {name}: {display(source)} belongs to this release. Hand over ownership before disabling the plugin.")
        elif not listening or not all(cdi_strategy(c) for c in containers):
            report.log("FAIL", f"Node {name}: cannot verify external plugin {display(source)}. Require a listening nvidia-gpu.sock "
                       "and explicit DEVICE_LIST_STRATEGY=cdi-annotations or cdi-cri for GPU memory reset.")


def select_nodes(nodes, selector):
    if selector:
        return [n for n in nodes if all(n["metadata"].get("labels", {}).get(k) == v for k, v in selector.items())]
    return [n for n in nodes if n["metadata"].get("labels", {}).get("nvidia.com/gpu.present") == "true" or
            n["metadata"].get("labels", {}).get("feature.node.kubernetes.io/pci-10de.present") == "true" or
            any(float(count) > 0 for key, count in n.get("status", {}).get("capacity", {}).items()
                if key == "nvidia.com/gpu" or key.startswith("nvidia.com/mig-"))]


DCGM_MEMORY_PREFIX = "DCGM_FI_DEV_FB_"
DCGM_BYTE_FIELDS = {"USED": "USED_BYTES", "FREE": "FREE_BYTES", "TOTAL": "CAPACITY_BYTES", "RESERVED": "RESERVED_BYTES"}
DCGM_MEMORY_SAMPLE = re.compile(
    r"^" + DCGM_MEMORY_PREFIX + "(" + "|".join((*DCGM_BYTE_FIELDS, *DCGM_BYTE_FIELDS.values())) + r")\{(.*)\}\s+(\S+)"
)
METRIC_LABEL = re.compile(r'(?:^|,)\s*([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"\\])*)"')


def check_dcgm_capacity_metrics(text):
    """Check live samples per device, using the recommender's existing capacity contract."""
    devices = {}
    for line in text.splitlines():
        sample = DCGM_MEMORY_SAMPLE.match(line)
        if not sample:
            continue
        field, labels, value = sample.groups()
        labels = dict(METRIC_LABEL.findall(labels))
        uuid = labels.get("UUID")
        if not uuid:
            raise PreflightError(f"{DCGM_MEMORY_PREFIX}{field} sample has no UUID label; preserve DCGM device labels")
        # Keep MIG instances separate without attempting workload attribution here.
        device = (uuid, labels.get("GPU_I_ID", ""))
        devices.setdefault(device, {})[field] = value
    if not devices:
        raise PreflightError("no DCGM framebuffer samples with device UUIDs were exported")
    for (uuid, instance), fields in devices.items():
        identity = f"GPU {uuid}" + (f" instance {instance}" if instance else "")
        # FREE is a fallback only when RESERVED is absent. In particular, never
        # accept USED + FREE + RESERVED without TOTAL as a new capacity formula.
        names = {field: native if native in fields else field for field, native in DCGM_BYTE_FIELDS.items()}
        required = ("USED", "TOTAL", "RESERVED") if names["RESERVED"] in fields else ("USED", "FREE")
        missing = [DCGM_MEMORY_PREFIX + field for field in required if names[field] not in fields]
        if missing:
            raise PreflightError(f"{identity}: missing required metrics {', '.join(missing)}")
        values = {}
        for field in required:
            name = names[field]
            try:
                value = float(fields[name])
            except ValueError:
                value = math.nan
            if not math.isfinite(value) or value < 0:
                raise PreflightError(f"{identity}: {DCGM_MEMORY_PREFIX}{name} has no usable numeric sample")
            values[field] = value if name == field else value / (1 << 20)
        capacity = values["TOTAL"] - values["RESERVED"] if "RESERVED" in values else values["USED"] + values["FREE"]
        if capacity <= 0:
            raise PreflightError(f"{identity}: framebuffer metrics do not provide positive usable capacity")


def dcgm_service(config, namespace, api, index):
    discovery = config["dcgmDiscovery"]
    name = discovery["serviceName"]
    base = f"/api/v1/namespaces/{namespace}"
    service = api.request(f"{base}/services/{name}", missing_ok=True)
    if not service:
        raise PreflightError(f"DCGM Service {namespace}/{name} not found. Set gpu.metrics.dcgmServiceName to the exporter Service name.")
    ports = [p for p in service["spec"]["ports"] if p.get("protocol", "TCP") == "TCP"
             and re.fullmatch(discovery["portRegex"], p.get("name", ""))]
    if len(ports) != 1:
        raise PreflightError(f"DCGM Service {namespace}/{name} has {len(ports)} matching TCP ports. "
                             "Set gpu.metrics.dcgmServicePortName to the metrics port name.")
    if owned_by_release(service, index, config):
        raise PreflightError(f"DCGM Service {namespace}/{name} belongs to this release. Set gpu.metrics.dcgmServiceName to the external Service.")
    # Kubernetes resolves named targetPorts per subset, so different Pods can use different ports.
    endpoints = api.request(f"{base}/endpoints/{name}", missing_ok=True) or {}
    targets = {}
    for subset in endpoints.get("subsets", []):
        for port in subset.get("ports", []):
            if port.get("name", "") != ports[0].get("name", "") or port.get("protocol", "TCP") != "TCP":
                continue
            for address in subset.get("addresses", []):
                ref = address.get("targetRef", {})
                if ref.get("kind") == "Pod":
                    targets[ref["name"]] = port["port"]
    return service["spec"].get("selector", {}), ports[0].get("targetPort"), targets


def check_external_dcgm(config, index, nodes, exporters, api, report):
    if installing(config, "DCGM Exporter"):
        return  # The chart's collector contract is tested; its Pods may not exist yet.
    namespaces = {obj["metadata"]["namespace"] for obj in index.values()
                  if obj["kind"] in ("Deployment", "DaemonSet") and classify(obj) == "DCGM Exporter"
                  and not owned_by_release(obj, index, config)}
    if not namespaces:
        return  # check_components already reports a missing external controller.
    discovery = config["dcgmDiscovery"]
    if discovery["namespaces"]:
        namespaces.intersection_update(discovery["namespaces"])
        if not namespaces:
            report.log("FAIL", "External DCGM Exporter is outside the scrape scope. Check gpu.metrics.namespaces and gpu.metrics.dcgmServiceNamespace.")
            return
    selected = {node["metadata"]["name"] for node in nodes}
    found = set()
    for namespace in sorted(namespaces):
        selector, target_port, targets = dcgm_service(config, namespace, api, index)
        service = f"Service {namespace}/{discovery['serviceName']}"
        base = f"/api/v1/namespaces/{namespace}/pods"
        for pod in exporters:
            if pod["metadata"]["namespace"] != namespace or owned_by_release(pod, index, config):
                continue
            node_name = pod["spec"].get("nodeName")
            if node_name not in selected or pod["metadata"].get("deletionTimestamp"):
                continue
            # Running Pods can still be starting their metrics endpoint. Never wait for a rollout.
            conditions = pod.get("status", {}).get("conditions", [])
            if not any(c["type"] == "Ready" and c["status"] == "True" for c in conditions):
                continue
            found.add(node_name)
            identity = f"{display(pod)} on node {node_name}"
            name = pod["metadata"]["name"]
            labels = pod["metadata"].get("labels", {})
            if any(labels.get(k) != v for k, v in selector.items()):
                report.log("FAIL", f"{service} does not select {identity}. Check the Service selector.")
                continue
            port = targets.get(name)
            if not port:
                if not selector:
                    report.log("FAIL", f"{service} has no selector and no endpoint referencing {identity}.")
                elif isinstance(target_port, str) and not any(
                        p.get("name") == target_port for c in pod["spec"]["containers"] for p in c.get("ports", [])):
                    report.log("FAIL", f"{service} targetPort {target_port!r} is missing on {identity}.")
                else:
                    report.log("WARN", f"{service} has no Ready endpoint for {identity}. Check endpoint publication after rollout.")
                continue
            try:
                path = f"{base}/http:{name}:{port}/proxy{discovery['path']}"
                text = api.request(path, raw=True)
            except PreflightError as error:
                report.log("FAIL", f"Cannot verify DCGM capacity metrics from {identity}: {error}. Restore exporter endpoint access before reuse.")
                continue
            try:
                check_dcgm_capacity_metrics(text)
            except PreflightError as error:
                report.log("FAIL", f"{identity}: {error}. Update the external exporter's collector CSV through its Helm/GitOps owner, preserving existing fields. "
                           f"Export {DCGM_MEMORY_PREFIX}USED plus TOTAL and RESERVED, or USED plus FREE only when RESERVED is absent. "
                           f"For missing TOTAL, add '{DCGM_MEMORY_PREFIX}TOTAL, gauge, Total framebuffer memory (in MiB).' or export DCGM_FI_DEV_FB_CAPACITY_BYTES and reload the exporter. Kompass will not modify it.")
            else:
                report.log("PASS", f"{identity}: live DCGM metrics provide current GPU capacity.")
    for node_name in sorted(selected - found):
        report.log("WARN", f"Node {node_name}: no Ready external DCGM Exporter Pod. "
                   "Capacity metrics were not verified. Check the exporter after rollout.")


def inventory(api):
    objects = api.list("/apis/apps/v1/deployments") + api.list("/apis/apps/v1/daemonsets")
    for crd in api.list("/apis/apiextensions.k8s.io/v1/customresourcedefinitions"):
        spec = crd["spec"]
        if (spec["group"] == "nvidia.com" and spec["names"]["kind"] in ("ClusterPolicy", "GPUCluster", "NVIDIADriver") or
                spec["group"] == "kai.scheduler" and spec["names"]["kind"] in ("Config", "SchedulingShard") or
                spec["group"] == "gpu-fractioning.kai.scheduler" and spec["names"]["kind"] == "GpuFractioningConfig"):
            served = next(v["name"] for v in spec["versions"] if v.get("served") and v.get("storage"))
            objects.extend(api.list(f"/apis/{spec['group']}/{served}/{spec['names']['plural']}"))
    return objects


def probe_manifest(config, node, job_uid):
    command = ["python3", "-B", "-u", "/gpu-preflight/preflight.py", "--node"]
    if not select_nodes([node], config["validation"]["nodeSelector"]):
        command.append("--plugin-only")
    return {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {"generateName": "kompass-gpu-preflight-", "namespace": config["namespace"],
                     "labels": {"app.kubernetes.io/name": "kompass-gpu-preflight", "app.kubernetes.io/instance": config["releaseName"]},
                     "ownerReferences": [{"apiVersion": "batch/v1", "kind": "Job", "name": "kompass-validation", "uid": job_uid}]},
        "spec": {"nodeName": node["metadata"]["name"], "restartPolicy": "Never", "hostPID": True, "hostNetwork": True,
                 "dnsPolicy": "ClusterFirstWithHostNet", "automountServiceAccountToken": False,
                 "activeDeadlineSeconds": config["validation"]["nodeProbeTimeoutSeconds"],
                 "terminationGracePeriodSeconds": 5, "tolerations": [{"operator": "Exists"}],
                 "imagePullSecrets": config["imagePullSecrets"],
                 "containers": [{"name": "probe", "image": config["validation"]["image"],
                                 "imagePullPolicy": config["validation"]["imagePullPolicy"],
                                 "command": command,
                                 "env": [{"name": "GPU_NODE_RUNTIME", "value": node["status"]["nodeInfo"]["containerRuntimeVersion"]}],
                                 "securityContext": {"privileged": True, "runAsUser": 0, "readOnlyRootFilesystem": True},
                                 "resources": {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"cpu": "500m", "memory": "128Mi"}},
                                 "volumeMounts": [{"name": "host", "mountPath": "/host", "readOnly": True},
                                                  {"name": "checks", "mountPath": "/gpu-preflight", "readOnly": True}]}],
                 "volumes": [{"name": "host", "hostPath": {"path": "/", "type": "Directory"}},
                             {"name": "checks", "configMap": {"name": config["configMapName"]}}]},
    }


def run_probes(api, config, nodes, report):
    base = f"/api/v1/namespaces/{quote(config['namespace'], safe='')}/pods"
    pod = api.request(base + "/" + quote(os.environ["POD_NAME"], safe=""))
    job_uid = next(o["uid"] for o in pod["metadata"]["ownerReferences"] if o["kind"] == "Job")
    created, results = {}, {}
    try:
        for node in nodes:
            try:
                probe = api.request(base, "POST", probe_manifest(config, node, job_uid))
                created[probe["metadata"]["name"]] = (node["metadata"]["name"], probe["metadata"]["uid"])
            except PreflightError as error:
                report.log("FAIL", f"Node {node['metadata']['name']}: could not create diagnostic probe: {error}")
        pending = set(created)
        selector = "app.kubernetes.io/name=kompass-gpu-preflight,app.kubernetes.io/instance=" + config["releaseName"]
        deadline = time.monotonic() + config["validation"]["nodeProbeTimeoutSeconds"]
        while pending and time.monotonic() < deadline:
            probes = {pod["metadata"]["name"]: pod for pod in api.list(base, labelSelector=selector)}
            for name in sorted(pending):
                probe = probes.get(name)
                node_name, uid = created[name]
                if not probe or probe["metadata"]["uid"] != uid:
                    report.log("FAIL", f"Node {node_name}: probe {name} disappeared or was replaced. Retry validation.")
                    pending.remove(name)
                    if probe:
                        del created[name]  # Never clean up a replacement Pod.
                    continue
                phase = probe.get("status", {}).get("phase")
                if phase not in ("Succeeded", "Failed"):
                    continue
                pending.remove(name)
                logs = api.request(base + "/" + name + "/log?container=probe", raw=True)
                try:
                    result = json.loads(logs)
                    results[created[name][0]] = result
                    for error in result.get("errors", []):
                        report.log("FAIL", f"Node {created[name][0]}: {error}")
                    if phase == "Failed" and not result.get("errors"):
                        report.log("FAIL", f"Node {created[name][0]}: probe failed without a diagnostic")
                except ValueError:
                    report.log("FAIL", f"Node {created[name][0]}: probe did not return a valid diagnostic; inspect {name}")
            if pending:
                time.sleep(2)
        for name in sorted(pending):
            report.log("FAIL", f"Node {created[name][0]}: probe {name} timed out; check image pulls, Pod Security admission, and node availability")
    finally:
        # Delete only Pod names returned by our own create calls. GC via the hook Job is a fallback.
        for name in created:
            try:
                options = {"gracePeriodSeconds": 0, "preconditions": {"uid": created[name][1]}}
                api.request(base + "/" + name, "DELETE", options, missing_ok=True)
            except PreflightError as error:
                report.log("FAIL", f"Could not clean up temporary probe {name}: {error}")
    return results


def host_path(path, root="/host"):
    """Resolve absolute host symlinks inside the host mount, not the probe's root."""
    pending, parts, links = list(Path(path).parts[1:]), [], 0
    while pending:
        part = pending.pop(0)
        if part == "..":
            parts = parts[:-1]
            continue
        if part == ".":
            continue
        candidate = Path(root).joinpath(*parts, part)
        if candidate.is_symlink():
            links += 1
            if links > 40:
                raise PreflightError(f"Too many host symlinks resolving {path}")
            target = Path(os.readlink(candidate))
            if target.is_absolute():
                parts = []
            pending = list(target.parts[1:] if target.is_absolute() else target.parts) + pending
        else:
            parts.append(part)
    return Path(root).joinpath(*parts)


def runtime_process(runtime):
    command = "containerd" if runtime.startswith("containerd://") else "crio"
    for entry in Path("/host/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if (entry / "comm").read_text().strip() == command:
                args = (entry / "cmdline").read_bytes().decode().rstrip("\0").split("\0")
                return entry.name, args
        except FileNotFoundError:
            continue
    raise PreflightError(f"Cannot find the running {command} process on this node")


def argument(args, names, default, *, last=False):
    indices = range(len(args))
    for i in reversed(indices) if last else indices:
        arg = args[i]
        if arg in names and i + 1 < len(args):
            return args[i + 1]
        for name in names:
            if arg.startswith(name + "="):
                return arg.split("=", 1)[1]
    return default


def runtime_nri_settings(runtime):
    pid, args = runtime_process(runtime)
    if runtime.startswith("containerd://"):
        config_path = argument(args, ("--config", "-c"), "/etc/containerd/config.toml")
        # config dump expands imports and built-in defaults using the running runtime's binary.
        def enter_host():
            os.chroot("/host")
            os.chdir("/")
        dumped = subprocess.run([f"/proc/{pid}/exe", "--config", config_path, "config", "dump"],
                                preexec_fn=enter_host, capture_output=True, text=True, timeout=15, check=True)
        parsed = tomllib.loads(dumped.stdout)
        plugins = parsed.get("plugins", {})
        settings = plugins.get("io.containerd.nri.v1.nri", {})
        disabled = any(p in ("nri", "io.containerd.nri.v1.nri") for p in parsed.get("disabled_plugins", []))
        cri = plugins.get("io.containerd.cri.v1.runtime", plugins.get("io.containerd.grpc.v1.cri", {}))
        handler = cri.get("containerd", {}).get("runtimes", {}).get("nvidia", {})
        binary = handler.get("options", {}).get("BinaryName", "")
        return not disabled and not settings.get("disable", False), not settings.get("disable_connections", False), settings.get("socket_path", "/var/run/nri/nri.sock"), binary
    listen = argument(args, ("--listen", "-l"), "/var/run/crio/crio.sock")
    connection = http.client.HTTPConnection("localhost", timeout=15)
    connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.sock.settimeout(15)
    try:
        connection.sock.connect(str(host_path(listen)))
        connection.request("GET", "/config")
        response = connection.getresponse()
        if response.status != 200:
            raise PreflightError(f"CRI-O live configuration endpoint returned HTTP {response.status}")
        crio = tomllib.loads(response.read().decode()).get("crio", {})
        binary = setting(crio, "runtime.runtimes.nvidia.runtime_path", "")
        settings = crio.get("nri", {})
        return settings.get("enable_nri", False), not settings.get("nri_disable_connections", False), settings.get("nri_listen", "/var/run/nri/nri.sock"), binary
    finally:
        connection.close()


def node_probe(config, runtime, plugin_only=False):
    result = {"runtime": runtime, "driverVersion": None, "errors": []}
    try:
        # A stale socket file does not mean a plugin is serving this node.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(host_path("/var/lib/kubelet/device-plugins/nvidia-gpu.sock")))
        result["pluginListening"] = True
    except (FileNotFoundError, ConnectionRefusedError):
        result["pluginListening"] = False
    except (OSError, PreflightError) as error:
        result["errors"].append(f"Could not check NVIDIA device plugin socket: {error}")
    if plugin_only:
        return result
    try:
        devices = host_path("/sys/bus/pci/devices")
        has_gpu = any(host_path(f"/sys/bus/pci/devices/{device.name}/vendor").read_text().strip() == "0x10de" and
                      host_path(f"/sys/bus/pci/devices/{device.name}/class").read_text().strip().startswith("0x03")
                      for device in devices.iterdir())
        if not has_gpu:
            raise PreflightError("No NVIDIA GPU found in host PCI devices; check validator.gpu.nodeSelector")
    except (OSError, PreflightError) as error:
        result["errors"].append(f"Could not verify GPU hardware: {error}")
    try:
        enabled, external, path, binary = runtime_nri_settings(runtime)
        if not installing(config, "NVIDIA Container Toolkit"):
            executable = host_path(binary) if os.path.isabs(binary) else None
            if (executable is None or Path(binary).name not in ("nvidia-container-runtime", "nvidia-container-runtime.cdi")
                    or not executable.is_file() or not os.access(executable, os.X_OK)):
                result["errors"].append("GPU runtime handler nvidia requires an executable NVIDIA CDI-capable runtime "
                                        f"(configured path: {binary or '<unset>'}). Reconcile the NVIDIA toolkit on this node "
                                        "and verify its CRI runtime handler before retrying Kompass.")
        expected = config["nriSocketPath"]
        if not enabled or not external:
            raise PreflightError("NRI must be enabled and accept external plugins; configure the node's runtime and restart it")
        if host_path(path) != host_path(expected):
            raise PreflightError(f"Runtime NRI socket {path} differs from fractioningAgent.nriSocketPath={expected}; align the values file with the node configuration")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5)
            client.connect(str(host_path(path)))
        result["nriSocketPath"] = path
    except (OSError, ValueError, subprocess.SubprocessError, PreflightError) as error:
        result["errors"].append(f"GPU runtime check failed: {error}")
    try:
        text = host_path("/proc/driver/nvidia/version").read_text()
        match = re.search(r"\b(\d{3,}\.\d+\.\d+)\b", text)
        if not match:
            raise PreflightError("Cannot determine loaded NVIDIA driver version")
        result["driverVersion"] = match[1]
    except FileNotFoundError:
        pass  # Missing driver can be provisioned by the chart; the orchestrator checks that path.
    except (OSError, PreflightError) as error:
        result["errors"].append(f"Could not inspect loaded NVIDIA driver: {error}")
    return result


def plugin_nodes(config, all_nodes, selected, eligible):
    if not installing(config, "NVIDIA Device Plugin"):
        return eligible
    # The validation selector does not constrain NVIDIA Operator placement.
    targets = eligible.copy()
    if config["validation"]["nodeSelector"]:
        selected_names = {node["metadata"]["name"] for node in selected}
        for node in select_nodes(all_nodes, {}):
            name = node["metadata"]["name"]
            if name not in selected_names:
                targets[name] = node
    return {name: node for name, node in targets.items() if all(
        node["metadata"].get("labels", {}).get("nvidia.com/gpu.deploy." + operand) != "false"
        for operand in ("operands", "device-plugin"))}


def preflight(config, api, report):
    server_version = api.request("/version")["gitVersion"]
    if version(server_version) < (1, 28, 0):
        report.log("FAIL", f"Kubernetes {server_version} is unsupported; GPU support requires Kubernetes 1.28+")
    else:
        report.log("PASS", f"Kubernetes server {server_version} meets 1.28+")
    objects = inventory(api)
    index = check_components(config, objects, report)
    all_nodes = api.list("/api/v1/nodes")
    nodes = select_nodes(all_nodes, config["validation"]["nodeSelector"])
    if not installing(config, "NVIDIA Container Toolkit"):
        objects.extend(api.list("/apis/node.k8s.io/v1/runtimeclasses"))
    if not installing(config, "KAI Scheduler"):
        check_external_queue(config["kai"]["defaultQueue"], api, report)
    check_external_configuration(config, objects, nodes, report)
    if not nodes:
        report.log("FAIL", "No GPU nodes found. GPU driver and runtime validation require at least one GPU node. "
                   "Scale up the GPU pool and check validator.gpu.nodeSelector before installing or upgrading Kompass.")
        return
    if installing(config, "GPU fractioning"):
        for node in nodes:
            check_daemon_taints(node, config["gpu"]["gpu-fractioning"].get("daemonTolerations") or [],
                                "the planned fractiond and mpsd DaemonSets", "gpu.gpu-fractioning.daemonTolerations", report)
    # Check external metrics before probes can fail. Retain only the Pods needed
    # for the plugin and driver checks, without listing the same node twice.
    gpu_pods = {}
    if not installing(config, "DCGM Exporter"):
        exporters = []
        for node in nodes:
            name = node["metadata"]["name"]
            pods = api.list("/api/v1/pods", fieldSelector=f"spec.nodeName={name}")
            exporters.extend(pod for pod in pods if classify(pod) == "DCGM Exporter")
            gpu_pods[name] = [pod for pod in pods if plugin_container(pod) or any(
                driver_container(c) for c in pod["spec"]["containers"])]
        check_external_dcgm(config, index, nodes, exporters, api, report)

    eligible = {}
    for node in nodes:
        info = node["status"]["nodeInfo"]
        name, runtime = node["metadata"]["name"], info["containerRuntimeVersion"]
        try:
            if version(info["kubeletVersion"]) < (1, 28, 0):
                report.log("FAIL", f"Node {name}: kubelet {info['kubeletVersion']} requires 1.28+")
            if runtime.startswith("containerd://") and version(runtime.split("://", 1)[1]) >= (2, 0, 0) or runtime.startswith("cri-o://"):
                eligible[name] = node
                report.log("PASS", f"Node {name}: runtime {runtime}; checking NRI with a temporary node probe")
            else:
                report.log("FAIL", f"Node {name}: runtime {runtime} unsupported; use containerd 2.0+ or CRI-O with NRI support")
        except PreflightError as error:
            report.log("FAIL", f"Node {name}: {error}")
    targets = plugin_nodes(config, all_nodes, nodes, eligible)
    probes = eligible | targets
    results = run_probes(api, config, list(probes.values()), report) if probes else {}
    for name, result in results.items():
        pods = gpu_pods.get(name)
        if pods is None:
            pods = api.list("/api/v1/pods", fieldSelector=f"spec.nodeName={name}")
        if name in targets:
            check_plugin(config, name, pods, index, result.get("pluginListening"), report)
        if name in eligible:
            if result.get("nriSocketPath"):
                report.log("PASS", f"Node {name}: NRI is enabled and reachable at {result['nriSocketPath']}")
            check_driver(config, eligible[name], result, index, pods, report)


def revoke_probe_access(api, config, report):
    # Older Helm versions can leave probe access in place after a failed hook.
    base = "/apis/rbac.authorization.k8s.io/v1"
    name = config["probeBinding"]
    for path in (f"namespaces/{config['namespace']}/rolebindings/{name}", f"clusterrolebindings/{name}"):
        try:
            api.request(f"{base}/{path}", method="DELETE", missing_ok=True)
        except PreflightError as error:
            report.log("FAIL", f"Could not revoke GPU validator access: {error}")


def main():
    config = json.loads(Path("/gpu-preflight/settings.json").read_text())
    if "--node" in sys.argv:
        result = node_probe(config, os.environ["GPU_NODE_RUNTIME"], "--plugin-only" in sys.argv)
        print(json.dumps(result), flush=True)
        return bool(result["errors"])
    report = Report()
    # Interrupts unwind run_probes' finally block and clean up the Pods we created.
    def interrupted(signum, frame):
        raise PreflightError(f"GPU preflight interrupted by signal {signum}")
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    api = API(config["validation"]["apiTimeoutSeconds"])
    try:
        preflight(config, api, report)
    except KeyError as error:
        report.log("FAIL", f"GPU preflight received data missing required field {error}")
    except (PreflightError, ValueError, OSError) as error:
        report.log("FAIL", str(error))
    finally:
        revoke_probe_access(api, config, report)
    print(f"{'FAIL' if report.errors else 'PASS'}: GPU preflight finished with {len(report.errors)} error(s). This checks prerequisites and planned provisioning, not post-install readiness.", flush=True)
    return bool(report.errors)


if __name__ == "__main__":
    sys.exit(main())
