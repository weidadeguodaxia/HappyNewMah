ALTER TABLE operations DROP CONSTRAINT operations_kind_check;
ALTER TABLE operations ADD CONSTRAINT operations_kind_check CHECK (kind IN (
 'reserve_profile','cancel_reservation','init_runtime','create_profile','start_profile',
 'stop_profile','delete_profile','reconcile_runtime','stop_runtime','configure_profile','apply_feishu',
 'codex_initialize','codex_restart','codex_upgrade','codex_configure'
));
-- Immutable owner-bound aliases; upstream credentials stay in model_providers.
CREATE TABLE codex_model_bindings (
 id uuid PRIMARY KEY REFERENCES operations(id),
 owner_id uuid NOT NULL REFERENCES users(id),
 provider_id uuid NOT NULL,
 model text NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX codex_model_bindings_owner ON codex_model_bindings(owner_id);
