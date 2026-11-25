-- Smart spaced repetition and daily study reminders.
-- Apply once in Supabase SQL Editor after taking a database backup.
ALTER TABLE public.user_progress
  ADD COLUMN IF NOT EXISTS last_review_at TIMESTAMPTZ;

ALTER TABLE public.users
  ADD COLUMN IF NOT EXISTS study_reminder_enabled BOOLEAN NOT NULL DEFAULT FALSE,
  ADD COLUMN IF NOT EXISTS study_reminder_time TEXT NOT NULL DEFAULT '19:00',
  ADD COLUMN IF NOT EXISTS study_reminder_timezone TEXT NOT NULL DEFAULT 'Europe/Berlin',
  ADD COLUMN IF NOT EXISTS last_reminder_date DATE;

CREATE INDEX IF NOT EXISTS user_progress_review_due_idx
  ON public.user_progress (user_id, next_review);
