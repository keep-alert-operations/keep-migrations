-- Notes the user asked the assistant to remember (REV-83), after REV-82's memory (0073).
-- Checks are replaced, not rows: every stored word, choice and style already satisfies
-- them. A note is always told, so the review service, which may write learned items only,
-- can't store one.
ALTER TABLE assistant_memory
 DROP CONSTRAINT assistant_memory_area_check,
 ADD CONSTRAINT assistant_memory_area_check CHECK (area IN ('words','usual','style','notes')),
 ADD CONSTRAINT assistant_memory_notes_told CHECK (area <> 'notes' OR source = 'told');
