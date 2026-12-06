-- Public assistant rate limiting. Stores only a hashed caller key and a time;
-- never the question. Rows older than the limit window are deleted on write.
CREATE TABLE assistant_requests(
  key text NOT NULL,
  happened_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX assistant_requests_key ON assistant_requests(key, happened_at);
