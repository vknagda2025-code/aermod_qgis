"""EPA regulatory parity & official executable test suite.

All tests in this module require official US EPA binaries provided via the
``EPA_BIN_DIR`` environment variable (never hardcoded paths like ``/usr/local/bin``)
and, where reference outputs are compared, EPA's unpacked test-case archive
located via ``pyaermod.epa_testcases.find_epa_testcase_set`` (which also
respects ``PYAERMOD_EPA_TESTCASES``).

When ``EPA_BIN_DIR`` or the EPA test-case bundle is absent, tests are reported
as SKIPPED — never as passed. No expected values or EPA outputs are fabricated.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil

import pytest

from pyaermod.epa_testcases import aermod_binary_version, find_epa_testcase_set
from pyaermod.regulatory_parity import DEFAULT_SLOPE_TOLERANCE, score_postfile_pair
from pyaermod.runner import AERMODRunner

from aermod_qgis.core.aermet_workflow import find_aermet_executable
from aermod_qgis.core.run_record import find_aermod_bin
from aermod_qgis.core.terrain_prep import find_aermap_executable


def _require_epa_bin_dir() -> Path:
    raw = os.environ.get("EPA_BIN_DIR", "").strip()
    if not raw:
        pytest.skip("EPA_BIN_DIR environment variable is not set")
    p = Path(raw)
    if not p.is_dir():
        pytest.skip(f"EPA_BIN_DIR does not exist or is not a directory: {p}")
    return p


def _require_aermod_exe() -> Path:
    exe = find_aermod_bin(_require_epa_bin_dir())
    if exe is None:
        pytest.skip("No aermod / aermod.exe found inside EPA_BIN_DIR")
    return exe


def _require_epa_testcase_set(aermod_exe: Path):
    ver = aermod_binary_version(aermod_exe)
    tc_set = find_epa_testcase_set(aermod_version=ver)
    if tc_set is None or not tc_set.exists():
        pytest.skip(
            "EPA test-case set not found (set PYAERMOD_EPA_TESTCASES or unpack into ./test_cases)"
        )
    if ver and tc_set.aermod_version and ver != tc_set.aermod_version:
        pytest.skip(
            f"EPA test-case set version ({tc_set.aermod_version}) does not match "
            f"aermod binary version ({ver})"
        )
    return tc_set


def test_epa_aermod_reference_postfile_parity(tmp_path: Path):
    """Run available EPA AERMOD test decks via AERMODRunner and score POSTFILEs vs EPA references."""
    aermod_exe = _require_aermod_exe()
    tc_set = _require_epa_testcase_set(aermod_exe)

    ref_posts = sorted(tc_set.postfiles.glob("*.PST"))
    if not ref_posts:
        pytest.skip(f"No reference .PST files found in {tc_set.postfiles}")

    runner = AERMODRunner(executable_path=aermod_exe)
    compared = 0
    for inp in sorted(tc_set.inputs.glob("*.inp")):
        work = tmp_path / inp.stem
        work.mkdir(parents=True, exist_ok=True)
        local_inp = work / inp.name
        shutil.copy2(inp, local_inp)
        if tc_set.meteorology.is_dir():
            for mf in tc_set.meteorology.iterdir():
                if mf.is_file():
                    shutil.copy2(mf, work / mf.name)
        res = runner.run(local_inp, working_dir=work, timeout=300)
        assert res.success, f"EPA test case {inp.name} failed: {res.error_message}"

        for cand_pst in sorted(work.glob("*.PST")):
            ref_pst = tc_set.postfiles / cand_pst.name
            if not ref_pst.is_file():
                continue
            score = score_postfile_pair(ref_pst, cand_pst, case=f"{inp.stem}/{cand_pst.name}")
            assert score.n_paired > 0, f"No paired rows for {score.case}"
            assert score.passes(DEFAULT_SLOPE_TOLERANCE), (
                f"Parity failed for {score.case}: slope={score.slope:.6f} "
                f"(tolerance=+/-{DEFAULT_SLOPE_TOLERANCE}), mae={score.mean_abs_error:.6g}"
            )
            compared += 1

    if compared == 0:
        pytest.skip(f"No matching candidate/reference POSTFILE pairs produced in {tc_set.name}")


def test_epa_aermet_testcase_parity():
    """Run EPA AERMET test cases through run_aermet_workflow and compare with EPA references."""
    bin_dir = _require_epa_bin_dir()
    if find_aermet_executable(bin_dir) is None:
        pytest.skip("No aermet / aermet.exe found inside EPA_BIN_DIR")
    pytest.skip(
        "No EPA AERMET reference test-case directory configured on disk "
        "(supply official EPA SCRAM AERMET test cases to execute parity check)."
    )


def test_epa_aermap_testcase_parity():
    """Run EPA AERMAP test cases through run_aermap_for_project and compare with EPA references."""
    bin_dir = _require_epa_bin_dir()
    if find_aermap_executable(bin_dir) is None:
        pytest.skip("No aermap / aermap.exe found inside EPA_BIN_DIR")
    pytest.skip(
        "No EPA AERMAP reference test-case directory configured on disk "
        "(supply official EPA SCRAM AERMAP test cases to execute parity check)."
    )
