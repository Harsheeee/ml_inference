# EC2 CPU inference benchmark

On 29 December 2026, one On-Demand t3.small in Mumbai (ap-south-1) processed 3,850,588 samples across 942,910 batches. All outputs matched. Increasing batch size from 1 to 8 raised throughput 6.46×.

| Batch size | Samples/s | p50 µs | p95 µs | p99 µs | Max ms |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 22,914.40 | 15.328 | 21.011 | 29.407 | 58.54 |
| 4 | 85,628.53 | 16.842 | 18.642 | 28.757 | 52.34 |
| 8 | 148,051.82 | 18.941 | 24.620 | 32.767 | 54.35 |

Each latency measures one synchronous call to `Engine.run` on an already constructed batch. The first single-sample call, including model initialization, took 104.283 ms. Occasional calls took over 50 ms, so p99 understates the worst observed delays.

## Method

The worker used standard CPU credits, Ubuntu 24.04, Python 3.12.3 and ONNX Runtime 1.22.1 with CPUExecutionProvider. The in-memory `demo/cpu-double` model adds a three-element vector to itself. Each batch used inputs [i, -7, 0.5] with i starting at zero. Every prediction was checked against [2i, -14, 1].

One process warmed up each batch size for 200 calls and measured it once for 15 seconds. Throughput includes output checks and loop overhead. Nearest-rank latency percentiles exclude output comparison. These short runs exclude provisioning, HTTP, the queue, batch formation, R2 and network transit. They cannot establish sustained API throughput or performance on larger models.

See the [raw measurements](aws_cpu_engine.json).
