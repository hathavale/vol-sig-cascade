-- LOCAL/TEST DB ONLY: replica of the legacy schema (from legacy/db.py init_db, final form).
-- Never run against the shared DB.
CREATE SCHEMA IF NOT EXISTS optracker;
SET search_path TO optracker;
CREATE TABLE IF NOT EXISTS optracker_contracts (
    id BIGSERIAL PRIMARY KEY, strategy TEXT NOT NULL DEFAULT '', symbol TEXT NOT NULL,
    option_type TEXT NOT NULL, strike DECIMAL NOT NULL, expiration TEXT NOT NULL,
    contract_id TEXT DEFAULT '', label TEXT NOT NULL DEFAULT '', active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(), side TEXT NOT NULL DEFAULT 'long',
    quantity DECIMAL NOT NULL DEFAULT 1, cost_basis DECIMAL);
CREATE UNIQUE INDEX IF NOT EXISTS uq_contract_leg
    ON optracker_contracts (strategy, symbol, option_type, strike, expiration);
CREATE TABLE IF NOT EXISTS optracker_snapshots (
    id BIGSERIAL PRIMARY KEY,
    contract_pk BIGINT NOT NULL REFERENCES optracker_contracts(id) ON DELETE CASCADE,
    scanned_at TIMESTAMPTZ NOT NULL, mid DECIMAL, bid DECIMAL, ask DECIMAL, volume BIGINT,
    open_interest BIGINT, source TEXT NOT NULL DEFAULT 'scan', underlying DECIMAL, sigma DECIMAL,
    sigma_iv DECIMAL, div_yield DECIMAL, rate DECIMAL);
CREATE INDEX IF NOT EXISTS idx_snap_contract_time ON optracker_snapshots (contract_pk, scanned_at);
CREATE TABLE IF NOT EXISTS optracker_holidays (holiday_date DATE PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS optracker_skew_symbols (
    symbol TEXT PRIMARY KEY, added_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS optracker_skew_snapshots (
    id BIGSERIAL PRIMARY KEY, symbol TEXT NOT NULL, captured_at TIMESTAMPTZ NOT NULL, spot DECIMAL,
    expiration TEXT, dte DECIMAL, atm_iv DECIMAL, iv25p DECIMAL, iv25c DECIMAL, rr25 DECIMAL,
    fly25 DECIMAL, slope DECIMAL, term_slope DECIMAL);
CREATE INDEX IF NOT EXISTS idx_skew_symbol_time ON optracker_skew_snapshots (symbol, captured_at);
