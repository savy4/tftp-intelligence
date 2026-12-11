-- 009: GDELT news search source type, and EFF Atlas of Surveillance reference data.
ALTER TABLE sources DROP CONSTRAINT sources_source_type_check;
ALTER TABLE sources ADD CONSTRAINT sources_source_type_check CHECK (source_type IN (
    'x_account', 'x_search', 'rss', 'webpage', 'q4_press_api', 'sec_edgar',
    'federal_register_api', 'usaspending_api', 'sam_gov_api', 'congress_gov_api',
    'legistar_api', 'gdelt_api', 'muckrock_api', 'other'));

-- Replaced in full on each weekly refresh. Reference only, never a score input.
CREATE TABLE atlas_entries (
    id          bigserial PRIMARY KEY,
    agency      text NOT NULL,
    city        text NOT NULL DEFAULT '',
    county      text NOT NULL DEFAULT '',
    state       text NOT NULL DEFAULT '',
    technology  text NOT NULL,
    vendor      text NOT NULL DEFAULT ''
);
CREATE INDEX atlas_entries_place_idx ON atlas_entries (state, lower(city));
