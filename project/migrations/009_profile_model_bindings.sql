-- Immutable selections referenced by the native model alias; never store credentials here.
CREATE TABLE profile_model_bindings (
 id uuid PRIMARY KEY REFERENCES operations(id),
 owner_id uuid NOT NULL REFERENCES users(id),
 profile_id uuid NOT NULL REFERENCES profiles(id),
 mode text NOT NULL CHECK(mode IN ('auto','fixed')),
 provider_id uuid,
 model text,
 CHECK ((mode='auto' AND provider_id IS NULL AND model IS NULL) OR
        (mode='fixed' AND provider_id IS NOT NULL AND model IS NOT NULL))
);
CREATE INDEX profile_model_bindings_owner ON profile_model_bindings(owner_id,profile_id);
