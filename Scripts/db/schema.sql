-- Schéma typosquat DB. Idempotentní: lze pustit opakovaně (psql -f db/schema.sql).

CREATE TABLE IF NOT EXISTS registrable_domains (
    id         bigserial PRIMARY KEY,
    name       text UNIQUE NOT NULL,
    created_at timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS hosts (
    id             bigserial PRIMARY KEY,
    fqdn           text UNIQUE NOT NULL,
    registrable_id bigint NOT NULL REFERENCES registrable_domains (id),
    created_at     timestamptz DEFAULT now()
);
CREATE INDEX IF NOT EXISTS hosts_registrable_id_idx ON hosts (registrable_id);

CREATE TABLE IF NOT EXISTS hits (
    id              bigserial PRIMARY KEY,
    host_id         bigint NOT NULL REFERENCES hosts (id),
    type            text NOT NULL,
    target          text NOT NULL,
    target_position int,
    subdomain       text,
    skeleton        text,
    op              text,
    detail          text,
    created_at      timestamptz DEFAULT now(),
    UNIQUE (host_id, type, target)
);
-- host_id pokrývá UNIQUE (host_id, type, target)
CREATE INDEX IF NOT EXISTS hits_target_idx ON hits (target);

-- WHOIS (per registrable, každý pokus = řádek; úspěch = error IS NULL)
CREATE TABLE IF NOT EXISTS whois_lookups (
    id                 bigserial PRIMARY KEY,
    registrable_id     bigint NOT NULL REFERENCES registrable_domains (id),
    queried_at         timestamptz DEFAULT now(),
    server             text,
    referral_chain     text[],
    raw                text,
    error              text,
    registrar          text,
    created_on         timestamptz,
    updated_on         timestamptz,
    expires_on         timestamptz,
    name_servers       text[],
    statuses           text[],
    registrant_org     text,
    registrant_country text,
    emails             text[]
);
CREATE INDEX IF NOT EXISTS whois_lookups_registrable_id_idx ON whois_lookups (registrable_id);

-- RDAP
CREATE TABLE IF NOT EXISTS rdap_lookups (
    id                 bigserial PRIMARY KEY,
    registrable_id     bigint NOT NULL REFERENCES registrable_domains (id),
    queried_at         timestamptz DEFAULT now(),
    url                text,
    http_status        int,
    raw                jsonb,
    error              text,
    registrar          text,
    registrar_iana_id  text,
    created_on         timestamptz,
    updated_on         timestamptz,
    expires_on         timestamptz,
    name_servers       text[],
    statuses           text[],
    registrant_org     text,
    registrant_country text,
    abuse_email        text
);
CREATE INDEX IF NOT EXISTS rdap_lookups_registrable_id_idx ON rdap_lookups (registrable_id);

-- crt.sh
CREATE TABLE IF NOT EXISTS crtsh_queries (
    id             bigserial PRIMARY KEY,
    registrable_id bigint NOT NULL REFERENCES registrable_domains (id),
    queried_at     timestamptz DEFAULT now(),
    query          text,
    http_status    int,
    cert_count     int,
    error          text
);
CREATE INDEX IF NOT EXISTS crtsh_queries_registrable_id_idx ON crtsh_queries (registrable_id);

CREATE TABLE IF NOT EXISTS crtsh_certs (
    id              bigserial PRIMARY KEY,
    query_id        bigint NOT NULL REFERENCES crtsh_queries (id) ON DELETE CASCADE,
    crtsh_id        bigint NOT NULL,
    issuer_name     text,
    issuer_ca_id    int,
    common_name     text,
    name_values     text[],
    serial_number   text,
    not_before      timestamptz,
    not_after       timestamptz,
    entry_timestamp timestamptz,
    UNIQUE (query_id, crtsh_id)
);
-- query_id pokrývá UNIQUE (query_id, crtsh_id)
CREATE INDEX IF NOT EXISTS crtsh_certs_crtsh_id_idx ON crtsh_certs (crtsh_id);

-- Stahování stránek (per FQDN a profil, každý pokus = řádek)
CREATE TABLE IF NOT EXISTS page_fetches (
    id               bigserial PRIMARY KEY,
    host_id          bigint NOT NULL REFERENCES hosts (id),
    profile          text NOT NULL,
    fetched_at       timestamptz DEFAULT now(),
    requested_url    text NOT NULL,
    final_url        text,
    redirect_chain   jsonb,
    http_status      int,
    response_headers jsonb,
    remote_ip        inet,
    content_type     text,
    body             bytea,
    body_truncated   bool DEFAULT false,
    body_sha256      text,
    body_length      int,
    title            text,
    duration_ms      int,
    error            text
);
CREATE INDEX IF NOT EXISTS page_fetches_host_id_idx ON page_fetches (host_id);
CREATE INDEX IF NOT EXISTS page_fetches_body_sha256_idx ON page_fetches (body_sha256);
