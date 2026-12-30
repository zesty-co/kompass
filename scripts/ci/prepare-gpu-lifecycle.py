#!/usr/bin/env python3
"""Apply reviewed, hash-checked lifecycle adapters to pinned upstream archives.

Never edit downloaded templates without checking the upstream content. Re-running
is safe; dependency build can restore the originals before this step.
"""
import hashlib
import io
from pathlib import Path
import subprocess
import sys
import tarfile

from nvidia_operands import ensure_catalog

ADAPTERS = {
    'gpu-fractioning-v0.1.8.tgz': {
        'gpu-fractioning/templates/default-cr.yaml': ('56e36411260ef8bddf54c66089ef5ecdd9edba15a130b410467eaa7b5c45f312', 'fraction'),
    },
    'kai-scheduler-v0.19.0.tgz': {
        'kai-scheduler/templates/services/scalingpod-namespace.yaml': ('f4bbbcc9b88c818e866d708cc2e78c52ae1892076793b2caf20403b20f0c1fe0', 'scalingNamespace'),
        'kai-scheduler/templates/default-queue.yaml': ('e52e96293c33f326f83962fc7ebccc906bc5e68964ed3c1b3c22379fd624fe20', 'queues'),
        'kai-scheduler/templates/default-shard.yaml': ('4ddd7b32a12249779fca952fb439b4c174aa6dc73d01b75b0db3593cb7caacdd', 'shard'),
    },
    'gpu-operator-{operator_version}.tgz': {
        'gpu-operator/templates/clusterpolicy.yaml': ('c03280944972f10438c8971d56ba9dfd0af515713a3c00db861f4ef8db40b9f7', 'policy'),
        'gpu-operator/templates/cleanup_gpucluster.yaml': ('01845a97250cb971b92b3945b1b94c255eaccf14c450fb045325dd123ecf5da1', None),
    },
}
MARKER = '{{/* Kompass ownership-aware lifecycle adapter v1 */}}\n'


def adapted(source, helper):
    if helper == 'scalingNamespace':
        return (MARKER + '{{- include "kompass.gpu.scalingNamespace" . }}\n').encode()
    if helper is None:
        return (MARKER + '{{/* GPUCluster mode is rejected; never run name-only upstream cleanup. */}}\n').encode()
    # Queues must also be available when GPU is enabled during an upgrade.
    source = source.replace('and .Values.defaultQueue.createDefaultQueue .Release.IsInstall', '.Values.defaultQueue.createDefaultQueue')
    return (MARKER + '{{- define "kompass.gpu.manifest.' + helper + '" -}}\n' + source + '\n{{- end -}}\n').encode()


def prepare(chart):
    operator_version = subprocess.check_output(
        ['yq', '-e', '.dependencies[] | select(.name == "gpu-operator").version', chart / 'Chart.lock'],
        text=True).strip()
    staged = []
    for pattern, rules in ADAPTERS.items():
        archive = pattern.format(operator_version=operator_version)
        path = chart / 'charts' / archive
        with tarfile.open(path) as source:
            entries = [(m, source.extractfile(m).read() if m.isfile() else None) for m in source.getmembers()]
        found = set()
        for member, data in entries:
            if member.name not in rules:
                continue
            found.add(member.name)
            digest, helper = rules[member.name]
            if data.startswith(MARKER.encode()):
                # Verify the wrapped original too; don't trust a marker alone.
                if helper in (None, 'scalingNamespace'):
                    if data != adapted('', helper):
                        raise RuntimeError('Modified adapter: ' + member.name)
                else:
                    prefix = (MARKER + '{{- define "kompass.gpu.manifest.' + helper + '" -}}\n').encode()
                    original = data.removeprefix(prefix).removesuffix(b'\n{{- end -}}\n')
                    if helper == 'queues':
                        original = original.replace(b'if .Values.defaultQueue.createDefaultQueue', b'if and .Values.defaultQueue.createDefaultQueue .Release.IsInstall')
                    if hashlib.sha256(original).hexdigest() != digest:
                        raise RuntimeError('Modified adapter: ' + member.name)
                continue
            if hashlib.sha256(data).hexdigest() != digest:
                raise RuntimeError('Upstream lifecycle template changed; review required: ' + member.name)
        if found != set(rules):
            raise RuntimeError('Missing upstream lifecycle templates in ' + archive)
        staged.append((path, entries, rules))
    # Never fetch new assets until the upstream templates pass review.
    ensure_catalog(chart, operator_version)
    for path, entries, rules in staged:
        temporary = path.with_suffix('.tmp')
        with tarfile.open(temporary, 'w:gz') as output:
            for member, data in entries:
                if member.name in rules and not data.startswith(MARKER.encode()):
                    data = adapted(data.decode(), rules[member.name][1])
                    member.size = len(data)
                output.addfile(member, io.BytesIO(data) if data is not None else None)
        temporary.replace(path)


if __name__ == '__main__':
    prepare(Path(sys.argv[1]))
