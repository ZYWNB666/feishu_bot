-- 每个已校准的规则、租户和 endpoint 共用一轮电话升级，跨群、跨进程持久化。
CREATE TABLE IF NOT EXISTS alert_ttft_phone_episode (
    rule_uid VARCHAR(64) NOT NULL,
    tenant VARCHAR(128) NOT NULL,
    ep VARCHAR(128) NOT NULL,
    episode JSON NOT NULL,
    PRIMARY KEY (rule_uid, tenant, ep)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
