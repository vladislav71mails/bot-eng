-- Supabase migration: run once, safe to repeat.
ALTER TABLE words ADD COLUMN IF NOT EXISTS example_translation TEXT DEFAULT '';
INSERT INTO words (phrase, transcription, translation, example, example_translation, category) VALUES
('make sense', 'мэйк сенс', 'иметь смысл, быть логичным, быть понятным', 'That actually makes a lot of sense.', 'Это действительно имеет смысл.', 'everyday'),
('screw up', 'скру ап', 'накосячить, всё испортить, допустить ошибку', 'Don''t screw this up, it''s important.', 'Не облажайся, это важно.', 'everyday') ON CONFLICT (phrase) DO NOTHING;
