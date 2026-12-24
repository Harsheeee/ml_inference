"""Reserve maximum planned usage before standalone Python storage calls."""
from datetime import datetime, timezone
from pathlib import Path

import redis


def reserve(env, a, b):
    script = Path(__file__).with_name("internal").joinpath("registry/budget.lua").read_text()
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    with redis.Redis(password=env["REDIS_PASSWORD"], socket_timeout=3) as client:
        allowed = client.eval(script, 1, "r2:reserved:" + month, a, b,
                              env.get("R2_MONTHLY_A", "10000"),
                              env.get("R2_MONTHLY_B", "100000"))
        if allowed != 1:
            raise RuntimeError("Monthly R2 budget exhausted")
