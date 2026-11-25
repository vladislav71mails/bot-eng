-- Vocabulary dashboard v2. Run once in Supabase SQL Editor.
-- Safe for existing rows: adds fields only when they are missing.
ALTER TABLE public.words
  ADD COLUMN IF NOT EXISTS example_translation TEXT NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS category TEXT NOT NULL DEFAULT 'general';

CREATE INDEX IF NOT EXISTS words_category_idx ON public.words (category);
CREATE INDEX IF NOT EXISTS words_phrase_normalized_idx
  ON public.words (lower(regexp_replace(btrim(phrase), '\s+', ' ', 'g')));

-- Add a database-level guard when the existing data is already duplicate-free.
-- Existing duplicate rows are never deleted automatically.
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
    FROM public.words
    GROUP BY lower(regexp_replace(btrim(phrase), '\s+', ' ', 'g'))
    HAVING count(*) > 1
  ) THEN
    CREATE UNIQUE INDEX IF NOT EXISTS words_phrase_unique_normalized_idx
      ON public.words (lower(regexp_replace(btrim(phrase), '\s+', ' ', 'g')));
  ELSE
    RAISE NOTICE 'Existing duplicate phrases found. Resolve them manually, then rerun this migration to enable the unique index.';
  END IF;
END $$;
