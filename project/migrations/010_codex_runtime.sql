ALTER TABLE operations DROP CONSTRAINT operations_kind_check;
ALTER TABLE operations ADD CONSTRAINT operations_kind_check CHECK (kind IN (
 'reserve_profile','cancel_reservation','init_runtime','create_profile','start_profile',
 'stop_profile','delete_profile','reconcile_runtime','stop_runtime','configure_profile','apply_feishu',
 'codex_initialize','codex_restart','codex_upgrade'
));
