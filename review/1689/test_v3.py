import math, pytest
from test_requestfixtures import fake_measurement_fixture  # noqa: F401
from test_c_cases import closed_loop, floor_cfg, issue, LOAD625, DAY, rep


def sensor(read):
    """Truth tracked apart from the reading: the plan starts from the reading, the battery from the truth."""
    st = {"truth": 30.0, "meas": 30.0}
    def d(k, exp):
        st["truth"] = st["truth"] + (exp - st["meas"])
        st["meas"] = read(st["truth"])
        return st["meas"]
    return d


@pytest.mark.asyncio
@pytest.mark.parametrize("name,read,interval,hours,start", [
    ("trunc60", lambda t: float(math.floor(t)), 3600, 30, 0),
    ("trunc15", lambda t: float(math.floor(t)), 900, 84, 4),
    ("round15", lambda t: float(round(t)), 900, 84, 4),
])
async def test_sensor(config_eos, fake_measurement, name, read, interval, hours, start):
    loop = await closed_loop(config_eos, day=DAY, start_hour=start, hours=hours, soc0=30.0,
                             battery=floor_cfg("05:00", 19), price=issue, load_w=LOAD625,
                             disturb=sensor(read), interval=interval)
    rep(f"v3_sensor_{name}", loop)
    print("floors:", [None if r.floor is None else round(r.floor, 2) for r in loop.runs])
