-- The assistant lists its problems and learns each user (REV-82). One background
-- service, the assistant's review service, signs in through the NOLOGIN role
-- keep_assistant_review: it reads the chats of every tenant and can't change or
-- delete them. The Product API (keep_api) stays tenant-scoped and never sees another
-- tenant's chats or memory; keep_worker gets nothing. No existing row changes.
DO $$ BEGIN
 IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='keep_assistant_review') THEN
  CREATE ROLE keep_assistant_review NOLOGIN;
 END IF;
END $$;
GRANT USAGE ON SCHEMA public TO keep_assistant_review;
-- The restore guard, and the names the problems list may not contain.
GRANT SELECT ON restore_control TO keep_assistant_review;
GRANT SELECT(id,name) ON tenants TO keep_assistant_review;
GRANT SELECT(id,display_name) ON principals TO keep_assistant_review;

CREATE POLICY review_scope_select ON assistant_chats FOR SELECT TO keep_assistant_review USING (true);
CREATE POLICY review_scope_select ON assistant_messages FOR SELECT TO keep_assistant_review USING (true);
CREATE POLICY review_scope_select ON assistant_proposals FOR SELECT TO keep_assistant_review USING (true);
GRANT SELECT ON assistant_chats,assistant_messages,assistant_proposals TO keep_assistant_review;

-- What the assistant knows about one user in one tenant. Forgetting keeps the area and
-- the key without the value, so the item isn't learned again.
CREATE TABLE assistant_memory (
 id uuid PRIMARY KEY,
 tenant_id uuid NOT NULL REFERENCES tenants(id),
 principal_id uuid NOT NULL REFERENCES principals(id),
 area text NOT NULL CHECK (area IN ('words','usual','style')),
 key text NOT NULL CHECK (char_length(key) BETWEEN 1 AND 200),
 value jsonb CHECK (jsonb_typeof(value) = 'object'),
 source text NOT NULL CHECK (source IN ('told','learned')),
 state text NOT NULL DEFAULT 'active' CHECK (state IN ('active','forgotten')),
 chat_ids uuid[] NOT NULL DEFAULT '{}',
 revision integer NOT NULL DEFAULT 1 CHECK (revision >= 1),
 last_used_at timestamptz NOT NULL,
 created_at timestamptz NOT NULL,
 updated_at timestamptz NOT NULL,
 UNIQUE (tenant_id, principal_id, area, key),
 CHECK ((state = 'forgotten') = (value IS NULL))
);
ALTER TABLE assistant_memory ENABLE ROW LEVEL SECURITY;
ALTER TABLE assistant_memory FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_scope ON assistant_memory TO keep_api
 USING (tenant_id::text=current_setting('keep.tenant_id',true))
 WITH CHECK (tenant_id::text=current_setting('keep.tenant_id',true));
-- The service writes what it learned; what the user told or had forgotten is not its own.
CREATE POLICY review_scope_select ON assistant_memory FOR SELECT TO keep_assistant_review USING (true);
CREATE POLICY review_scope_insert ON assistant_memory FOR INSERT TO keep_assistant_review
 WITH CHECK (source='learned' AND state='active');
CREATE POLICY review_scope_update ON assistant_memory FOR UPDATE TO keep_assistant_review
 USING (source='learned' AND state='active') WITH CHECK (source='learned' AND state='active');
CREATE POLICY review_scope_delete ON assistant_memory FOR DELETE TO keep_assistant_review
 USING (source='learned' AND state='active');
GRANT SELECT,INSERT,UPDATE,DELETE ON assistant_memory TO keep_api,keep_assistant_review;

-- When a user last cleared everything: only later messages are learned from.
CREATE TABLE assistant_memory_resets (
 tenant_id uuid NOT NULL REFERENCES tenants(id),
 principal_id uuid NOT NULL REFERENCES principals(id),
 cleared_at timestamptz NOT NULL,
 PRIMARY KEY (tenant_id, principal_id)
);
ALTER TABLE assistant_memory_resets ENABLE ROW LEVEL SECURITY;
ALTER TABLE assistant_memory_resets FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_scope ON assistant_memory_resets TO keep_api
 USING (tenant_id::text=current_setting('keep.tenant_id',true))
 WITH CHECK (tenant_id::text=current_setting('keep.tenant_id',true));
CREATE POLICY review_scope_select ON assistant_memory_resets FOR SELECT TO keep_assistant_review USING (true);
GRANT SELECT,INSERT,UPDATE ON assistant_memory_resets TO keep_api;
GRANT SELECT ON assistant_memory_resets TO keep_assistant_review;

-- How far each chat was reviewed, its tries and its claim. Deleted with the chat.
CREATE TABLE assistant_chat_reviews (
 chat_id uuid PRIMARY KEY,
 tenant_id uuid NOT NULL,
 reviewed_seq integer NOT NULL DEFAULT -1 CHECK (reviewed_seq >= -1),
 reviewed_activity_at timestamptz,
 tries integer NOT NULL DEFAULT 0 CHECK (tries >= 0),
 failed_at timestamptz,
 next_try_at timestamptz,
 claimed_by uuid,
 lease_until timestamptz,
 CHECK ((claimed_by IS NULL) = (lease_until IS NULL)),
 FOREIGN KEY (tenant_id, chat_id) REFERENCES assistant_chats(tenant_id, id) ON DELETE CASCADE
);
ALTER TABLE assistant_chat_reviews ENABLE ROW LEVEL SECURITY;
ALTER TABLE assistant_chat_reviews FORCE ROW LEVEL SECURITY;
CREATE POLICY review_scope ON assistant_chat_reviews TO keep_assistant_review USING (true) WITH CHECK (true);
GRANT SELECT,INSERT,UPDATE ON assistant_chat_reviews TO keep_assistant_review;

-- The service's one control row. The Product API reads it for the problems page,
-- because it can't count the waiting chats of other tenants.
CREATE TABLE assistant_review_control (
 singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
 first_started_at timestamptz,
 heartbeat_at timestamptz,
 last_review_at timestamptz,
 last_success_at timestamptz,
 failing_since timestamptz,
 waiting_chats integer NOT NULL DEFAULT 0 CHECK (waiting_chats >= 0),
 oldest_waiting_at timestamptz
);
INSERT INTO assistant_review_control(singleton) VALUES(true);
GRANT SELECT,UPDATE ON assistant_review_control TO keep_assistant_review;
GRANT SELECT ON assistant_review_control TO keep_api;

-- What the assistant got wrong, for global super admins: no tenant and no names.
CREATE TABLE assistant_problems (
 number bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 type text NOT NULL
  CHECK (type IN ('misunderstood','wrong_answer','wrong_change','missing_ability','needless_question')),
 wrong text NOT NULL CHECK (char_length(wrong) BETWEEN 1 AND 160),
 needs_fixing text NOT NULL CHECK (char_length(needs_fixing) BETWEEN 1 AND 160),
 example text NOT NULL CHECK (char_length(example) BETWEEN 1 AND 280),
 state text NOT NULL DEFAULT 'open' CHECK (state IN ('open','fixed','dismissed')),
 came_back integer NOT NULL DEFAULT 0 CHECK (came_back >= 0),
 fixed_at timestamptz,
 revision integer NOT NULL DEFAULT 1 CHECK (revision >= 1),
 created_at timestamptz NOT NULL,
 CHECK (state <> 'fixed' OR fixed_at IS NOT NULL)
);

-- One user message in which a problem showed. It holds no text and outlives the chat.
CREATE TABLE assistant_problem_sightings (
 problem_number bigint NOT NULL REFERENCES assistant_problems(number),
 message_id uuid NOT NULL,
 principal_id uuid NOT NULL REFERENCES principals(id),
 sent_at timestamptz NOT NULL,
 PRIMARY KEY (problem_number, message_id)
);

-- Every status change; the service's own (the problem came back) name no person.
CREATE TABLE assistant_problem_changes (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 problem_number bigint NOT NULL REFERENCES assistant_problems(number),
 state text NOT NULL CHECK (state IN ('open','fixed','dismissed')),
 principal_id uuid REFERENCES principals(id),
 changed_at timestamptz NOT NULL
);
CREATE INDEX assistant_problem_changes_problem ON assistant_problem_changes(problem_number, id DESC);

GRANT SELECT,INSERT ON assistant_problems,assistant_problem_sightings,assistant_problem_changes
 TO keep_assistant_review;
GRANT UPDATE(state,came_back,revision) ON assistant_problems TO keep_assistant_review;
GRANT SELECT ON assistant_problems,assistant_problem_sightings TO keep_api;
GRANT UPDATE(state,came_back,fixed_at,revision) ON assistant_problems TO keep_api;
GRANT SELECT,INSERT ON assistant_problem_changes TO keep_api;
