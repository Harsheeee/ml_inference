# How a prediction travels through the system

The laptop runs the control plane. It owns admission, scheduling, credentials and job state. Workers execute ONNX models. Only the optional EC2 worker moves to AWS, so the laptop and its connection must stay online throughout a cloud session.

## From request to result

```mermaid
sequenceDiagram
    participant C as Client
    participant A as Go API
    participant Q as RabbitMQ
    participant R as Redis
    participant W as EC2 CPU worker
    C->>A: POST /v1/models/demo/cpu-double/predict
    A->>R: Check limits and record job ownership
    A->>Q: Publish with routing key infer.cpu.remote
    A-->>C: 202 and job_id
    W->>A: Pull via authenticated HTTPS relay
    A->>Q: Fetch from cpu.remote
    A->>R: Claim a time-limited lease
    A-->>W: Batch and lease identifiers
    W->>W: Run ONNX Runtime
    W->>A: Complete via relay
    A->>R: Validate lease, save result and notify waiters
    C->>A: GET /v1/jobs/{job_id}
    A-->>C: completed and result
```

1. **Authenticate.** [Account handlers](../internal/account) verify email codes through SMTP, issue access and refresh tokens and manage API keys. The API accepts an access token or an application key for predictions.
2. **Resolve.** The [registry](../internal/registry) checks visibility and resolves the latest ready model version. Built-in demos use predefined routes. The caller supplies inputs and cannot override the model's hardware tier.
3. **Admit.** The [broker](../internal/broker) checks rate limits and queue pressure. When online admission is enabled, it also requires a consumer or heartbeat on the selected tier. A rejected request can return 429 with `Retry-After`.
4. **Execute.** The Python [engine](../worker/engine.py) groups compatible inputs, runs inference and separates the outputs by job. The local worker consumes AMQP directly. Remote workers initiate outbound HTTPS requests to the relay.
5. **Return.** The submitting account can poll the job ID. With `?sync=true`, Redis notifications wake a waiting HTTP request. If the result takes longer than 15 seconds, keep the ID from the 202 response and poll. Terminal results expire after five minutes.

## State and recovery

| Component | Responsibility |
| --- | --- |
| PostgreSQL | Accounts, sessions, key records, model metadata, versions and historical job metrics |
| Redis | Rate limits, heartbeats, remote leases, short-lived job state, completion notifications and pending metrics |
| RabbitMQ | Durable tier queues bound to `inference.exchange` and exhausted deliveries in `inference.dlq` |
| Cloudflare R2 | Optional model files. Publishers upload with presigned URLs. Workers fetch weights on cache misses. |

The local worker acknowledges deliveries through RabbitMQ. Remote workers pull up to eight jobs and renew leases every eight seconds. The [lease bridge](../internal/leases/bridge.go) expires a lease after 30 seconds without renewal or 15 minutes total. A sweeper runs every five seconds. It retries on the same tier, rejects stale completions and sends exhausted jobs to the dead-letter queue after three retries. Delivery is at least once. Keep inference free of external side effects.

## AWS session boundary

[Terraform](../infra/aws-cpu/main.tf) prepares the outbound security group and a role with permission to terminate tagged instances. The local [controller](../aws_worker.py) reads the private metrics endpoint and launches at most one worker per armed run. A queued prediction alone cannot start EC2.

The instance receives a small worker bundle and a one-use enrollment code. [The relay](../worker/gateway.py) exchanges the code for a session token, pins requests to `cpu.remote` and limits download requests to assigned versions. The permanent worker secret, database credentials and AWS profile stay off the instance. The guest initiates all connections.

The controller requests termination on completion, timeout or failure. Guest shutdown and a one-time EventBridge Scheduler action provide backups. Follow the [operator guide](aws-cpu-design.md) to verify cleanup after each run.

## Two views of latency

Prometheus scrapes the private Go listener on port 9108. Grafana displays operator metrics including HTTP latency, queue depth and worker activity. A fast 202 means the API accepted a job quickly.

The [owner analytics endpoints](API.md#owner-analytics) read persisted terminal jobs. Their latency includes queueing, retries and inference. Use these percentiles when evaluating what model callers experience. Metrics can lag while the API flushes Redis records to PostgreSQL and cached queries expire.
