-- Platform read model only. Codex remains the execution/source of truth.
CREATE TABLE chat_read_owners (
 owner_id uuid PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
 epoch bigint NOT NULL DEFAULT 0, catalog_at timestamptz
);
CREATE TABLE chat_read_projects (
 owner_id uuid REFERENCES chat_read_owners ON DELETE CASCADE, id uuid NOT NULL,
 data jsonb NOT NULL, list_order integer NOT NULL, PRIMARY KEY(owner_id,id)
);
CREATE TABLE chat_read_sessions (
 owner_id uuid REFERENCES chat_read_owners ON DELETE CASCADE, id uuid NOT NULL, alias uuid,
 data jsonb NOT NULL, deleted boolean NOT NULL DEFAULT false,
 version bigint NOT NULL DEFAULT 1, serving bigint NOT NULL DEFAULT 0,
 resume text, consumed bigint NOT NULL DEFAULT 0, next_try timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(owner_id,id), UNIQUE(owner_id,alias)
);
CREATE TABLE chat_read_messages (
 owner_id uuid NOT NULL, session_id uuid NOT NULL, version bigint NOT NULL,
 item_id text NOT NULL, position bigint NOT NULL, role text NOT NULL CHECK(role IN ('user','assistant')),
 body text NOT NULL, turn_id text,
 PRIMARY KEY(owner_id,session_id,version,item_id),
 FOREIGN KEY(owner_id,session_id) REFERENCES chat_read_sessions(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX chat_read_page ON chat_read_messages(owner_id,session_id,version,position);
-- Defense in depth on transcript bodies. Application authorization (including
-- authorized administrator reads) selects the owner for this transaction.
ALTER TABLE chat_read_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE chat_read_messages FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_transcript ON chat_read_messages
 USING (owner_id::text = current_setting('happynewmah.chat_owner', true))
 WITH CHECK (owner_id::text = current_setting('happynewmah.chat_owner', true));
-- Detect multi-page cursor cycles, including pages without visible messages.
CREATE TABLE chat_read_cursors (
 owner_id uuid NOT NULL, session_id uuid NOT NULL, version bigint NOT NULL, cursor_hash bytea NOT NULL,
 PRIMARY KEY(owner_id,session_id,version,cursor_hash),
 FOREIGN KEY(owner_id,session_id) REFERENCES chat_read_sessions(owner_id,id) ON DELETE CASCADE
);
