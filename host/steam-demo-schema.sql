-- Unobserved until a verified Steam listing arrives. Existing rows stay untouched.
ALTER TABLE store_details ADD COLUMN IF NOT EXISTS has_demo BOOLEAN NULL DEFAULT NULL, ALGORITHM=INSTANT;
