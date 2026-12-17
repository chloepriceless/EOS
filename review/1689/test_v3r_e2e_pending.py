import pytest
from test_requestfixtures import fake_measurement_fixture  # noqa
from harness import closed_loop, floor_cfg

def issue(t): return 0.000165 if t.hour < 5 else 0.000265

@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [frozenset(), frozenset({4})])
async def test_pending(config_eos, fake_measurement, restart):
    loop = await closed_loop(config_eos, day="2026-11-20", start_hour=6, hours=8, soc0=70.0,
                             battery=floor_cfg("05:00", 19), price=issue, load_w=lambda t: 625.0,
                             disturb=lambda k, e: e - 0.6, interval=900, restart_at=restart)
    print("\nrestart", set(restart), [(r.t[11:16], round(r.soc, 2), None if r.floor is None else round(r.floor, 2)) for r in loop.runs])
