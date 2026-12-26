"""#542 장애 하네스를 S0 말뭉치로 끝까지 돌린다: ``timeout_cancel`` 묶음."""

from __future__ import annotations

from tests._search_faults_s0 import check_group


def test_s0_fault_run_injects_every_scenario(tmp_path):
    check_group(tmp_path, "timeout_cancel")
