-- Keep assistant (REV-79). A chat belongs to one user in one tenant; its messages and
-- the change proposals prepared in it are deleted with it. Only the Product API
-- (keep_api, tenant-scoped) reads and writes chats; workers get no access. Keep never
-- deletes chats: the operating team applies the 30-day retention as a login granted
-- the NOLOGIN role keep_assistant_retention, which may only read and delete. The API
-- hides chats older than 30 days at read time whether or not they were deleted yet.
--
-- History written by an approved proposal records via = 'assistant'; alert and
-- incident activity keep it in their evidence JSON, the three revision tables below
-- in a new nullable column. Existing rows stay NULL; no row is rewritten.
DO $$ BEGIN
 IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='keep_assistant_retention') THEN
  CREATE ROLE keep_assistant_retention NOLOGIN;
 END IF;
END $$;
GRANT USAGE ON SCHEMA public TO keep_assistant_retention;

CREATE TABLE assistant_chats (
 id uuid PRIMARY KEY,
 tenant_id uuid NOT NULL REFERENCES tenants(id),
 principal_id uuid NOT NULL REFERENCES principals(id),
 title text NOT NULL,
 created_at timestamptz NOT NULL,
 updated_at timestamptz NOT NULL,
 UNIQUE (tenant_id, id),
 CHECK (updated_at >= created_at)
);
CREATE INDEX assistant_chats_list ON assistant_chats(tenant_id, principal_id, updated_at DESC);
CREATE INDEX assistant_chats_retention ON assistant_chats(updated_at);

CREATE TABLE assistant_messages (
 id uuid PRIMARY KEY,
 tenant_id uuid NOT NULL,
 chat_id uuid NOT NULL,
 seq integer NOT NULL CHECK (seq >= 0),
 role text NOT NULL CHECK (role IN ('user','assistant')),
 body jsonb NOT NULL CHECK (jsonb_typeof(body) = 'object'),
 command_id uuid,
 created_at timestamptz NOT NULL,
 UNIQUE (tenant_id, chat_id, id),
 UNIQUE (tenant_id, chat_id, seq),
 FOREIGN KEY (tenant_id, chat_id) REFERENCES assistant_chats(tenant_id, id) ON DELETE CASCADE
);

CREATE TABLE assistant_proposals (
 id uuid PRIMARY KEY,
 tenant_id uuid NOT NULL,
 chat_id uuid NOT NULL,
 message_id uuid NOT NULL,
 principal_id uuid NOT NULL REFERENCES principals(id),
 state text NOT NULL CHECK (state IN ('pending','approving','applied','partial','not_applied','cancelled','expired')),
 title text NOT NULL,
 items jsonb NOT NULL,
 created_at timestamptz NOT NULL,
 expires_at timestamptz NOT NULL,
 decided_at timestamptz,
 UNIQUE (tenant_id, id),
 CHECK (expires_at > created_at),
 FOREIGN KEY (tenant_id, chat_id) REFERENCES assistant_chats(tenant_id, id) ON DELETE CASCADE,
 -- The proposal's message is in the proposal's own chat.
 FOREIGN KEY (tenant_id, chat_id, message_id) REFERENCES assistant_messages(tenant_id, chat_id, id) ON DELETE CASCADE
);
CREATE INDEX assistant_proposals_chat ON assistant_proposals(tenant_id, chat_id, created_at);

ALTER TABLE assistant_chats ENABLE ROW LEVEL SECURITY;
ALTER TABLE assistant_chats FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_scope ON assistant_chats TO keep_api
 USING (tenant_id::text=current_setting('keep.tenant_id',true))
 WITH CHECK (tenant_id::text=current_setting('keep.tenant_id',true));
CREATE POLICY retention_scope_select ON assistant_chats FOR SELECT TO keep_assistant_retention USING (true);
CREATE POLICY retention_scope_delete ON assistant_chats FOR DELETE TO keep_assistant_retention USING (true);
GRANT SELECT,INSERT,UPDATE,DELETE ON assistant_chats TO keep_api;
GRANT SELECT,DELETE ON assistant_chats TO keep_assistant_retention;

ALTER TABLE assistant_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE assistant_messages FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_scope ON assistant_messages TO keep_api
 USING (tenant_id::text=current_setting('keep.tenant_id',true))
 WITH CHECK (tenant_id::text=current_setting('keep.tenant_id',true));
CREATE POLICY retention_scope_select ON assistant_messages FOR SELECT TO keep_assistant_retention USING (true);
CREATE POLICY retention_scope_delete ON assistant_messages FOR DELETE TO keep_assistant_retention USING (true);
GRANT SELECT,INSERT,UPDATE,DELETE ON assistant_messages TO keep_api;
GRANT SELECT,DELETE ON assistant_messages TO keep_assistant_retention;

ALTER TABLE assistant_proposals ENABLE ROW LEVEL SECURITY;
ALTER TABLE assistant_proposals FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_scope ON assistant_proposals TO keep_api
 USING (tenant_id::text=current_setting('keep.tenant_id',true))
 WITH CHECK (tenant_id::text=current_setting('keep.tenant_id',true));
CREATE POLICY retention_scope_select ON assistant_proposals FOR SELECT TO keep_assistant_retention USING (true);
CREATE POLICY retention_scope_delete ON assistant_proposals FOR DELETE TO keep_assistant_retention USING (true);
GRANT SELECT,INSERT,UPDATE,DELETE ON assistant_proposals TO keep_api;
GRANT SELECT,DELETE ON assistant_proposals TO keep_assistant_retention;

-- "Via assistant" on preset/dashboard, maintenance and correlation history. Existing
-- table-level grants cover the new columns.
ALTER TABLE configuration_activity
 ADD COLUMN via text CONSTRAINT configuration_activity_via CHECK (via IS NULL OR via = 'assistant');
ALTER TABLE maintenance_revisions
 ADD COLUMN via text CONSTRAINT maintenance_revisions_via CHECK (via IS NULL OR via = 'assistant');
ALTER TABLE correlation_rule_revisions
 ADD COLUMN via text CONSTRAINT correlation_rule_revisions_via CHECK (via IS NULL OR via = 'assistant');
