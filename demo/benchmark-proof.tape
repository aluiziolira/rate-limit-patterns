# @title: Benchmark Proof
# @description: Live run of the rate-limit-patterns benchmark suite:
#   in-process latency, Redis Lua latency, and an exact shared-quota check
#   across two clients in one process. Regenerate with `make demo-gif` (requires
#   vhs, docker, and an installed .venv).

Output docs/assets/benchmark-proof.gif

Require docker

Set Shell "bash"
Set FontSize 14
Set Width 1200
Set Height 920
Set Theme "Catppuccin Mocha"
Set TypingSpeed 30ms
Set Padding 14
Set WindowBar Colorful
Set BorderRadius 8
Set Framerate 24

# --- hidden setup: venv + Redis (db 15, same as the test suite) ---
Hide
Type "source .venv/bin/activate && docker compose up -d redis && sleep 2 && clear"
Enter
Sleep 5s
Show

# --- 1/3: in-process latency ---
Type "# [1/3] In-process latency — 3 algorithms, up to 5,000 sequential calls each"
Enter
Sleep 800ms
Type "python -m benchmarks.scenarios.latency"
Enter
Sleep 7s

Hide
Type "clear"
Enter
Show

# --- 2/3: Redis Lua latency ---
Type "# [2/3] Redis latency — atomic Lua checks, up to 250 concurrent calls on one key"
Enter
Sleep 800ms
Type "REDIS_URL=redis://localhost:6379/15 python -m benchmarks.scenarios.redis_latency"
Enter
Sleep 7s

Hide
Type "clear"
Enter
Show

# --- 3/3: shared quota ---
Type "# [3/3] Shared quota — 2 Redis clients in one process, one limit of 100"
Enter
Sleep 800ms
Type "REDIS_URL=redis://localhost:6379/15 python -m benchmarks.scenarios.multi_instance"
Enter
Sleep 10s
