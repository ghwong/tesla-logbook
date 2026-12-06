-- Run this once against your TeslaMate database as the database superuser,
-- for example:
--   docker exec -i <your-teslamate-db-container> psql -U teslamate -d teslamate < setup-db-user.sql
--
-- It creates the read-only user the Logbook connects with. Change the
-- password below first, and put the same password in your .env file as
-- UI_DB_PASSWORD. The Logbook never writes to the database; this user
-- cannot change or delete anything.

CREATE USER teslamate_ui WITH PASSWORD 'change-me';
GRANT CONNECT ON DATABASE teslamate TO teslamate_ui;
GRANT USAGE ON SCHEMA public TO teslamate_ui;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO teslamate_ui;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO teslamate_ui;
