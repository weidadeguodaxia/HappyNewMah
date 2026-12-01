-- File bytes live on the configured persistent filesystem, never in PostgreSQL.
CREATE TABLE device_file_transfers (
 id uuid PRIMARY KEY,
 owner_id uuid NOT NULL REFERENCES users(id),
 device_id uuid NOT NULL REFERENCES devices(id),
 direction text NOT NULL CHECK (direction IN ('from_device','to_device')),
 name text NOT NULL CHECK (octet_length(name) BETWEEN 1 AND 512),
 size bigint NOT NULL CHECK (size BETWEEN 0 AND 2147483648),
 sha256 text NOT NULL CHECK (sha256 ~ '^[a-f0-9]{64}$'),
 confirmed_offset bigint NOT NULL DEFAULT 0 CHECK (confirmed_offset >= 0 AND confirmed_offset <= size),
 status text NOT NULL DEFAULT 'uploading' CHECK (status IN ('uploading','complete','failed','expired')),
 expires_at timestamptz NOT NULL DEFAULT now() + interval '24 hours',
 created_at timestamptz NOT NULL DEFAULT now(),
 completed_at timestamptz,
 updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX device_file_transfers_owner ON device_file_transfers(owner_id,created_at DESC);
CREATE INDEX device_file_transfers_expiry ON device_file_transfers(expires_at) WHERE status <> 'expired';
CREATE TABLE device_file_chunks (
 transfer_id uuid NOT NULL REFERENCES device_file_transfers(id) ON DELETE CASCADE,
 chunk_offset bigint NOT NULL CHECK (chunk_offset >= 0),
 size integer NOT NULL CHECK (size BETWEEN 1 AND 4194304),
 sha256 text NOT NULL CHECK (sha256 ~ '^[a-f0-9]{64}$'),
 PRIMARY KEY (transfer_id,chunk_offset)
);
CREATE TABLE device_file_tickets (
 token_hash text PRIMARY KEY CHECK (token_hash ~ '^[a-f0-9]{64}$'),
 transfer_id uuid NOT NULL REFERENCES device_file_transfers(id) ON DELETE CASCADE,
 operation text NOT NULL CHECK (operation IN ('upload','download')),
 expires_at timestamptz NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX device_file_tickets_expiry ON device_file_tickets(expires_at);
