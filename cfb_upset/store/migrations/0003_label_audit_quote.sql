-- P6.5/P6.6: blinded adjudications must carry the quoted passage that justifies
-- them (§8.5, R30). 0001 stored the adjudication and evidence ids but not the
-- quote; NOT_HOLD is only credible when it cites a contradicting passage.
--
-- SQLite has no "ADD COLUMN IF NOT EXISTS", so keep this migration to a single
-- safe ALTER; the runner records the version exactly once.

ALTER TABLE label_audits ADD COLUMN quote TEXT;
