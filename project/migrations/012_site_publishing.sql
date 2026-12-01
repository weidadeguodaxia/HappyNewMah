-- Site ownership is central; project UUIDs are verified against the user's runtime SQLite.
CREATE TABLE published_sites (
 id uuid PRIMARY KEY,
 owner_id uuid NOT NULL REFERENCES users(id),
 project_id uuid NOT NULL,
 slug text NOT NULL CHECK (slug ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'),
 port integer NOT NULL CHECK (port BETWEEN 1024 AND 65535 AND port NOT IN (4174,18889,33251,37000)),
 enabled boolean NOT NULL DEFAULT true,
 command text NOT NULL DEFAULT '' CHECK (octet_length(command) <= 2048),
 autostart boolean NOT NULL DEFAULT false CHECK (NOT autostart OR length(command) > 0),
 version bigint NOT NULL DEFAULT 1 CHECK (version BETWEEN 1 AND 9007199254740991),
 deletion_requested boolean NOT NULL DEFAULT false,
 deleted_at timestamptz,
 observed_version bigint,
 observed_status text NOT NULL DEFAULT 'pending' CHECK (observed_status IN ('pending','running','stopped','unreachable','disabled','unknown','deleting','deleted')),
 process_state text NOT NULL DEFAULT 'unknown' CHECK (process_state IN ('running','stopped','failed','unmanaged','unknown')),
 reachable boolean NOT NULL DEFAULT false,
 last_error text,
 observed_at timestamptz,
 created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX published_sites_live_slug ON published_sites(slug) WHERE deleted_at IS NULL;
CREATE INDEX published_sites_owner ON published_sites(owner_id,created_at);
-- Keep old names reserved until the host confirms withdrawal after rename/deletion.
CREATE TABLE site_slug_claims (
 slug text PRIMARY KEY,
 site_id uuid NOT NULL REFERENCES published_sites(id)
);
CREATE INDEX site_slug_claims_site ON site_slug_claims(site_id);
