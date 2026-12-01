-- Only desired state and a deny-only protocol floor survive a reconnect.
-- A floor can never establish online support or confirm a revision.
ALTER TABLE devices ADD COLUMN permission_configured boolean NOT NULL DEFAULT false,
    ADD COLUMN permission_protocol_seen boolean NOT NULL DEFAULT false,
    ADD COLUMN permission_policy jsonb NOT NULL DEFAULT
    '{"noDeleteMove":true,"protect":false,"directories":[],"revision":1}'::jsonb;

-- Only negotiated tasks are marked for cancellation on manager crash recovery.
ALTER TABLE device_tasks ADD COLUMN permission_revision bigint;
