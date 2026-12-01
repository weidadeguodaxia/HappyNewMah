CREATE TABLE user_model_settings (
 owner_id uuid PRIMARY KEY REFERENCES users(id),
 revision bigint NOT NULL DEFAULT 0,
 routing_active boolean NOT NULL DEFAULT false
);
CREATE TABLE model_providers (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 owner_id uuid NOT NULL REFERENCES users(id),
 kind text NOT NULL CHECK(kind IN ('qwen','deepseek','kimi','glm','custom')),
 name text NOT NULL,
 base_url text NOT NULL,
 secret_ciphertext text NOT NULL,
 models jsonb NOT NULL DEFAULT '[]',
 enabled boolean NOT NULL DEFAULT true,
 validated_at timestamptz NOT NULL DEFAULT now(),
 created_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE(owner_id,id)
);
CREATE TABLE model_routes (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 owner_id uuid NOT NULL REFERENCES users(id),
 provider_id uuid NOT NULL,
 model text NOT NULL,
 priority integer NOT NULL CHECK(priority >= 0),
 enabled boolean NOT NULL DEFAULT true,
 last_error text,
 cooldown_until timestamptz,
 FOREIGN KEY(owner_id,provider_id) REFERENCES model_providers(owner_id,id) ON DELETE CASCADE,
 UNIQUE(owner_id,provider_id,model)
);
CREATE INDEX model_routes_order ON model_routes(owner_id,priority,id);
