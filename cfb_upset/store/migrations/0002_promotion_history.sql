-- P6.4: append-only promotion history.
--
-- ``validated_preconditions`` keeps the current status per spec (upsert), while
-- every validate run appends one row per spec here so a promotion decision is
-- never destroyed by a later run.

CREATE TABLE IF NOT EXISTS promotion_history (
    run_id          TEXT NOT NULL,
    spec_id         TEXT NOT NULL,
    spec_version    INTEGER NOT NULL CHECK (spec_version >= 1),
    status          TEXT NOT NULL,
    acceptance_json TEXT NOT NULL,
    effect_json     TEXT NOT NULL,
    citations_json  TEXT NOT NULL,
    reason          TEXT NOT NULL,
    computed_at     TEXT NOT NULL,
    PRIMARY KEY (run_id, spec_id)
);

CREATE INDEX IF NOT EXISTS idx_promotion_history_spec
    ON promotion_history (spec_id, spec_version, computed_at);
