"""Coalesced, owner-scoped invalidation notices; no resource data is queued."""
import asyncio
from contextlib import contextmanager


class Subscription:
    def __init__(self, owner, admin):
        self.owner, self.admin = str(owner), admin
        self.changed = asyncio.Event()
        self.pending = set()

    def take(self, admin):
        self.admin = admin
        self.changed.clear()
        result = [{'topic': topic, 'owner': owner} for topic, owner in sorted(
            self.pending, key=lambda item: (item[0], item[1] or ''))
            if owner == self.owner or admin or owner is None and topic == 'session']
        self.pending.clear()
        return result


class Changes:
    def __init__(self):
        self.listeners = set()

    @contextmanager
    def watch(self, owner, admin=False):
        subscription = Subscription(owner, admin)
        self.listeners.add(subscription)
        try:
            yield subscription
        finally:
            self.listeners.discard(subscription)

    def publish(self, topics, owner=None, *, everyone=False):
        owner = str(owner) if owner is not None else None
        for subscriber in self.listeners:
            if everyone or subscriber.admin or owner == subscriber.owner:
                subscriber.pending.update((topic, owner) for topic in topics)
                if len(subscriber.pending) > 128:
                    subscriber.pending = {('all', None)}
                subscriber.changed.set()


def publish(db, topics, owner=None, *, everyone=False):
    changes = getattr(db, 'changes', None)
    if changes:
        changes.publish(topics, owner, everyone=everyone)


def mutation(db, path, actor):
    """Called after successful browser mutations, outside their transaction."""
    import re
    owner = actor['id']
    codex = re.match(r'/api/codex/([^/]+)/', path)
    if codex:
        publish(db, {'chat'} if '/chat/' in path else {'runtime', 'operations', 'resources'}, codex[1])
    elif path.startswith('/api/admin/users') or path.startswith('/api/admin/groups'):
        publish(db, {'users', 'groups', 'resources', 'audit'})
        publish(db, {'session'}, everyone=True)
    elif path.startswith('/api/admin/codex-protocol'):
        publish(db, {'protocol', 'audit'})
    elif path.startswith('/api/models') or path == '/api/me/autollm/verify':
        publish(db, {'models', 'runtime'}, owner)
    elif path.startswith('/api/network') or path.startswith('/api/admin/network'):
        publish(db, {'network', 'devices', 'resources'}, owner)
    elif path.startswith('/api/admin/resources'):
        publish(db, {'resources', 'runtime'}, path.rsplit('/', 1)[-1])
    elif path.startswith('/api/operations'):
        publish(db, {'operations', 'runtime'}, owner)
