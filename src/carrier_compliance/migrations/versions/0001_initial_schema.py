"""Initial schema

Brokers are tenants. Every table with a broker_id has row-level security, so a query that
forgets its WHERE clause returns nothing instead of another broker's rows. Policies apply to
the application's role, carrier_compliance_app; the owner only runs migrations and the few
functions at the end that have to look across brokers.
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

APP_ROLE = "carrier_compliance_app"

TABLES = """
CREATE TABLE brokers (
    id uuid PRIMARY KEY,
    name text NOT NULL CONSTRAINT brokers_name_length CHECK (char_length(name) BETWEEN 1 AND 200),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE users (
    id uuid PRIMARY KEY,
    broker_id uuid NOT NULL REFERENCES brokers (id) ON DELETE CASCADE,
    email text NOT NULL
        CONSTRAINT users_email_lower_case CHECK (email = lower(email))
        CONSTRAINT users_email_length CHECK (char_length(email) BETWEEN 3 AND 254),
    role text NOT NULL
        CONSTRAINT users_role_known CHECK (role IN ('admin', 'compliance', 'dispatcher')),
    active boolean NOT NULL DEFAULT true,
    -- Null until the invitation is accepted.
    password_hash text,
    invitation_hash bytea,
    invitation_expires_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT users_one_per_email UNIQUE (email),
    CONSTRAINT users_id_broker UNIQUE (id, broker_id),
    CONSTRAINT users_invitation_expires
        CHECK ((invitation_hash IS NULL) = (invitation_expires_at IS NULL))
);
CREATE INDEX users_of_broker ON users (broker_id);

CREATE TABLE refresh_tokens (
    id uuid PRIMARY KEY,
    broker_id uuid NOT NULL,
    user_id uuid NOT NULL,
    -- One sign-in. A token used twice ends the whole family.
    family_id uuid NOT NULL,
    secret_hash bytea NOT NULL,
    expires_at timestamptz NOT NULL,
    used_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (user_id, broker_id) REFERENCES users (id, broker_id) ON DELETE CASCADE
);
CREATE INDEX refresh_tokens_of_user ON refresh_tokens (user_id, broker_id);
CREATE INDEX refresh_tokens_of_family ON refresh_tokens (family_id);
CREATE INDEX refresh_tokens_by_expiry ON refresh_tokens (expires_at);

CREATE TABLE api_keys (
    id uuid PRIMARY KEY,
    broker_id uuid NOT NULL REFERENCES brokers (id) ON DELETE CASCADE,
    name text NOT NULL CONSTRAINT api_keys_name_length CHECK (char_length(name) BETWEEN 1 AND 100),
    permissions text[] NOT NULL CONSTRAINT api_keys_permissions_known CHECK (
        cardinality(permissions) > 0
        AND permissions <@ ARRAY['carriers:read', 'carriers:write', 'certificates:upload']
    ),
    secret_hash bytea NOT NULL,
    revoked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX api_keys_of_broker ON api_keys (broker_id);

CREATE TABLE requirements (
    broker_id uuid PRIMARY KEY REFERENCES brokers (id) ON DELETE CASCADE,
    auto_liability_usd bigint NOT NULL,
    cargo_usd bigint NOT NULL,
    expiry_notice_days integer NOT NULL
        CONSTRAINT requirements_notice_range CHECK (expiry_notice_days BETWEEN 0 AND 180),
    certificate_required boolean NOT NULL,
    updated_at timestamptz NOT NULL,
    CONSTRAINT requirements_amounts_not_negative CHECK (auto_liability_usd >= 0 AND cargo_usd >= 0)
);

CREATE TABLE carriers (
    id uuid PRIMARY KEY,
    broker_id uuid NOT NULL REFERENCES brokers (id) ON DELETE CASCADE,
    usdot_number integer NOT NULL
        CONSTRAINT carriers_usdot_number_range CHECK (usdot_number BETWEEN 1 AND 99999999),
    legal_name text,
    status text NOT NULL DEFAULT 'unchecked' CONSTRAINT carriers_status_known
        CHECK (status IN ('unchecked', 'clear', 'review', 'blocked')),
    -- Goes up with every change that is announced, so a receiver can drop a late message.
    revision integer NOT NULL DEFAULT 0,
    checked_at timestamptz,
    federal_as_of timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT carriers_one_per_broker UNIQUE (broker_id, usdot_number),
    CONSTRAINT carriers_id_broker UNIQUE (id, broker_id),
    CONSTRAINT carriers_unchecked_until_first_check
        CHECK ((status = 'unchecked') = (checked_at IS NULL))
);
CREATE INDEX carriers_newest_first ON carriers (broker_id, id DESC);
CREATE INDEX carriers_by_status ON carriers (broker_id, status, id DESC);
CREATE INDEX carriers_by_usdot_number ON carriers (usdot_number);
CREATE INDEX carriers_by_check_time ON carriers (checked_at);

CREATE TABLE carrier_findings (
    carrier_id uuid NOT NULL,
    code text NOT NULL,
    -- What the finding is about when one code can apply twice, such as the kind of coverage.
    subject text NOT NULL DEFAULT '',
    broker_id uuid NOT NULL,
    severity text NOT NULL CONSTRAINT carrier_findings_severity_known
        CHECK (severity IN ('blocking', 'review', 'info')),
    message text NOT NULL,
    effective_on date,
    PRIMARY KEY (carrier_id, code, subject),
    FOREIGN KEY (carrier_id, broker_id) REFERENCES carriers (id, broker_id) ON DELETE CASCADE
);
CREATE INDEX carrier_findings_by_code ON carrier_findings (broker_id, code);

CREATE TABLE certificates (
    id uuid PRIMARY KEY,
    broker_id uuid NOT NULL,
    carrier_id uuid NOT NULL,
    status text NOT NULL DEFAULT 'awaiting_upload' CONSTRAINT certificates_status_known CHECK (
        status IN ('awaiting_upload', 'reading', 'needs_review', 'accepted', 'rejected')
    ),
    -- The S3 object version that was read.
    file_version text,
    file_sha256 bytea CONSTRAINT certificates_file_sha256_length
        CHECK (octet_length(file_sha256) = 32),
    insured_name text,
    certificate_holder text,
    issued_on date,
    issues jsonb NOT NULL DEFAULT '[]',
    -- The model and prompt version, or the reader that needs neither.
    read_by text,
    -- Null on a decided certificate means the rules accepted it without a person.
    decided_by uuid,
    decided_at timestamptz,
    decision_note text,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT certificates_id_broker UNIQUE (id, broker_id),
    CONSTRAINT certificates_decision_dated
        CHECK ((status IN ('accepted', 'rejected')) = (decided_at IS NOT NULL)),
    CONSTRAINT certificates_accepted_names_insured
        CHECK (status <> 'accepted' OR insured_name IS NOT NULL),
    FOREIGN KEY (carrier_id, broker_id) REFERENCES carriers (id, broker_id) ON DELETE CASCADE,
    FOREIGN KEY (decided_by, broker_id) REFERENCES users (id, broker_id)
);
CREATE INDEX certificates_of_carrier ON certificates (carrier_id, broker_id, id DESC);
CREATE INDEX certificates_in_use ON certificates (carrier_id, decided_at DESC)
    WHERE status = 'accepted';
CREATE INDEX certificates_decided_by_user ON certificates (decided_by, broker_id);

CREATE TABLE certificate_coverages (
    certificate_id uuid NOT NULL,
    position smallint NOT NULL,
    broker_id uuid NOT NULL,
    kind text NOT NULL CONSTRAINT certificate_coverages_kind_known
        CHECK (kind IN ('auto_liability', 'cargo', 'general_liability', 'umbrella')),
    insurer text NOT NULL,
    policy_number text NOT NULL,
    effective_on date NOT NULL,
    expires_on date NOT NULL,
    -- Whole US dollars, the way limits are stated.
    limit_usd bigint NOT NULL
        CONSTRAINT certificate_coverages_limit_positive CHECK (limit_usd > 0),
    PRIMARY KEY (certificate_id, position),
    CONSTRAINT certificate_coverages_period CHECK (expires_on > effective_on),
    FOREIGN KEY (certificate_id, broker_id) REFERENCES certificates (id, broker_id)
        ON DELETE CASCADE
);

CREATE TABLE webhook_endpoints (
    id uuid PRIMARY KEY,
    broker_id uuid NOT NULL REFERENCES brokers (id) ON DELETE CASCADE,
    url text NOT NULL CONSTRAINT webhook_endpoints_url_length CHECK (char_length(url) <= 2000),
    -- Encrypted, because signing needs the secret itself and not a hash of it.
    sealed_secret bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX webhook_endpoints_of_broker ON webhook_endpoints (broker_id);

CREATE TABLE outbox_events (
    id uuid PRIMARY KEY,
    broker_id uuid NOT NULL REFERENCES brokers (id) ON DELETE CASCADE,
    type text NOT NULL
        CONSTRAINT outbox_events_type_known
        CHECK (type IN ('carrier.compliance_changed', 'certificate.processed')),
    data jsonb NOT NULL,
    correlation_id text NOT NULL,
    occurred_at timestamptz NOT NULL,
    claimed_until timestamptz,
    published_at timestamptz
);
CREATE INDEX outbox_events_of_broker ON outbox_events (broker_id);
CREATE INDEX outbox_events_to_publish ON outbox_events (id) WHERE published_at IS NULL;

CREATE TABLE audit_events (
    id uuid PRIMARY KEY,
    broker_id uuid NOT NULL REFERENCES brokers (id) ON DELETE CASCADE,
    actor_kind text NOT NULL
        CONSTRAINT audit_events_actor_known CHECK (actor_kind IN ('user', 'api_key')),
    actor_id uuid NOT NULL,
    action text NOT NULL,
    subject_id uuid,
    happened_at timestamptz NOT NULL
);
CREATE INDEX audit_events_of_broker ON audit_events (broker_id, id);
"""

GRANTS = {
    "brokers": "SELECT",
    "users": "SELECT, INSERT, UPDATE",
    "refresh_tokens": "SELECT, INSERT, UPDATE, DELETE",
    "api_keys": "SELECT, INSERT, UPDATE",
    "requirements": "SELECT, INSERT, UPDATE",
    "carriers": "SELECT, INSERT, UPDATE, DELETE",
    "carrier_findings": "SELECT, INSERT, DELETE",
    "certificates": "SELECT, INSERT, UPDATE",
    "certificate_coverages": "SELECT, INSERT, DELETE",
    "webhook_endpoints": "SELECT, INSERT, DELETE",
    "outbox_events": "INSERT",
    "audit_events": "INSERT",
}

CURRENT_BROKER = """
CREATE FUNCTION current_broker() RETURNS uuid
LANGUAGE sql STABLE
RETURN nullif(current_setting('app.broker_id', true), '')::uuid
"""

# Each of these runs as the owner and returns the least its caller needs.
CROSS_BROKER_FUNCTIONS = {
    "find_sign_in(text)": """
CREATE FUNCTION find_sign_in(p_email text)
RETURNS TABLE (user_id uuid, broker_id uuid, role text, password_hash text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public
AS $$
    SELECT id, users.broker_id, users.role, users.password_hash
    FROM users
    WHERE email = lower(p_email) AND active AND users.password_hash IS NOT NULL
$$
""",
    "watched_usdot_numbers(integer, integer)": """
CREATE FUNCTION watched_usdot_numbers(p_after integer, p_limit integer)
RETURNS TABLE (usdot_number integer)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public
AS $$
    SELECT DISTINCT carriers.usdot_number
    FROM carriers
    WHERE carriers.usdot_number > p_after
    ORDER BY 1
    LIMIT p_limit
$$
""",
    "brokers_watching(integer[])": """
CREATE FUNCTION brokers_watching(p_usdot_numbers integer[])
RETURNS TABLE (broker_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public
AS $$
    SELECT DISTINCT carriers.broker_id
    FROM carriers
    WHERE usdot_number = ANY (p_usdot_numbers)
    ORDER BY 1
$$
""",
    "count_stale_carriers(timestamptz)": """
CREATE FUNCTION count_stale_carriers(p_before timestamptz)
RETURNS bigint
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public
AS $$
    SELECT count(*) FROM carriers WHERE coalesce(checked_at, created_at) < p_before
$$
""",
    "claim_outbox_events(integer, integer)": """
CREATE FUNCTION claim_outbox_events(p_limit integer, p_lease_s integer)
RETURNS TABLE (
    id uuid, broker_id uuid, type text, data jsonb, correlation_id text, occurred_at timestamptz
)
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, public
AS $$
    UPDATE outbox_events AS event
    SET claimed_until = now() + make_interval(secs => p_lease_s)
    WHERE event.id IN (
        SELECT waiting.id
        FROM outbox_events AS waiting
        WHERE waiting.published_at IS NULL
          AND (waiting.claimed_until IS NULL OR waiting.claimed_until < now())
        ORDER BY waiting.id
        LIMIT p_limit
        FOR UPDATE SKIP LOCKED
    )
    RETURNING event.id, event.broker_id, event.type, event.data, event.correlation_id,
              event.occurred_at
$$
""",
    "mark_outbox_published(uuid[])": """
CREATE FUNCTION mark_outbox_published(p_ids uuid[])
RETURNS void
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, public
AS $$
    UPDATE outbox_events SET published_at = now() WHERE id = ANY (p_ids)
$$
""",
    "purge_expired(timestamptz, timestamptz)": """
CREATE FUNCTION purge_expired(p_events_before timestamptz, p_uploads_before timestamptz)
RETURNS void
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, public
AS $$
    DELETE FROM refresh_tokens WHERE expires_at < now();
    DELETE FROM outbox_events WHERE published_at < p_events_before;
    DELETE FROM certificates WHERE status = 'awaiting_upload' AND created_at < p_uploads_before;
$$
""",
}


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for statement in filter(str.strip, TABLES.split(";\n")):  # asyncpg takes one at a time
        op.execute(statement)
    op.execute(CURRENT_BROKER)
    for table, privileges in GRANTS.items():
        column = "id" if table == "brokers" else "broker_id"
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_of_current_broker ON {table} TO {APP_ROLE} "
            f"USING ({column} = current_broker()) WITH CHECK ({column} = current_broker())"
        )
        op.execute(f"GRANT {privileges} ON {table} TO {APP_ROLE}")
    for signature, definition in CROSS_BROKER_FUNCTIONS.items():
        op.execute(definition)
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {APP_ROLE}")


def downgrade() -> None:
    for signature in CROSS_BROKER_FUNCTIONS:
        op.execute(f"DROP FUNCTION {signature}")
    for table in reversed(GRANTS):
        op.execute(f"DROP TABLE {table} CASCADE")
    op.execute("DROP FUNCTION current_broker()")
