-- Старые задания сохраняют прежние имена карточек.
ALTER TABLE jobs ADD COLUMN document_type text NOT NULL DEFAULT '';
ALTER TABLE jobs ALTER COLUMN document_type DROP DEFAULT;
ALTER TABLE cards ALTER COLUMN crop_relative_path DROP NOT NULL;
