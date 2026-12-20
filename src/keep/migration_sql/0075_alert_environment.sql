-- Optional v2 alert environment (REV-85), after the assistant's notes (0074, REV-83).
-- The column holds integration, stage, development or test. NULL means production
-- for a v2 alert and none for a v1 alert, so production alerts, whether they sent
-- the field or not, keep NULL and existing rows need no backfill. A non-production
-- value is part of the alert's v2 identity and never changes. Adding a nullable
-- column without a default rewrites no rows (the CHECK only scans them), and older
-- code that names its columns from the alert record leaves it as it was.
ALTER TABLE alerts ADD COLUMN environment text;
ALTER TABLE alerts ADD CONSTRAINT alerts_environment_check
  CHECK(environment IS NULL OR environment IN ('integration','stage','development','test'));
