CREATE TABLE IF NOT EXISTS contact_requests (
  id INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  email TEXT NOT NULL,
  message TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'replied', 'closed')),
  notified_at TEXT
);

CREATE INDEX IF NOT EXISTS contact_created_at ON contact_requests(created_at);
