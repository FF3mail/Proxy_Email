-- Issue #292 / REB-6 / DAT-23: subject_templates for inbound auto-reply passthrough.
-- Idempotent: CREATE TABLE IF NOT EXISTS + seed rows via ON DUPLICATE KEY.

CREATE TABLE IF NOT EXISTS subject_templates (
    template VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    PRIMARY KEY (template)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Upgrade installs that created the table with a case-insensitive key (DAT-23).
ALTER TABLE subject_templates
    MODIFY template VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL;

INSERT INTO subject_templates (template) VALUES
    ('Re:'),
    ('RE:'),
    ('Re_'),
    ('Re :'),
    ('RE :')
ON DUPLICATE KEY UPDATE template = VALUES(template);
