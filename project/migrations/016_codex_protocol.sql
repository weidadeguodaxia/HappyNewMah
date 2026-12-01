-- Versioned protocol types and privacy-preserving compatibility diagnostics.
CREATE TABLE codex_protocol_catalog (
  version text NOT NULL,
  adapter text NOT NULL,
  kind text NOT NULL CHECK (kind IN ('notification','request','item','response')),
  event_type text NOT NULL,
  policy text NOT NULL CHECK (policy IN ('supported','ignored','unsupported')),
  required_fields jsonb NOT NULL,
  schema_digest text NOT NULL CHECK (schema_digest ~ '^[a-f0-9]{64}$'),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(version,adapter,kind,event_type)
);
CREATE TABLE codex_protocol_alerts (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  version text NOT NULL,
  adapter text NOT NULL,
  kind text NOT NULL CHECK (kind IN ('notification','request','item','response','observer')),
  event_type text NOT NULL,
  issue text NOT NULL CHECK (issue IN ('unknown_type','invalid_shape','unsupported_interaction','unknown_item_type','unknown_version','capacity_exceeded','storage_unavailable')),
  field text NOT NULL DEFAULT '',
  occurrences bigint NOT NULL CHECK (occurrences > 0),
  first_seen timestamptz NOT NULL,
  last_seen timestamptz NOT NULL,
  status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','acknowledged','resolved')),
  updated_by uuid REFERENCES users(id) ON DELETE SET NULL,
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE(version,adapter,kind,event_type,issue,field)
);
CREATE INDEX codex_protocol_alerts_status_time ON codex_protocol_alerts(status,last_seen DESC,id);
-- A source's monotonic cumulative counts are committed before source ACK.
CREATE TABLE codex_protocol_receipts (
  owner_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  source_id uuid NOT NULL,
  record_id text NOT NULL CHECK (record_id ~ '^[a-f0-9]{64}$'),
  observed_count bigint NOT NULL CHECK (observed_count >= 0),
  PRIMARY KEY(owner_id,source_id,record_id)
);
CREATE TABLE codex_protocol_collection (
  owner_id uuid PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  last_success timestamptz,
  last_attempt timestamptz NOT NULL DEFAULT now(),
  error_code text CHECK (error_code IN ('RUNTIME_UNAVAILABLE','INVALID_DIAGNOSTICS','DIAGNOSTICS_STORAGE_UNAVAILABLE','DIAGNOSTICS_CAPACITY_EXCEEDED','COLLECTOR_UNAVAILABLE'))
);
CREATE TABLE codex_protocol_health (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  last_success timestamptz,
  last_attempt timestamptz NOT NULL DEFAULT now(),
  error_code text CHECK (error_code IN ('RUNTIME_UNAVAILABLE','COLLECTOR_UNAVAILABLE'))
);
