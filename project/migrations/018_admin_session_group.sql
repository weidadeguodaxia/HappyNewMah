INSERT INTO user_groups(name,profile_limit,open_session_limit,permissions,is_default)
SELECT '管理员组',profile_limit,5,permissions,false FROM user_groups WHERE is_default
ON CONFLICT(name) DO NOTHING;
