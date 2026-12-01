ALTER TABLE devices DROP CONSTRAINT devices_platform_check,
 ADD CONSTRAINT devices_platform_check CHECK (platform IN ('windows', 'macos', 'ubuntu'));
