-- Z.ai Start Plan (app/zai_start.py). Additive.
-- zai_links: a user's ZCode account (signed in to Z.ai through ZCode's CLI
--   flow): the JWT, Fernet-encrypted, its expiry and the last balance read
--   (JSON). Times are Unix seconds.
-- zai_promos: free-token plans the background check found (billing/preview,
--   in-app promos, the standing Start Plan offer), one row per plan id.
-- zai_claims: one row per user and plan: claimed, already (claimed
--   elsewhere) or failed, with Z.ai's message.
CREATE TABLE IF NOT EXISTS zai_links (
  user_id BIGINT(20) NOT NULL,
  zcode_user_id VARCHAR(128) NOT NULL,
  email VARCHAR(200) NOT NULL DEFAULT '',
  jwt LONGTEXT NOT NULL,
  jwt_expires_at DOUBLE DEFAULT NULL,
  balance LONGTEXT DEFAULT NULL,
  balance_at DOUBLE DEFAULT NULL,
  claimable LONGTEXT DEFAULT NULL,
  linked_at DOUBLE NOT NULL,
  error VARCHAR(300) NOT NULL DEFAULT '',
  PRIMARY KEY (user_id),
  KEY zai_links_zcode_user (zcode_user_id),
  CONSTRAINT zai_links_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE IF NOT EXISTS zai_promos (
  plan_id VARCHAR(128) NOT NULL,
  name VARCHAR(120) NOT NULL DEFAULT '',
  description VARCHAR(500) NOT NULL DEFAULT '',
  entitlements LONGTEXT NOT NULL,
  source VARCHAR(16) NOT NULL DEFAULT '',
  priority INT(11) NOT NULL DEFAULT 0,
  first_seen DOUBLE NOT NULL,
  last_seen DOUBLE NOT NULL,
  active TINYINT(1) NOT NULL DEFAULT 1,
  PRIMARY KEY (plan_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE IF NOT EXISTS zai_claims (
  user_id BIGINT(20) NOT NULL,
  plan_id VARCHAR(128) NOT NULL,
  status VARCHAR(16) NOT NULL,
  message VARCHAR(500) NOT NULL DEFAULT '',
  created_at DOUBLE NOT NULL,
  PRIMARY KEY (user_id, plan_id),
  CONSTRAINT zai_claims_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;
