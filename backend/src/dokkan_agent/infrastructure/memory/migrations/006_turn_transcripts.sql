CREATE TABLE IF NOT EXISTS agent_turn_transcripts (
    session_id TEXT NOT NULL,
    turn_index INTEGER NOT NULL,
    topic_id TEXT,
    transcript_json TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    PRIMARY KEY (session_id, turn_index),
    FOREIGN KEY (session_id) REFERENCES conversation_sessions(session_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_turn_transcripts_topic ON agent_turn_transcripts(session_id, topic_id, turn_index DESC);
