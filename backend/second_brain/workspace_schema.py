"""Additive schema: derived knowledge never mutates the source archive."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_projects (
 id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS memory_aliases (
 alias TEXT PRIMARY KEY COLLATE NOCASE, project_id TEXT NOT NULL REFERENCES memory_projects(id));
CREATE TABLE IF NOT EXISTS memory_cards (
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES memory_projects(id),
 kind TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'candidate',
 reviewed_signature TEXT NOT NULL DEFAULT '', reviewed_at TEXT, due_date TEXT,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS memory_cards_project ON memory_cards(project_id,kind,status);
CREATE INDEX IF NOT EXISTS memory_cards_updated ON memory_cards(updated_at DESC,id);
CREATE INDEX IF NOT EXISTS memory_cards_status_updated ON memory_cards(status,updated_at DESC,id);
CREATE TABLE IF NOT EXISTS memory_evidence (
 card_id TEXT NOT NULL REFERENCES memory_cards(id), record_id TEXT NOT NULL,
 revision TEXT NOT NULL, position INTEGER NOT NULL, quote TEXT NOT NULL, event_at TEXT,
 PRIMARY KEY(card_id,record_id,revision,position));
CREATE INDEX IF NOT EXISTS memory_evidence_record ON memory_evidence(record_id,revision);
CREATE TABLE IF NOT EXISTS memory_extracted (
 record_id TEXT PRIMARY KEY, revision TEXT NOT NULL, extractor TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS memory_semantic_evidence (
 card_id TEXT NOT NULL REFERENCES memory_cards(id), record_id TEXT NOT NULL, revision TEXT NOT NULL,
 position INTEGER NOT NULL, quote_hash TEXT NOT NULL, model TEXT NOT NULL, prompt_version TEXT NOT NULL,
 created_at TEXT NOT NULL, PRIMARY KEY(card_id,record_id,revision,position,quote_hash));
CREATE TABLE IF NOT EXISTS memory_reviews (
 id INTEGER PRIMARY KEY AUTOINCREMENT, card_id TEXT NOT NULL, at TEXT NOT NULL,
 status TEXT NOT NULL, evidence_signature TEXT NOT NULL, note TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS memory_relations (
 id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES memory_cards(id),
 target_id TEXT NOT NULL REFERENCES memory_cards(id), kind TEXT NOT NULL,
 source_signature TEXT NOT NULL, target_signature TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(source_id,target_id,kind));
CREATE TABLE IF NOT EXISTS memory_manual_cards (card_id TEXT PRIMARY KEY REFERENCES memory_cards(id));
CREATE TABLE IF NOT EXISTS memory_evidence_exclusions (
 card_id TEXT NOT NULL, record_id TEXT NOT NULL, revision TEXT NOT NULL, position INTEGER NOT NULL,
 reason TEXT NOT NULL, PRIMARY KEY(card_id,record_id,revision,position));
CREATE TABLE IF NOT EXISTS memory_card_keys (
 project_id TEXT NOT NULL, kind TEXT NOT NULL, text_key TEXT NOT NULL,
 card_id TEXT NOT NULL REFERENCES memory_cards(id), PRIMARY KEY(project_id,kind,text_key));
CREATE INDEX IF NOT EXISTS memory_card_keys_card ON memory_card_keys(card_id);
CREATE TABLE IF NOT EXISTS memory_card_redirects (
 from_id TEXT PRIMARY KEY REFERENCES memory_cards(id), to_id TEXT NOT NULL REFERENCES memory_cards(id));
CREATE TABLE IF NOT EXISTS memory_project_merges (
 id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT NOT NULL, target_id TEXT NOT NULL,
 at TEXT NOT NULL, moved INTEGER NOT NULL, combined INTEGER NOT NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS memory_card_fts USING fts5(
 id UNINDEXED, text, tokenize='unicode61 remove_diacritics 2');
"""
