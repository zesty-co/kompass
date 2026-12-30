#!/usr/bin/env python3
"""Create and remove only GPU configuration belonging to this installation.

The inventory UID is an installation identity, stamped in the atomic CREATE of
configuration objects. Names/labels alone never authorize adoption or deletion.
CRDs and existing namespaces are shared infrastructure and are never claimed.
"""
import copy
import json
import os
from pathlib import Path
import ssl
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

TOKEN = 'kompass.zesty.co/gpu-installation'
MANAGER = 'kompass.zesty.co/gpu-lifecycle'
RELEASE = 'meta.helm.sh/release-name'
NAMESPACE = 'meta.helm.sh/release-namespace'
ROOTS = {
    'GpuFractioningConfig': ('gpu-fractioning.kai.scheduler/v1alpha1', 'gpufractioningconfigs', 'fraction'),
    'Config': ('kai.scheduler/v1', 'configs', 'kai'),
    'SchedulingShard': ('kai.scheduler/v1', 'schedulingshards', 'kai'),
    'Queue': ('scheduling.run.ai/v2', 'queues', 'kai'),
    'ClusterPolicy': ('nvidia.com/v1', 'clusterpolicies', 'operator'),
    'GPUCluster': ('nvidia.com/v1alpha1', 'gpuclusters', 'operator'),
    'NVIDIADriver': ('nvidia.com/v1alpha1', 'nvidiadrivers', 'operator'),
}


class Error(RuntimeError):
    pass


def prefix(version):
    return '/api/v1' if version == 'v1' else '/apis/' + version


def root_path(obj):
    version, plural, _ = ROOTS[obj['kind']]
    if obj['apiVersion'] != version:
        raise Error('Unexpected configuration API version')
    return prefix(version) + '/' + plural + '/' + obj['metadata']['name']


def reference(obj, path):
    return {'path': path, 'uid': obj['metadata']['uid'], 'kind': obj['kind'], 'name': obj['metadata']['name'],
            'resourceVersion': obj['metadata'].get('resourceVersion'),
            'created': obj['metadata'].get('creationTimestamp')}


class API:
    def __init__(self):
        root = Path('/var/run/secrets/kubernetes.io/serviceaccount')
        self.token = root / 'token'
        self.ssl = ssl.create_default_context(cafile=str(root / 'ca.crt'))
        host = os.environ['KUBERNETES_SERVICE_HOST']
        if ':' in host:
            host = '[' + host + ']'
        self.base = 'https://' + host + ':' + os.environ.get('KUBERNETES_SERVICE_PORT_HTTPS', '443')

    def request(self, path, method='GET', body=None, missing=False, metadata=False):
        headers = {'Authorization': 'Bearer ' + self.token.read_text().strip()}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        if metadata:
            kind = 'PartialObjectMetadataList' if '?' in path else 'PartialObjectMetadata'
            headers['Accept'] = f'application/json;as={kind};g=meta.k8s.io;v=v1'
        request = Request(self.base + path, method=method, headers=headers,
                          data=None if body is None else json.dumps(body).encode())
        try:
            with urlopen(request, context=self.ssl, timeout=20) as response:
                return json.load(response)
        except HTTPError as error:
            if error.code == 404 and missing:
                return None
            raise Error(f'{method} {path}: HTTP {error.code}') from error

    def list(self, path, missing=False, metadata=False, selector=None):
        # Stream pages, particularly the active-consumer scan on uninstall.
        params = {'limit': 500}
        if selector:
            params['labelSelector'] = selector
        while True:
            page = self.request(path + '?' + urlencode(params), missing=missing, metadata=metadata)
            if page is None:
                return
            yield from page.get('items') or []
            params['continue'] = page.get('metadata', {}).get('continue', '')
            if not params['continue']:
                return

    def delete(self, ref):
        preconditions = {'uid': ref['uid']}
        if ref.get('resourceVersion'):
            preconditions['resourceVersion'] = ref['resourceVersion']
        self.request(ref['path'], 'DELETE', {'apiVersion': 'v1', 'kind': 'DeleteOptions',
                     'propagationPolicy': 'Foreground', 'preconditions': preconditions}, missing=True)


class Lifecycle:
    def __init__(self, api, config):
        self.api, self.config = api, config
        self.inventory_path = '/api/v1/namespaces/' + config['namespace'] + '/configmaps/' + config['inventoryName']
        self.inventory = None
        self.state = {'version': 1, 'roots': [], 'children': [], 'components': {}}
        self.deadline = time.monotonic() + config['timeout'] - 10

    def owned(self, obj):
        a = obj['metadata'].get('annotations', {})
        return (self.inventory is not None and a.get(TOKEN) == self.inventory['metadata']['uid'] and
                a.get(RELEASE) == self.config['release'] and a.get(NAMESPACE) == self.config['namespace'])

    def install_marker(self):
        path = self.inventory_path.rsplit('/', 1)[0] + '/' + self.config['preflightName']
        marker = self.api.request(path, missing=True)
        if marker and marker['metadata'].get('annotations', {}).get('kompass.zesty.co/installing') == self.config['release']:
            return reference(marker, path)

    def run(self, mode):
        self.load()
        if mode in ('cleanup', 'verify') and self.inventory is None:
            marker = self.install_marker()
            if not marker:
                raise Error('GPU ownership inventory is missing; refusing to guess ownership. Recover inventory before uninstall.')
            if mode == 'verify':
                self.api.delete(marker)
            print('Initial GPU preflight did not finish. No managed GPU inventory to clean up.', flush=True)
            return
        getattr(self, mode)()
        if mode == 'preflight':
            marker = self.install_marker()
            if marker:
                self.api.delete(marker)

    def load(self, create=False):
        self.inventory = self.api.request(self.inventory_path, missing=True)
        if self.inventory is None:
            if not create:
                return
            obj = {'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {
                'name': self.config['inventoryName'], 'namespace': self.config['namespace'],
                'annotations': {MANAGER: 'inventory-v1', RELEASE: self.config['release'], NAMESPACE: self.config['namespace']}},
                'data': {'inventory.json': json.dumps(self.state)}}
            self.inventory = self.api.request(self.inventory_path.rsplit('/', 1)[0], 'POST', obj)
        a = self.inventory['metadata'].get('annotations', {})
        if a.get(MANAGER) != 'inventory-v1' or a.get(RELEASE) != self.config['release'] or a.get(NAMESPACE) != self.config['namespace']:
            raise Error('Inventory belongs to another installation')
        self.state = json.loads(self.inventory['data']['inventory.json'])
        if self.state.get('version') != 1:
            raise Error('Unsupported inventory version')

    def save(self):
        data = json.dumps(self.state, separators=(',', ':'))
        if len(data.encode()) > 1024 * 1024:
            raise Error('GPU cleanup state exceeds the ConfigMap size limit. No further deletions will be attempted.')
        self.inventory['data']['inventory.json'] = data
        self.inventory = self.api.request(self.inventory_path, 'PUT', self.inventory)

    def validate(self, obj, ref=None):
        if not self.owned(obj):
            raise Error('Foreign/unproven ownership: ' + obj['kind'] + '/' + obj['metadata']['name'])
        if ref and ref['uid'] != obj['metadata']['uid']:
            raise Error('Resource UID changed: ' + ref['path'])
        if obj['metadata'].get('deletionTimestamp'):
            raise Error('Resource is still terminating: ' + obj['metadata']['name'])

    def lease_objects(self):
        base = '/apis/coordination.k8s.io/v1/namespaces/' + self.config['namespace'] + '/leases/'
        for name in self.config['leases']:
            obj = self.api.request(base + name, missing=True)
            if obj:
                yield obj, base + name

    def targets(self):
        """Read only metadata for names reconciled by the pinned controllers."""
        # Operator mode already needs this list to find versioned drivers.
        # Without the operator we only have named DaemonSet GET permissions.
        daemonsets = '/apis/apps/v1/namespaces/' + self.config['namespace'] + '/daemonsets'
        managed = self.config['components'].get('operator')
        fixed = {}
        for group in self.config['operands']:
            base = prefix(group['api'])
            if not group.get('cluster'):
                base += '/namespaces/' + group.get('namespace', self.config['namespace'])
            for resource in group['resources']:
                collection = base + '/' + resource
                if managed and collection == daemonsets:
                    fixed.update(dict.fromkeys(group['names'], group))
                    continue
                for name in group['names']:
                    path = collection + '/' + name
                    obj = self.api.request(path, missing=True, metadata=True)
                    if obj:
                        yield obj, path, group
        if managed:
            for obj in self.api.list(daemonsets, metadata=True):
                name = obj['metadata']['name']
                group = fixed.get(name)
                if name.startswith(('nvidia-driver-daemonset-', 'nvidia-vgpu-manager-daemonset-')):
                    group = {'owner': 'ClusterPolicy'}
                if group:
                    yield obj, daemonsets + '/' + name, group

    def foreign_release(self, meta):
        a = meta.get('annotations', {})
        return (a.get(RELEASE, self.config['release']) != self.config['release'] or
                a.get(NAMESPACE, self.config['namespace']) != self.config['namespace'])

    def helm_managed(self, meta, group):
        a = meta.get('annotations', {})
        return (group.get('helmManaged') and meta.get('labels', {}).get('app.kubernetes.io/managed-by') == 'Helm'
                and a.get(RELEASE) == self.config['release'] and a.get(NAMESPACE) == self.config['namespace'])

    def check_target(self, obj, path, group, roots):
        meta = obj['metadata']
        refs = meta.get('ownerReferences', [])
        if self.foreign_release(meta) or meta.get('deletionTimestamp'):
            raise Error('Foreign or terminating GPU dependency: ' + path)
        # KAI's chart itself creates the reservation SA before post-install.
        # The binder can then attach its Config reference to the same object.
        helm_managed = self.helm_managed(meta, group)
        if self.inventory is not None and helm_managed and not refs:
            return
        root = roots.get(group['owner'])
        if (not root or len(refs) != 1 or not refs[0].get('controller') or
                refs[0]['uid'] != root['uid'] or (not helm_managed and self.predates(meta, root))):
            raise Error(f"Existing resource conflicts with managed {group['owner']}: {path}. "
                        "Resolve the conflict or use the external component.")

    @staticmethod
    def predates(meta, parent):
        return (parent.get('created') and meta.get('creationTimestamp') and
                meta['creationTimestamp'] < parent['created'])

    def preflight(self):
        for component, enabled in self.state['components'].items():
            if enabled and not self.config['components'].get(component):
                raise Error('Uninstall GPU resources before disabling component: ' + component)
        ns = self.state.get('reservationNamespace')
        if ns and ns != self.config.get('reservationNamespace'):
            raise Error('Uninstall managed KAI before changing the reservation namespace')
        known = {r['path']: r for r in self.state['roots']}
        live = {}
        for desired in self.config['desired']:
            path = root_path(desired)
            obj = self.api.request(path, missing=True)
            if obj:
                self.validate(obj, known.get(path))
                live[desired['kind']] = reference(obj, path)
        # Singleton operators also reconcile other configurations in the cluster.
        for kind, (version, plural, component) in ROOTS.items():
            if kind == 'Queue' or not self.config['components'].get(component):
                continue
            for obj in self.api.list(prefix(version) + '/' + plural, missing=True):
                obj['kind'], obj['apiVersion'] = kind, version
                self.validate(obj, known.get(root_path(obj)))
        if self.config['components'].get('operator'):
            for obj in self.api.list('/apis/node.k8s.io/v1/runtimeclasses', metadata=True,
                                     selector='nvidia.com/kata-runtime-class=true'):
                raise Error('Managed GPU Operator would delete Kata RuntimeClass: ' + obj['metadata']['name'])
        for obj, path, group in self.targets():
            self.check_target(obj, path, group, live)
        # Record only the fixed leader leases before Helm starts controllers.
        # A failed collision check must leave no installation identity behind.
        if self.inventory is None:
            self.load(create=True)
        baseline = self.state.setdefault('leaseBaseline', {})
        if any(name not in baseline for name in self.config['leases']):
            existing = {o['metadata']['name']: o['metadata']['uid'] for o, _ in self.lease_objects()}
            for name in self.config['leases']:
                baseline.setdefault(name, existing.get(name))
            self.save()

    def remember(self, obj, path):
        ref = reference(obj, path)
        self.state['roots'] = [r for r in self.state['roots'] if r['path'] != path] + [ref]
        self.save()

    def reconcile(self):
        self.preflight()
        self.state['components'] = dict(self.config['components'])
        self.save()
        for desired in self.config['desired']:
            desired = copy.deepcopy(desired)
            if desired['kind'] == 'Config':
                # KAI reservation Pods lack ownerReferences. Give them an
                # installation-specific identity through the supported setting.
                reservation = desired['spec']['binder']['resourceReservation']
                reservation['appLabel'] = self.reservation_label()
                self.state['reservationNamespace'] = reservation['namespace']
                self.save()
            meta = desired['metadata']
            annotations = meta.setdefault('annotations', {})
            for key in list(annotations):
                if key.startswith(('helm.sh/', 'argocd.argoproj.io/')):
                    del annotations[key]
            annotations.update({TOKEN: self.inventory['metadata']['uid'], RELEASE: self.config['release'], NAMESPACE: self.config['namespace']})
            path = root_path(desired)
            obj = self.api.request(path, missing=True)
            if obj:
                self.validate(obj, next((r for r in self.state['roots'] if r['path'] == path), None))
                if obj.get('spec') != desired.get('spec'):
                    obj['spec'] = desired['spec']
                    # PUT carries resourceVersion; concurrent edits fail safely.
                    obj = self.api.request(path, 'PUT', obj)
            else:
                obj = self.api.request(path.rsplit('/', 1)[0], 'POST', desired)
            self.remember(obj, path)
        print('GPU configuration reconciled; ownership inventory recorded.', flush=True)

    def roots(self):
        result = []
        by_path = {r['path']: r for r in self.state['roots']}
        # Recover atomic CREATEs that succeeded just before a Job crash. Also
        # reject other configs which depend on controllers about to be removed.
        for kind, (version, plural, component) in ROOTS.items():
            if not self.state['components'].get(component) and not self.config['components'].get(component):
                continue
            path = prefix(version) + '/' + plural
            for obj in self.api.list(path, missing=True):
                obj['kind'], obj['apiVersion'] = kind, version
                if kind == 'Queue' and not self.owned(obj) and path + '/' + obj['metadata']['name'] not in by_path:
                    continue
                self.validate_ownership_for_delete(obj, by_path.get(path + '/' + obj['metadata']['name']))
                ref = reference(obj, path + '/' + obj['metadata']['name'])
                if kind == 'Queue':
                    ref['parent'] = obj.get('spec', {}).get('parentQueue')
                result.append(ref)
        return result

    def validate_ownership_for_delete(self, obj, ref=None):
        # Terminating owned objects are expected when retrying an uninstall.
        if not self.owned(obj) or (ref and obj['metadata']['uid'] != ref['uid']):
            raise Error('Foreign or replaced GPU configuration: ' + obj['kind'] + '/' + obj['metadata']['name'])

    def operand_objects(self):
        objects = []
        for obj, path, group in self.targets():
            objects.append((obj, path, self.helm_managed(obj['metadata'], group)))
        ns = self.config['namespace']
        for version, plural in [('apps/v1', 'replicasets'), ('apps/v1', 'controllerrevisions'), ('v1', 'pods')]:
            path = prefix(version) + '/namespaces/' + ns + '/' + plural
            for obj in self.api.list(path, metadata=True):
                objects.append((obj, path + '/' + obj['metadata']['name'], False))
        return objects

    def descendants(self, roots):
        objects = self.operand_objects()
        owned = {r['uid'] for r in roots} | {r['uid'] for r in self.state['children']} | set(self.state.get('ownerUIDs', []))
        children = {r['uid']: r for r in self.state['children']}
        parents = {r['uid']: r for r in self.state['roots'] + roots + self.state['children']}
        ns = self.state.get('reservationNamespace')
        if ns:
            path = '/api/v1/namespaces/' + ns + '/pods'
            for obj in self.api.list(path, metadata=True):
                if self.is_reservation(obj):
                    ref = reference(obj, path + '/' + obj['metadata']['name'])
                    ref['reservation'] = True
                    children[ref['uid']] = ref
                    owned.add(ref['uid'])
        changed = True
        while changed:
            changed = False
            for obj, path, _ in objects:
                m = obj['metadata']
                if m['uid'] in owned:
                    continue
                refs = m.get('ownerReferences', [])
                if any(r['uid'] in owned for r in refs):
                    owned.add(m['uid'])
                    children[m['uid']] = parents[m['uid']] = reference(obj, path)
                    changed = True
        for obj, path, helm_managed in objects:
            m = obj['metadata']
            if m['uid'] not in children:
                continue
            if self.foreign_release(m):
                raise Error('Dependent claims another release: ' + path)
            for owner in m.get('ownerReferences', []):
                if owner['uid'] not in owned:
                    raise Error('Shared dependent has another owner: ' + path)
                if not helm_managed and self.predates(m, parents.get(owner['uid'], {})):
                    raise Error('Controller adopted a pre-existing resource; refusing cascading deletion: ' + path)
        return list(children.values())

    def reservation_label(self):
        return 'kompass-gpu-' + self.inventory['metadata']['uid']

    def capture_leases(self):
        """Track only new leader leases held by release-owned controller Pods."""
        ns = self.config['namespace']
        deployments = self.api.list('/apis/apps/v1/namespaces/' + ns + '/deployments')
        owned = set()
        for deployment in deployments:
            a = deployment['metadata'].get('annotations', {})
            images = [c['image'] for c in deployment['spec']['template']['spec']['containers']]
            if (a.get(RELEASE) == self.config['release'] and a.get(NAMESPACE) == ns and
                    any('gpu-fractioning/operator' in i or 'kai-scheduler/operator' in i or 'gpu-operator' in i for i in images)):
                owned.add(deployment['metadata']['uid'])
        for rs in self.api.list('/apis/apps/v1/namespaces/' + ns + '/replicasets', metadata=True):
            if any(r['uid'] in owned for r in rs['metadata'].get('ownerReferences', [])):
                owned.add(rs['metadata']['uid'])
        pods = {p['metadata']['name'] for p in self.api.list('/api/v1/namespaces/' + ns + '/pods', metadata=True)
                if any(r['uid'] in owned for r in p['metadata'].get('ownerReferences', []))}
        refs = {r['uid']: r for r in self.state.get('leases', [])}
        baseline = self.state.get('leaseBaseline', {})
        for lease, path in self.lease_objects():
            uid = lease['metadata']['uid']
            # If preflight stopped before recording this lease, preserve it.
            if uid == baseline.get(lease['metadata']['name'], uid):
                continue
            holder = lease.get('spec', {}).get('holderIdentity', '')
            if any(holder == p or holder.startswith(p + '_') for p in pods):
                lease['kind'] = 'Lease'
                refs[uid] = reference(lease, path)
                refs[uid]['holderIdentity'] = holder
        self.state['leases'] = list(refs.values())

    def is_reservation(self, obj):
        meta = obj['metadata']
        return (self.state.get('reservationNamespace') and meta.get('namespace') == self.state['reservationNamespace'] and
                meta.get('labels', {}).get('app') == self.reservation_label())

    def check_consumers(self, roots, children):
        owned = {r['uid'] for r in roots + children}
        queues = {r['name'] for r in roots if r['kind'] == 'Queue'}
        components = self.state['components']
        for pod in self.api.list('/api/v1/pods'):
            if pod['metadata']['uid'] in owned or pod.get('status', {}).get('phase') in ('Succeeded', 'Failed'):
                continue
            spec, meta = pod['spec'], pod['metadata']
            gpu = any(any(k.startswith('nvidia.com/') and str(v) != '0' for k, v in c.get('resources', {}).get(which, {}).items())
                      for c in spec.get('containers', []) + spec.get('initContainers', []) for which in ('requests', 'limits'))
            labels = meta.get('labels', {})
            annotations = meta.get('annotations', {})
            fraction = (annotations.get('received-resource-type') == 'Fraction' or
                        any('gpu-fraction' in k or k.startswith('nvidia.com/container.') for k in annotations))
            if ((components.get('operator') and gpu) or (components.get('fraction') and (gpu or fraction)) or
                (components.get('kai') and (spec.get('schedulerName') == 'kai-scheduler' or labels.get('kai.scheduler/queue') in queues))):
                raise Error('Active GPU consumer; scale down or migrate before uninstall: ' + meta['namespace'] + '/' + meta['name'])
        if not queues:
            return
        # A user queue can refer to our default parent without owning it.
        for queue in self.api.list('/apis/scheduling.run.ai/v2/queues', missing=True):
            if queue['metadata']['uid'] not in owned and queue.get('spec', {}).get('parentQueue') in queues:
                raise Error('External queue depends on a Kompass queue: ' + queue['metadata']['name'])

    def wait_gone(self, refs, children=False):
        while refs:
            pending = []
            for ref in refs:
                obj = self.api.request(ref['path'], missing=True, metadata=True)
                if obj:
                    if obj['metadata']['uid'] != ref['uid']:
                        known = set(self.state.get('ownerUIDs', []))
                        owners = obj['metadata'].get('ownerReferences', [])
                        # Controllers can recreate a dependent while their root
                        # is being deleted. Kubernetes will GC it as well. Only
                        # follow a replacement with the same proven owner graph.
                        if (not children or not owners or any(r['uid'] not in known for r in owners) or
                                self.foreign_release(obj['metadata'])):
                            raise Error('Replacement appeared during cleanup: ' + ref['path'])
                        replacement = reference(obj, ref['path'])
                        self.state['children'] = [replacement if r['uid'] == ref['uid'] else r for r in self.state['children']]
                        self.state['ownerUIDs'] = sorted(known | {replacement['uid']})
                        self.save()
                        ref = replacement
                    pending.append(ref)
            refs = pending
            if refs:
                if time.monotonic() >= self.deadline:
                    raise Error('Cleanup timed out; controllers must remain running. Pending: ' + ', '.join(r['path'] for r in refs))
                time.sleep(2)

    def wait_for_pods(self):
        owners = set(self.state['ownerUIDs'])
        namespaces = {self.config['namespace']}
        if self.state.get('reservationNamespace'):
            namespaces.add(self.state['reservationNamespace'])
        while True:
            pending = None
            for ns in namespaces:
                for obj in self.api.list('/api/v1/namespaces/' + ns + '/pods', metadata=True):
                    meta = obj['metadata']
                    if self.is_reservation(obj) or any(r['uid'] in owners for r in meta.get('ownerReferences', [])):
                        pending = ns + '/' + meta['name']
                        break
            if not pending:
                return
            if time.monotonic() >= self.deadline:
                raise Error('Cleanup timed out waiting for GPU Pod: ' + pending)
            time.sleep(2)

    def cleanup(self):
        self.state['components'] = {k: self.state['components'].get(k, False) or v for k, v in self.config['components'].items()}
        roots = self.roots()
        children = self.descendants(roots)
        self.check_consumers(roots, children)
        self.capture_leases()
        # Pod count scales with node count. Keep their controllers' UIDs and
        # rediscover Pods by owner (or reservation identity) on each retry.
        persistent = [r for r in children if '/pods/' not in r['path']]
        known = set(self.state.get('ownerUIDs', []))
        self.state['ownerUIDs'] = sorted(known | {r['uid'] for r in self.state['roots'] + roots + persistent})
        self.state['roots'], self.state['children'] = roots, persistent
        self.save()
        # Queues/shards require KAI admission to remain alive until deleted.
        order = {'GpuFractioningConfig': 0, 'Queue': 1, 'SchedulingShard': 2, 'Config': 3, 'GPUCluster': 4, 'NVIDIADriver': 5, 'ClusterPolicy': 6}
        # Child queues before parents; all refs are already fully validated.
        parents = {r['name']: r.get('parent') for r in roots if r['kind'] == 'Queue'}
        def depth(ref):
            name, seen = ref['name'], set()
            while parents.get(name):
                if name in seen:
                    raise Error('Queue parent cycle: ' + name)
                seen.add(name)
                name = parents[name]
            return len(seen)
        roots.sort(key=lambda r: (order[r['kind']], -depth(r) if r['kind'] == 'Queue' else 0))
        for ref in children:
            if not ref.get('reservation'):
                continue
            obj = self.api.request(ref['path'], missing=True)
            if obj:
                if obj['metadata']['uid'] != ref['uid'] or not self.is_reservation(obj):
                    raise Error('Reservation identity changed: ' + ref['path'])
                self.api.delete(reference(obj, ref['path']))
                self.wait_gone([ref])
        for ref in roots:
            print('Deleting owned ' + ref['path'], flush=True)
            obj = self.api.request(ref['path'], missing=True)
            if obj:
                self.validate_ownership_for_delete(obj, ref)
                self.api.delete(reference(obj, ref['path']))
            self.wait_gone([ref])
        self.wait_gone(persistent, children=True)
        self.wait_for_pods()
        print('GPU configuration and generated operands removed; Helm may remove controllers.', flush=True)

    def verify(self):
        self.wait_gone(self.state['roots'])
        self.wait_gone(self.state['children'], children=True)
        for ref in self.state.get('leases', []):
            lease = self.api.request(ref['path'], missing=True)
            if lease:
                if lease['metadata']['uid'] != ref['uid'] or lease.get('spec', {}).get('holderIdentity', '') != ref['holderIdentity']:
                    raise Error('Leader lease was replaced; preserving it: ' + ref['path'])
                self.api.delete(reference(lease, ref['path']))
        self.api.delete(reference(self.inventory, self.inventory_path))
        print('Verified GPU uninstall. Shared CRDs and namespaces retained.', flush=True)


def main():
    config = json.loads(Path('/code/config.json').read_text())
    mode = sys.argv[1]
    lifecycle = Lifecycle(API(), config)
    lifecycle.run(mode)


if __name__ == '__main__':
    try:
        main()
    except (Error, OSError, ValueError) as error:
        print('ERROR: ' + str(error), file=sys.stderr, flush=True)
        sys.exit(1)
