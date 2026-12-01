-- Existing drafts retain the prior allowlist policy.
ALTER TABLE channel_bindings ADD COLUMN group_policy text NOT NULL DEFAULT 'allowlist'
  CHECK (group_policy IN ('open', 'allowlist', 'disabled'));
