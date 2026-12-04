CREATE TABLE IF NOT EXISTS index_outlook_jobs (
    job_id CHAR(32) NOT NULL,
    user_id VARCHAR(64) NOT NULL,
    symbol VARCHAR(24) NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'queued',
    fingerprint CHAR(64) DEFAULT NULL,
    report_id VARCHAR(191) DEFAULT NULL,
    error_message VARCHAR(512) DEFAULT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    PRIMARY KEY (job_id),
    KEY idx_index_outlook_latest (user_id, symbol, created_at),
    KEY idx_index_outlook_inputs (user_id, symbol, fingerprint)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
