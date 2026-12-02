ALTER TABLE external_actions ADD COLUMN guard_digest text
 CHECK(guard_digest IS NULL OR guard_digest ~ '^[0-9a-f]{64}$');
-- Existing binding trigger automatically protects the new immutable column.
-- No UPDATE grant for guard_digest. Legacy unguarded paths remain offline only.
INSERT INTO schema_versions(version) VALUES(6);
