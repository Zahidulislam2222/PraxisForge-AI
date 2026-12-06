-- Hosted inference spend ledger. A call reserves its worst-case cost before it
-- starts; the reservation is settled to actual token cost afterwards, or kept
-- at the worst case when the provider reports no usage.
CREATE TABLE inference_spend(
  id uuid PRIMARY KEY,
  task_id uuid REFERENCES tasks(id),
  purpose text NOT NULL CHECK (purpose IN ('workflow','assistant','evaluation')),
  profile text NOT NULL,
  model text NOT NULL,
  reserved_usd numeric(12,6) NOT NULL CHECK (reserved_usd >= 0),
  actual_usd numeric(12,6) CHECK (actual_usd >= 0),
  input_tokens integer CHECK (input_tokens >= 0),
  output_tokens integer CHECK (output_tokens >= 0),
  status text NOT NULL CHECK (status IN ('reserved','settled')),
  created_at timestamptz NOT NULL DEFAULT now(),
  settled_at timestamptz
);
CREATE INDEX inference_spend_created ON inference_spend(created_at);
