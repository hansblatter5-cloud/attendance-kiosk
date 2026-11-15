-- Attendance kiosk schema (PostgreSQL 13+). Run: psql "$DATABASE_URL" -f schema.sql
BEGIN;

CREATE TYPE user_role AS ENUM ('worker', 'manager', 'kiosk');
CREATE TYPE verification_method AS ENUM ('qr', 'pin', 'manual');   -- 'manual' = manager override
CREATE TYPE attendance_status AS ENUM ('on_time', 'late');

CREATE TABLE departments (
    id   SERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE shifts (
    id                 SERIAL PRIMARY KEY,
    name               TEXT NOT NULL,
    start_time         TIME NOT NULL,
    end_time           TIME NOT NULL,
    late_grace_minutes INT  NOT NULL DEFAULT 10 CHECK (late_grace_minutes >= 0),
    CHECK (end_time > start_time)            -- same-day shifts only
);

CREATE TABLE users (
    id            BIGSERIAL PRIMARY KEY,
    name          TEXT NOT NULL,
    email         TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role          user_role NOT NULL DEFAULT 'worker',
    department_id INT REFERENCES departments(id) ON DELETE SET NULL,
    shift_id      INT REFERENCES shifts(id)      ON DELETE SET NULL,
    is_active     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX users_email_uq ON users (lower(email));

CREATE TABLE attendance_logs (
    id                  BIGSERIAL PRIMARY KEY,
    user_id             BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    shift_id            INT    NOT NULL REFERENCES shifts(id),
    shift_date          DATE   NOT NULL,
    check_in_time       TIMESTAMPTZ NOT NULL,
    check_out_time      TIMESTAMPTZ,
    verification_method verification_method NOT NULL,
    status              attendance_status   NOT NULL,
    CHECK (check_out_time IS NULL OR check_out_time > check_in_time),
    -- hard guarantee against duplicate check-ins for one worker in one shift window
    UNIQUE (user_id, shift_id, shift_date)
);
CREATE INDEX attendance_logs_date_idx ON attendance_logs (shift_date);

-- One row per (worker, 45s window): a kiosk code can be used once per worker (replay protection)
CREATE TABLE token_uses (
    user_id      BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    window_index BIGINT NOT NULL,
    used_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, window_index)
);

-- Immutable trail of manager corrections
CREATE TABLE audit_overrides (
    id          BIGSERIAL PRIMARY KEY,
    log_id      BIGINT REFERENCES attendance_logs(id) ON DELETE SET NULL,
    user_id     BIGINT NOT NULL REFERENCES users(id),
    manager_id  BIGINT NOT NULL REFERENCES users(id),
    shift_date  DATE   NOT NULL,
    old_values  JSONB,
    new_values  JSONB,
    reason      TEXT   NOT NULL CHECK (length(reason) >= 5),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX audit_overrides_user_date_idx ON audit_overrides (user_id, shift_date);

COMMIT;
