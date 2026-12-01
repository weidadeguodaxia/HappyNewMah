-- Network capabilities are separate from the legacy seven profile permissions.
CREATE TABLE network_group_policies (
  group_id uuid PRIMARY KEY REFERENCES user_groups(id) ON DELETE CASCADE,
  install_extensions boolean NOT NULL DEFAULT true,
  platform_network boolean NOT NULL DEFAULT false,
  revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE network_user_policies (
  owner_id uuid PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  install_extensions boolean,
  platform_network boolean,
  revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE network_preferences (
  owner_id uuid PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  route text NOT NULL DEFAULT 'auto' CHECK (route IN ('auto','platform','device')),
  device_id uuid REFERENCES devices(id) ON DELETE SET NULL,
  revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
  updated_at timestamptz NOT NULL DEFAULT now()
);
