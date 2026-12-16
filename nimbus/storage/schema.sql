CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS knowledge_chunks (
    document_id text, version int, chunk_id int, title text, body text,
    scope text, tenant text, status text, source_kind text, embedding vector(1024),
    PRIMARY KEY(document_id,version,chunk_id)
);
CREATE TABLE IF NOT EXISTS index_meta (id int PRIMARY KEY, corpus text);
CREATE TABLE IF NOT EXISTS memory_facts (
    ns text, owner text, key text, version int, value text, deleted bool,
    PRIMARY KEY(ns,owner,key)
);
CREATE TABLE IF NOT EXISTS memory_index (
    ns text, owner text, key text, version int, embedding vector(1024),
    PRIMARY KEY(ns,owner,key)
);
CREATE TABLE IF NOT EXISTS agent_requests (
    id uuid PRIMARY KEY, ns text, owner text, session text, idem text, fingerprint text,
    state text, question text, answer text, config text, trace jsonb,
    created timestamptz DEFAULT clock_timestamp(),
    UNIQUE(ns,owner,idem)
);
CREATE INDEX IF NOT EXISTS dialog_history ON agent_requests(ns,owner,session,created);
CREATE TABLE IF NOT EXISTS proposals (
    id uuid PRIMARY KEY, ns text, owner text, session text, draft jsonb,
    active bool, confirmed bool DEFAULT false
);
CREATE TABLE IF NOT EXISTS confirmations (
    ns text, owner text, idem text, proposal uuid, PRIMARY KEY(ns,owner,idem)
);

CREATE TABLE IF NOT EXISTS write_traces (
    id uuid PRIMARY KEY, ns text NOT NULL, owner text NOT NULL, trace jsonb NOT NULL
);

CREATE SCHEMA IF NOT EXISTS domain;
CREATE TABLE IF NOT EXISTS domain.accounts (tenant text PRIMARY KEY, payload jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS domain.statuses (region text, service text, payload jsonb NOT NULL, PRIMARY KEY(region,service));
CREATE TABLE IF NOT EXISTS domain.tickets (
    namespace text, ticket_id text, owner text, tenant text,
    idem text, fingerprint text, payload jsonb,
    PRIMARY KEY(namespace,ticket_id), UNIQUE(namespace,owner,idem)
);
CREATE TABLE IF NOT EXISTS dialogs (
    ns text, owner text, session text, PRIMARY KEY(ns,owner,session)
);
CREATE TABLE IF NOT EXISTS messages (
    request_id uuid REFERENCES agent_requests(id), role text CHECK(role IN ('user','assistant')),
    content text NOT NULL, PRIMARY KEY(request_id,role)
);
