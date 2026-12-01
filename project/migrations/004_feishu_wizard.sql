-- Platform-saved drafts only: no native application or connection is implied.
ALTER TABLE profiles ADD CONSTRAINT profiles_id_owner_unique UNIQUE(id,owner_id);
CREATE TABLE channel_bindings (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  profile_id uuid NOT NULL,
  owner_id uuid NOT NULL REFERENCES users(id),
  provider text NOT NULL CHECK (provider='feishu'),
  app_id text NOT NULL CHECK (app_id ~ '^cli_[A-Za-z0-9]{8,64}$'),
  secret_ciphertext text,
  allowed_users jsonb NOT NULL CHECK (jsonb_typeof(allowed_users)='array'),
  desired_enabled boolean NOT NULL,
  status text NOT NULL DEFAULT 'saved' CHECK (status IN ('saved','removed')),
  version integer NOT NULL CHECK (version>0),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY(profile_id,owner_id) REFERENCES profiles(id,owner_id),
  UNIQUE(profile_id,provider),
  CHECK ((status='saved' AND secret_ciphertext IS NOT NULL) OR (status='removed' AND secret_ciphertext IS NULL))
);
CREATE UNIQUE INDEX channel_bindings_active_app ON channel_bindings(provider,app_id) WHERE status='saved';
CREATE TABLE channel_binding_requests (
  actor_id uuid NOT NULL REFERENCES users(id),
  idempotency_key uuid NOT NULL,
  profile_id uuid NOT NULL REFERENCES profiles(id),
  request_hash text NOT NULL,
  action text NOT NULL CHECK (action IN ('save','remove')),
  saved_version integer NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(actor_id,idempotency_key)
);
