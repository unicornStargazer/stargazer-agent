CREATE TABLE IF NOT EXISTS agent_turn_traces (
    session_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    turn_index INTEGER NOT NULL,
    trace_json TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    PRIMARY KEY (session_id, request_id),
    FOREIGN KEY (session_id) REFERENCES conversation_sessions(session_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_turn_traces_session ON agent_turn_traces(session_id, created_at_ms DESC);
CREATE INDEX IF NOT EXISTS idx_turn_traces_request ON agent_turn_traces(request_id, created_at_ms DESC);
