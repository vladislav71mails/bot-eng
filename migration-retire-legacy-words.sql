-- Retire the old dictionary only after the unified learning catalogue migration has been applied.
-- Back up Supabase before running this migration. This permanently deletes public.words.
DO $$
BEGIN
    IF to_regclass('public.learning_items') IS NULL THEN
        RAISE EXCEPTION 'public.learning_items does not exist. Apply migration-learning-catalogue.sql first.';
    END IF;
END $$;

DROP TABLE IF EXISTS public.words CASCADE;
