SET LOCAL lock_timeout = '1s';

ALTER TABLE media_uploads VALIDATE CONSTRAINT media_uploads_visibility_check;
