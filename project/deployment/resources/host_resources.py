"""Tenant resource configuration; no usage sampling or arbitrary Docker options."""
import hashlib
import json
import os
from resource_contract import validate_limits, validate_update


def install(module):
    class ResourceController(module.Controller):
        def validate_request(self, request):
            if isinstance(request, dict) and request.get('op') in ('resource_list', 'resource_update'):
                expected = {'op'} if request['op'] == 'resource_list' else {'op', 'user_id', 'configuration'}
                if set(request) != expected:
                    module.fail('invalid_request', 'Invalid resource request')
                if request['op'] == 'resource_update':
                    module.canonical_uuid(request['user_id'])
                    try:
                        validate_update(request['configuration'])
                    except (ValueError, TypeError):
                        module.fail('invalid_request', 'Invalid resource limits')
                return request
            return super().validate_request(request)

        def resource_bounds(self):
            return {'maxCpuMillis': min(256, os.cpu_count() or 1) * 1000,
                    'maxMemoryMiB': min(1048576, os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE') // 1048576 // 128 * 128)}

        def resource_defaults(self):
            memory = self.config['memory']
            return {'cpuMillis': round(float(self.config['cpus']) * 1000),
                    'memoryMiB': int(memory[:-1]) * (1024 if memory[-1] == 'g' else 1)}

        def resource_view(self, rec):
            self.owned(rec, 'volume', allow_missing=True)
            obj = self.owned(rec, 'container', allow_missing=True)
            actual = None
            if obj:
                host = obj['HostConfig']
                actual = {'cpuMillis': round(host.get('NanoCpus', 0) / 1000000),
                          'memoryMiB': host.get('Memory', 0) // 1048576}
                # Zero means unlimited, not zero available resources.
            desired = rec.get('resource_limits') or actual or self.resource_defaults()
            state = ('running' if obj['State'].get('Running') else 'stopped') if obj else 'retained'
            snapshot = {'instance': rec['instance'], 'container': rec['container_id'], 'state': state,
                        'limits': desired, 'actual': actual}
            revision = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
            return {'ownerId': rec['user_id'], 'state': state, 'limits': desired, 'actual': actual,
                    'applied': actual == desired, 'revision': revision,
                    'editable': rec['state'] in ('ready', 'retained') and (obj is not None or rec['state'] == 'retained')}

        def dispatch(self, req):
            if req['op'] == 'resource_list':
                users = []
                for path in sorted(self.root.glob('*.json')):
                    rec = self.load(module.canonical_uuid(path.stem))
                    try:
                        users.append(self.resource_view(rec))
                    except module.ControlError:
                        users.append({'ownerId': rec['user_id'], 'state': 'unknown', 'error': 'RESOURCE_UNAVAILABLE'})
                return {'users': users, 'defaults': self.resource_defaults(), 'bounds': self.resource_bounds()}
            if req['op'] != 'resource_update':
                return super().dispatch(req)
            rec = self.load(req['user_id'])
            before = self.resource_view(rec)
            if not before['editable']:
                module.fail('resource_not_ready', 'Runtime requires recovery')
            config = req['configuration']
            if config['expectedRevision'] != before['revision']:
                module.fail('resource_conflict', 'Resource configuration changed')
            limits = validate_limits(config['limits'])
            bounds = self.resource_bounds()
            if limits['cpuMillis'] > bounds['maxCpuMillis'] or limits['memoryMiB'] > bounds['maxMemoryMiB']:
                module.fail('resource_capacity', 'Resource limit exceeds host capacity')
            # Journal the desired configuration before Docker. A timeout/failure is
            # visible as applied=false, and retain-data rebuild uses this same limit.
            rec['resource_limits'] = limits
            self.save(rec)
            if before['actual'] is not None:
                self.command(['container', 'update', '--cpus', str(limits['cpuMillis'] / 1000),
                              '--memory', str(limits['memoryMiB']) + 'm', '--memory-swap', str(limits['memoryMiB']) + 'm',
                              rec['container_id']])
            result = self.resource_view(rec)
            if result['actual'] is not None and not result['applied']:
                module.fail('resource_not_confirmed', 'Resource application not confirmed')
            return {'resource': result, 'before': before}

        def load(self, uid, optional=False):
            rec = super().load(uid, optional)
            if rec is not None and 'resource_limits' in rec:
                try:
                    validate_limits(rec['resource_limits'])
                except (ValueError, TypeError):
                    module.fail('unsafe_registry', 'Invalid resource metadata')
            return rec

    module.Controller = ResourceController
