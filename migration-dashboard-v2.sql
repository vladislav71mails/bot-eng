-- Vocabulary dashboard v2. Run once in Supabase SQL Editor.
-- Safe for existing rows: adds the fields only when they are missing.
ALTER TABLE public.words
  ADD COLUMN IF NOT EXISTS example_translation TEXT NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS category TEXT NOT NULL DEFAULT 'general';

-- Non-unique index accelerates category filtering and normalized phrase lookups.
CREATE INDEX IF NOT EXISTS words_category_idx ON public.words (category);
CREATE INDEX IF NOT EXISTS words_phrase_normalized_idx ON public.words (lower(btrim(phrase)));

-- Duplicate prevention is enforced by the panel before inserts/imports.
-- This migration deliberately does not delete or rewrite existing vocabulary.
