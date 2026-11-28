ALTER TABLE alert_config
    ADD COLUMN flashcat_channel_id VARCHAR(64) DEFAULT NULL COMMENT 'Flashcat电话协作空间ID' AFTER flashcat_schedule_id;
