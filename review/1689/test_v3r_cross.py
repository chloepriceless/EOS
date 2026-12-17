import pytest
from test_requestfixtures import fake_measurement_fixture  # noqa
from test_v3r_groups_plan import plan, show
from akkudoktoreos.optimization.objective import Objective
from akkudoktoreos.optimization.kernel import simulate

def total(task, p):
    obj = Objective(task.problem, task.objective)
    b = obj.evaluate(p, simulate(task.problem, p))
    return b

@pytest.mark.asyncio
@pytest.mark.parametrize("pv", [0.0, 630.0])
async def test_cross(config_eos, fake_measurement, pv):
    pvf = lambda t, p=pv: p if t.hour == 10 else 0.0
    single, s1, f1 = await plan(config_eos, [("20:00", 1)], pv=pvf)
    two, s2, f2 = await plan(config_eos, [("08:00", 1), ("20:00", 1)], pv=pvf)
    a = total(two.task, two.plan); b = total(two.task, single.plan)
    print(f"\npv {pv}: groups {f2.groups}; two-window objective: own plan {a.total_eur:.4f} (evening min {min(s2[20:22]):.1f}), single-window plan {b.total_eur:.4f} (evening min {min(s1[20:22]):.1f})")
    print("  own:", {k: round(v, 4) for k, v in vars(a).items() if isinstance(v, float) and abs(v) > 1e-6})
    print("  single's:", {k: round(v, 4) for k, v in vars(b).items() if isinstance(v, float) and abs(v) > 1e-6})
