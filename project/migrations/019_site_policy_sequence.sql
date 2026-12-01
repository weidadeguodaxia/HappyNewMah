-- Reserve the upper half of positive int64 for clock-independent site policies.
-- This supersedes legacy epoch-microsecond versions, including those written
-- before an NTP correction. Never reset this sequence during application rollback.
CREATE SEQUENCE site_policy_version_seq AS bigint
  START WITH 4611686018427387904
  MINVALUE 4611686018427387904
  NO CYCLE CACHE 1;
