-- Device credentials and one-use pairings are stored only as SHA-256 digests.
CREATE TABLE device_pairings (
 code_hash text PRIMARY KEY CHECK (code_hash ~ '^[a-f0-9]{64}$'),
 owner_id uuid NOT NULL REFERENCES users(id),
 expires_at timestamptz NOT NULL,
 consumed_at timestamptz,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX device_pairings_owner ON device_pairings(owner_id,created_at);
CREATE TABLE device_pair_limits (
 bucket text PRIMARY KEY,
 attempts integer NOT NULL,
 reset_at timestamptz NOT NULL
);
CREATE TABLE devices (
 id uuid PRIMARY KEY,
 owner_id uuid NOT NULL REFERENCES users(id),
 name text NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
 platform text NOT NULL CHECK (platform IN ('windows','macos')),
 client_version text NOT NULL CHECK (length(client_version) BETWEEN 1 AND 40),
 token_hash text NOT NULL UNIQUE CHECK (token_hash ~ '^[a-f0-9]{64}$'),
 enabled boolean NOT NULL DEFAULT false,
 last_seen_at timestamptz,
 revoked_at timestamptz,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX devices_owner ON devices(owner_id,created_at);
CREATE TABLE device_tasks (
 id uuid PRIMARY KEY,
 device_id uuid NOT NULL REFERENCES devices(id),
 owner_id uuid NOT NULL REFERENCES users(id),
 request_id uuid NOT NULL,
 request_hash text NOT NULL CHECK (request_hash ~ '^[a-f0-9]{64}$'),
 action text NOT NULL,
 params jsonb NOT NULL,
 state text NOT NULL CHECK (state IN ('queued','received','awaiting_approval','running','unknown','succeeded','failed','cancelled','denied','interrupted')),
 result jsonb,
 error text,
 cancel_requested boolean NOT NULL DEFAULT false,
 expires_at timestamptz NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE(owner_id,request_id)
);
-- An uncertain result blocks a new operation until the client reconciles it.
CREATE UNIQUE INDEX device_tasks_one_active ON device_tasks(device_id)
 WHERE state IN ('queued','received','awaiting_approval','running','unknown');
CREATE INDEX device_tasks_owner_device ON device_tasks(owner_id,device_id,created_at DESC);
