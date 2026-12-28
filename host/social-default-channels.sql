-- Shared website catalog. Membership and user overrides are separate concerns.
CREATE TABLE IF NOT EXISTS social_default_channels (
    platform VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    id VARCHAR(128) COLLATE utf8mb4_uca1400_as_ci NOT NULL,
    name VARCHAR(255) NOT NULL,
    subscriber_count BIGINT UNSIGNED NULL,
    total_videos BIGINT UNSIGNED NULL,
    icon_url VARCHAR(2048) NULL,
    source_run BIGINT UNSIGNED NOT NULL,
    observed_at DATETIME NOT NULL COMMENT 'Collection start, UTC',
    PRIMARY KEY (platform, id),
    KEY by_subscribers (platform, subscriber_count, id),
    KEY by_name (platform, name, id),
    KEY by_run (platform, source_run)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
