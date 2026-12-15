-- Residents from the population polygons (an ArcGIS population layer, downloaded by hand:
-- python run_1_extraction.py --population). Stage 3 (src/s3_mergers/population.py) works them
-- out by area weighting: each overlapping polygon's population x (overlap area / its area).
--
--   nearby_context.residents_500m  about how many people live within 500 m of the restaurant's pin
--   area.residents                 about how many people live in the section
--
-- area.population_density (people per km², already in the table and empty until now) is filled
-- by the same load. Empty means unknown (no population data), never 0. Stage 7 leaves all three
-- out until this migration is run.
BEGIN;

ALTER TABLE public.nearby_context
    ADD COLUMN residents_500m integer CHECK (residents_500m >= 0);
ALTER TABLE public.area
    ADD COLUMN residents integer CHECK (residents >= 0);

COMMIT;
