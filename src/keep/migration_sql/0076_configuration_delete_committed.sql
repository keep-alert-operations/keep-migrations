-- Presets and dashboards delete without recovery evidence (REV-87), after the alert
-- environment (0075, REV-85). A delete now commits in one PostgreSQL transaction and
-- records its command in a configuration_delete_jobs row in the final state
-- 'committed', which carries no evidence identifiers, digest, acknowledgements or
-- receipt copy. Protected jobs keep their states and still carry all four evidence
-- values. No row is rewritten, and older code leaves 'committed' rows alone because
-- every pending check names its states.
ALTER TABLE configuration_delete_jobs DROP CONSTRAINT configuration_delete_jobs_state_check;
ALTER TABLE configuration_delete_jobs ADD CONSTRAINT configuration_delete_jobs_state_check
  CHECK(state IN ('prepared','deleted','final_protected','cancelled','committed'));
ALTER TABLE configuration_delete_jobs
  ALTER COLUMN intent_id DROP NOT NULL,
  ALTER COLUMN final_id DROP NOT NULL,
  ALTER COLUMN cancel_id DROP NOT NULL,
  ALTER COLUMN digest DROP NOT NULL;
ALTER TABLE configuration_delete_jobs ADD CONSTRAINT configuration_delete_jobs_evidence_check
  CHECK(CASE WHEN state='committed'
    THEN intent_id IS NULL AND final_id IS NULL AND cancel_id IS NULL AND digest IS NULL
      AND intent_ack IS NULL AND final_ack IS NULL AND cancel_ack IS NULL AND receipt IS NULL
    ELSE intent_id IS NOT NULL AND final_id IS NOT NULL AND cancel_id IS NOT NULL
      AND digest IS NOT NULL END);
