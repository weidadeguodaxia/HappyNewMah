-- Pending for existing bindings, and for each newly issued key until acknowledged.
ALTER TABLE autollm_accounts ADD COLUMN name_sync_due_at timestamptz DEFAULT now();
CREATE INDEX autollm_key_name_queue ON autollm_accounts(name_sync_due_at)
 WHERE upstream_key_id IS NOT NULL AND name_sync_due_at IS NOT NULL;
