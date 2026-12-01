-- Only users created after this migration enter the provisioning queue.
ALTER TABLE model_providers DROP CONSTRAINT model_providers_kind_check;
ALTER TABLE model_providers ADD CONSTRAINT model_providers_kind_check
  CHECK(kind IN ('qwen','deepseek','kimi','glm','custom','autollm'));
CREATE UNIQUE INDEX model_providers_managed_owner ON model_providers(owner_id) WHERE kind='autollm';
ALTER TABLE model_providers ALTER COLUMN validated_at DROP NOT NULL;

CREATE TABLE autollm_accounts (
 owner_id uuid PRIMARY KEY REFERENCES users(id),
 issuance_id uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
 provider_id uuid, upstream_key_id text UNIQUE,
 state text NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','ready','failed','disabled')),
 phase text NOT NULL DEFAULT 'new' CHECK(phase IN ('new','issuing','issued','initialize','configure','done')),
 desired_enabled boolean NOT NULL DEFAULT true,
 synced_enabled boolean,
 operation_id uuid REFERENCES operations(id),
 retry_review boolean NOT NULL DEFAULT false,
 last_error text,
 next_attempt_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now(),
 FOREIGN KEY(owner_id,provider_id) REFERENCES model_providers(owner_id,id) ON DELETE RESTRICT,
 CHECK((provider_id IS NULL) = (upstream_key_id IS NULL))
);
CREATE INDEX autollm_account_queue ON autollm_accounts(next_attempt_at) WHERE state='pending';
