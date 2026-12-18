# Closed-loop scenarios for the soft battery reserve (#1689)

Throwaway review scripts, not meant for the repository. Each test plans, executes the plan for one interval
(optionally disturbed: extra load, sensor noise, restart, flag executor), feeds the result back as the next
measurement and plans again. Most tests print a table (time, SoC, floor, grid charge, import, price, discharge
limit, discharge_allowed) and a summary; they assert little on purpose.

    EOS=/path/to/EOS VENV=/path/to/venv ./run.sh test_c_cases.py
    EOS=/path/to/EOS VENV=/path/to/venv ./run.sh test_v3r_cross.py -k pv

- `harness.py`: `closed_loop`, `make_task`, `floor_cfg`, summary and table.
- `test_a_cases` … `test_i_prewindow`: first rounds (unplanned load, restart, flag executor, DST, short horizon,
  noise, pre-window shortfall, timing). Note: in `test_g_noise` the disturbed reading becomes the true SoC, so
  truncation there is real lost energy; `test_v3.py::test_sensor` keeps the truth apart from the reading.
- `test_v3r_*`: last round (refill groups, two batteries, 5 W PV, pending through a real run). The pure
  `carry_floor` noise checks were left out: they rebuilt the memory by hand for the API of 73946824.
- `test_v5_*`: follow-up on bbbb9df7. `test_v5_inverter`: automatic value with inverter losses. `test_v5_followup`: a
  cheap band inside one long window after unplanned consumption or a restart (`BAND`), consumption taken from
  charge above the floor (`ABOVE`), one small case against all 6^6 plans (`SEARCH`), the discharge permission on a
  tie (`TIE`). `test_v5_above`: the closed loop for consumption above the floor.
