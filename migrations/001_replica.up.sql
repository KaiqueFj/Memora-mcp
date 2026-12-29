CREATE TABLE workspaces (
    workspace_id uuid PRIMARY KEY,
    issuer text NOT NULL,
    subject text NOT NULL,
    enabled boolean NOT NULL DEFAULT true
);
CREATE TABLE vaults (
    vault_id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL REFERENCES workspaces,
    enabled boolean NOT NULL DEFAULT true,
    publisher bytea UNIQUE CHECK (octet_length(publisher) = 32),
    snapshot bigint NOT NULL DEFAULT 0 CHECK (snapshot >= 0),
    synced timestamptz
);
CREATE TABLE revoked_tokens (
    issuer text NOT NULL,
    jti text NOT NULL,
    PRIMARY KEY (issuer, jti)
);
CREATE TABLE receipts (
    vault_id uuid REFERENCES vaults,
    sequence bigint CHECK (sequence > 0),
    batch_id uuid NOT NULL,
    digest bytea NOT NULL CHECK (octet_length(digest) = 32),
    PRIMARY KEY (vault_id, sequence),
    UNIQUE (vault_id, batch_id)
);
CREATE TABLE documents (
    vault_id uuid REFERENCES vaults,
    doc_id uuid,
    revision bigint NOT NULL CHECK (revision > 0),
    path text,
    version text,
    modified bigint,
    body text,
    project text,
    kind text,
    tags text[],
    links text[],
    checkpoint text,
    chunk_count integer NOT NULL DEFAULT 0 CHECK (chunk_count BETWEEN 0 AND 256),
    PRIMARY KEY (vault_id, doc_id),
    UNIQUE (vault_id, path),
    UNIQUE (vault_id, doc_id, revision),
    CHECK ((body IS NULL AND path IS NULL AND version IS NULL AND chunk_count = 0)
        OR (body IS NOT NULL AND path IS NOT NULL AND version IS NOT NULL
            AND octet_length(body) <= 262144 AND length(version) = 64))
);
CREATE TABLE sections (
    vault_id uuid,
    doc_id uuid,
    revision bigint NOT NULL,
    first_line integer CHECK (first_line >= 1),
    last_line integer NOT NULL CHECK (last_line >= first_line),
    heading text NOT NULL,
    excerpt text NOT NULL,
    keywords tsvector NOT NULL,
    PRIMARY KEY (vault_id, doc_id, first_line),
    FOREIGN KEY (vault_id, doc_id, revision) REFERENCES documents (vault_id, doc_id, revision)
        ON DELETE CASCADE
);
CREATE INDEX section_keywords ON sections USING gin(keywords);
