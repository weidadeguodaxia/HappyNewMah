-- P1 reservations remain reservations. No host side effects are performed here.
ALTER TABLE users ADD COLUMN authorization_version integer NOT NULL DEFAULT 1;
CREATE TABLE user_runtimes (
  owner_id uuid PRIMARY KEY REFERENCES users(id),
  host_id text NOT NULL DEFAULT 'primary',
  state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','ready','stopped','unknown')),
  data_retained boolean NOT NULL DEFAULT true,
  capabilities jsonb NOT NULL DEFAULT '{}',
  observed_at timestamptz,
  last_error text,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE profiles ADD COLUMN kind text NOT NULL DEFAULT 'child' CHECK (kind IN ('default','child'));
ALTER TABLE profiles ADD COLUMN runtime_owner_id uuid REFERENCES user_runtimes(owner_id);
ALTER TABLE profiles ADD COLUMN native_name text;
ALTER TABLE profiles ADD COLUMN workspace text;
ALTER TABLE profiles ADD COLUMN workspace_retained boolean NOT NULL DEFAULT false;
ALTER TABLE profiles ADD COLUMN observed_at timestamptz;
ALTER TABLE profiles ADD COLUMN last_error text;
ALTER TABLE profiles ADD CONSTRAINT profile_runtime_owner CHECK (runtime_owner_id IS NULL OR runtime_owner_id=owner_id);
ALTER TABLE profiles ADD CONSTRAINT profile_native_mapping CHECK (
  (runtime_owner_id IS NULL AND native_name IS NULL AND workspace IS NULL AND kind='child') OR
  (runtime_owner_id IS NOT NULL AND native_name IS NOT NULL AND workspace IS NOT NULL AND
   workspace='/runtime/workspaces/' || native_name AND
   ((kind='default' AND native_name='default') OR
    (kind='child' AND native_name ~ '^p-[a-f0-9]{32}$')))
);
CREATE UNIQUE INDEX profiles_one_default ON profiles(owner_id) WHERE kind='default';
-- Includes deleted records: a retained workspace must never be reused by name.
CREATE UNIQUE INDEX profiles_native_identity ON profiles(owner_id,native_name) WHERE native_name IS NOT NULL;
ALTER TABLE operations ALTER COLUMN profile_id DROP NOT NULL;
ALTER TABLE operations DROP CONSTRAINT operations_kind_check;
ALTER TABLE operations ADD CONSTRAINT operations_kind_check CHECK (kind IN (
 'reserve_profile','cancel_reservation','init_runtime','create_profile',
 'start_profile','stop_profile','delete_profile','reconcile_runtime','stop_runtime'
));
ALTER TABLE operations ADD COLUMN actor_auth_version integer;
ALTER TABLE operations ADD COLUMN owner_auth_version integer;
ALTER TABLE operations ADD COLUMN phase text NOT NULL DEFAULT 'queued';
ALTER TABLE operations ADD COLUMN attempts integer NOT NULL DEFAULT 0;
ALTER TABLE operations ADD COLUMN last_error text;
ALTER TABLE operations ADD COLUMN next_attempt_at timestamptz NOT NULL DEFAULT now();
ALTER TABLE operations ADD COLUMN updated_at timestamptz NOT NULL DEFAULT now();
CREATE INDEX operations_pending_runtime ON operations(owner_id,created_at,id)
 WHERE status IN ('queued','running','retry');
