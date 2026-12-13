-- Repair delete relationships on databases created by earlier versions.
-- Run once in Supabase SQL Editor after migration-learning-progress.sql.
BEGIN;

ALTER TABLE public.user_item_progress
    DROP CONSTRAINT IF EXISTS user_item_progress_item_id_fkey;
ALTER TABLE public.user_item_progress
    ADD CONSTRAINT user_item_progress_item_id_fkey
    FOREIGN KEY (item_id) REFERENCES public.learning_items(id) ON DELETE CASCADE;

ALTER TABLE public.answer_events
    DROP CONSTRAINT IF EXISTS answer_events_item_id_fkey;
ALTER TABLE public.answer_events
    ADD CONSTRAINT answer_events_item_id_fkey
    FOREIGN KEY (item_id) REFERENCES public.learning_items(id) ON DELETE CASCADE;

ALTER TABLE public.learning_sessions
    DROP CONSTRAINT IF EXISTS learning_sessions_current_item_id_fkey;
ALTER TABLE public.learning_sessions
    ADD CONSTRAINT learning_sessions_current_item_id_fkey
    FOREIGN KEY (current_item_id) REFERENCES public.learning_items(id) ON DELETE SET NULL;

ALTER TABLE public.exam_attempts
    DROP CONSTRAINT IF EXISTS exam_attempts_session_id_fkey;
ALTER TABLE public.exam_attempts
    ADD CONSTRAINT exam_attempts_session_id_fkey
    FOREIGN KEY (session_id) REFERENCES public.learning_sessions(id) ON DELETE SET NULL;

COMMIT;
