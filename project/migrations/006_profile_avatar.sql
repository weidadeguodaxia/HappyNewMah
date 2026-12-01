ALTER TABLE profiles ADD COLUMN avatar_icon text CHECK (avatar_icon IS NULL OR avatar_icon IN ('bot','sparkles','compass','orbit','leaf','cat','rocket','gem'));
