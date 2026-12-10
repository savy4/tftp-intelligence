-- 003: allow investor-relations press release feeds (Q4-hosted IR sites such as Palantir's).
ALTER TABLE sources DROP CONSTRAINT sources_source_type_check;
ALTER TABLE sources ADD CONSTRAINT sources_source_type_check CHECK (source_type IN (
    'x_account', 'x_search', 'rss', 'webpage', 'q4_press_api', 'sec_edgar',
    'federal_register_api', 'usaspending_api', 'sam_gov_api', 'congress_gov_api',
    'legistar_api', 'other'));
