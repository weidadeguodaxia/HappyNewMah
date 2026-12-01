ALTER TABLE user_groups ADD COLUMN open_session_limit integer NOT NULL DEFAULT 3
  CHECK (open_session_limit BETWEEN 1 AND 5);

UPDATE user_groups SET open_session_limit=5 WHERE name='高级用户组';

UPDATE user_groups SET name='普通用户组' WHERE is_default AND name='标准组';

INSERT INTO user_groups(name,profile_limit,open_session_limit,permissions,is_default)
SELECT '高级用户组',profile_limit,5,permissions,false FROM user_groups WHERE is_default
ON CONFLICT(name) DO NOTHING;
