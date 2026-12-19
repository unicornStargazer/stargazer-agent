CREATE TABLE IF NOT EXISTS conversation_calc_states (
    session_id TEXT PRIMARY KEY NOT NULL,
    state_json TEXT NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    FOREIGN KEY (session_id) REFERENCES conversation_sessions(session_id) ON DELETE CASCADE
);
