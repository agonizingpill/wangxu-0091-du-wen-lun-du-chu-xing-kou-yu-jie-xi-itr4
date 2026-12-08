-- 013_handover_chain.sql
-- 交班回读：一条原始出行问句对应一条线性补问链；
-- 样本台账与补码头记录台账支撑“重跑/续跑不新增样本”和历史快照留痕。

-- 同一澄清节点至多接受一条补码头子问句，保证一条原问句只有一条现行结果链。
CREATE UNIQUE INDEX IF NOT EXISTS ferry_inquiries_one_child_per_parent
    ON ferry_inquiries (previous_id)
    WHERE previous_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ferry_inquiries_previous_id_idx
    ON ferry_inquiries (previous_id);

-- 待澄清队列只关心“仍是链尾、尚未被补问”的 clarify 节点。
CREATE INDEX IF NOT EXISTS ferry_inquiries_clarify_tail_idx
    ON ferry_inquiries (state, id)
    WHERE state = 'clarify';

-- 300 条原问句的稳定样本台账：sample_key 是业务编号，不是话术哈希；
-- 两位旅客说同样的话拥有不同 sample_key / passenger_ref，仍算两条。
CREATE TABLE IF NOT EXISTS handover_sample_registry (
    sample_key text PRIMARY KEY,
    passenger_ref text NOT NULL,
    root_inquiry_id bigint NOT NULL UNIQUE REFERENCES ferry_inquiries(id),
    utterance text NOT NULL,
    service_day date NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 补码头记录（补问经过）台账：每条记录稳定编号，重跑/续跑按编号幂等。
-- arrived_at 是补问记录的业务到达时间（可能晚于批次），ingested_at 是入库时间；
-- 晚到记录只追加新链节，绝不改写既有原问句快照或已生成的历史报告快照。
CREATE TABLE IF NOT EXISTS handover_supplement_registry (
    supplement_key text PRIMARY KEY,
    sample_key text NOT NULL REFERENCES handover_sample_registry(sample_key),
    round_no smallint NOT NULL CHECK (round_no BETWEEN 1 AND 8),
    wave text NOT NULL CHECK (wave IN ('first', 'late')),
    target_inquiry_id bigint NOT NULL REFERENCES ferry_inquiries(id),
    child_inquiry_id bigint NOT NULL UNIQUE REFERENCES ferry_inquiries(id),
    departure text REFERENCES ferry_docks(code),
    arrival text REFERENCES ferry_docks(code),
    arrived_at timestamptz NOT NULL,
    ingested_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (sample_key, round_no)
);
CREATE INDEX IF NOT EXISTS handover_supplement_sample_idx
    ON handover_supplement_registry (sample_key);
CREATE INDEX IF NOT EXISTS handover_supplement_wave_idx
    ON handover_supplement_registry (wave);
