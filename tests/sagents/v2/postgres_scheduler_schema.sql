CREATE TABLE "test_session_scheduler_work" (
  queue_id text NOT NULL DEFAULT 'default',
  idempotency_key text NOT NULL DEFAULT NULL,
  work_id text NOT NULL DEFAULT NULL,
  run_id text NOT NULL DEFAULT NULL,
  tenant_id text DEFAULT NULL,
  dispatch_priority integer NOT NULL DEFAULT 0,
  available_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
  attempt integer NOT NULL DEFAULT 1,
  payload jsonb NOT NULL DEFAULT NULL,
  lease_id text DEFAULT NULL,
  worker_id text DEFAULT NULL,
  fence bigint NOT NULL DEFAULT 0,
  acquired_at timestamptz DEFAULT NULL,
  expires_at timestamptz DEFAULT NULL,
  terminal_at timestamptz DEFAULT NULL,
  cancelled boolean NOT NULL DEFAULT false,
  PRIMARY KEY (queue_id, idempotency_key)
);
COMMENT ON TABLE "test_session_scheduler_work" IS '共享调度任务、当前租约及有界幂等回执';
COMMENT ON COLUMN "test_session_scheduler_work".queue_id IS '调度队列标识';
COMMENT ON COLUMN "test_session_scheduler_work".idempotency_key IS '提交或恢复请求的幂等键';
COMMENT ON COLUMN "test_session_scheduler_work".work_id IS '同一运行任务的稳定标识';
COMMENT ON COLUMN "test_session_scheduler_work".run_id IS '可执行运行的标识';
COMMENT ON COLUMN "test_session_scheduler_work".tenant_id IS '限流租户，可空';
COMMENT ON COLUMN "test_session_scheduler_work".dispatch_priority IS '领取优先级，数值越高越优先';
COMMENT ON COLUMN "test_session_scheduler_work".available_at IS '允许领取的最早时间';
COMMENT ON COLUMN "test_session_scheduler_work".attempt IS '当前运行尝试次数';
COMMENT ON COLUMN "test_session_scheduler_work".payload IS '可恢复的任务请求';
COMMENT ON COLUMN "test_session_scheduler_work".lease_id IS '当前租约标识，空值表示待领取或已结束';
COMMENT ON COLUMN "test_session_scheduler_work".worker_id IS '当前租约持有节点，未领取时为空';
COMMENT ON COLUMN "test_session_scheduler_work".fence IS '用于拒绝旧租约写入的单调令牌';
COMMENT ON COLUMN "test_session_scheduler_work".acquired_at IS '当前租约的取得时间，未领取时为空';
COMMENT ON COLUMN "test_session_scheduler_work".expires_at IS '当前租约的到期时间，未领取时为空';
COMMENT ON COLUMN "test_session_scheduler_work".terminal_at IS '任务终止时间，待领取或执行中为空';
COMMENT ON COLUMN "test_session_scheduler_work".cancelled IS '调度已取消且不得从旧的排队意图恢复';
CREATE UNIQUE INDEX test_session_scheduler_active_work ON "test_session_scheduler_work" (queue_id, work_id)
  WHERE terminal_at IS NULL;
CREATE INDEX test_session_scheduler_ready ON "test_session_scheduler_work" (queue_id, dispatch_priority DESC, available_at, work_id)
  WHERE terminal_at IS NULL;
CREATE INDEX test_session_scheduler_expiry ON "test_session_scheduler_work" (expires_at)
  WHERE terminal_at IS NULL AND expires_at IS NOT NULL;
CREATE INDEX test_session_scheduler_terminal ON "test_session_scheduler_work" (queue_id, terminal_at DESC, idempotency_key)
  WHERE terminal_at IS NOT NULL;
