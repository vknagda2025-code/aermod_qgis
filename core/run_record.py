"""Provenance, EPA binary inspection, and ``run_record.json`` writer.

Records full reproducibility metadata for every AERMOD / AERMET / AERMAP run:
- Plugin git commit hash
- ``pyaermod`` version
- Path, version, and SHA-256 of each EPA executable found in ``bin_dir``
- SHA-256 of every input file
- CRS, model options, source of surface values, and all warnings/errors
- Version mismatch check between AERMET (from ``.sfc`` header / output) and AERMOD

Pure Python module: DO NOT IMPORT ``qgis.core`` or ``PyQt``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union

import pyaermod
from pyaermod.aermet import parse_sfc_header
from pyaermod.epa_testcases import aermod_binary_version, read_aermod_version

from .aermet_workflow import find_aermet_executable
from .terrain_prep import find_aermap_executable

_AERMOD_NAMES = ("aermod.exe", "AERMOD.exe", "aermod", "AERMOD")
_VERSION_RE = re.compile(r"\b(?:VERSION|AERMET|AERMAP|AERMOD)\s*[-:]?\s*(\d{5})\b", re.IGNORECASE)


def find_aermod_bin(bin_dir: Optional[Union[str, Path]]) -> Optional[Path]:
    """Locate ``aermod.exe`` / ``aermod`` strictly inside ``bin_dir`` (no PATH fallback)."""
    if not bin_dir:
        return None
    bdir = Path(bin_dir)
    if not bdir.is_dir():
        return None
    for name in _AERMOD_NAMES:
        cand = bdir / name
        if cand.is_file():
            return cand
    return None


def sha256_file(path: Optional[Union[str, Path]]) -> Optional[str]:
    """Return hex SHA-256 digest of ``path``, or ``None`` if absent/unreadable."""
    if not path:
        return None
    p = Path(path)
    if not p.is_file():
        return None
    h = hashlib.sha256()
    try:
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def get_plugin_commit(repo_dir: Optional[Union[str, Path]] = None) -> Optional[str]:
    """Return current git HEAD commit hash for the plugin, or ``None`` if unavailable."""
    root = Path(repo_dir) if repo_dir else Path(__file__).resolve().parent.parent
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            commit = (proc.stdout or "").strip()
            return commit or None
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def read_version_from_text_file(path: Optional[Union[str, Path]], max_bytes: int = 200_000) -> Optional[str]:
    """Extract a 5-digit EPA program version from an ``.out`` / ``.sfc`` file header."""
    if not path:
        return None
    p = Path(path)
    if not p.is_file():
        return None
    try:
        raw = p.read_bytes()[:max_bytes].decode("latin-1", errors="replace")
    except OSError:
        return None
    m = _VERSION_RE.search(raw)
    return m.group(1) if m else None


def read_aermet_version_from_sfc(sfc_path: Optional[Union[str, Path]]) -> Optional[str]:
    """Read the 5-digit AERMET version from the first line of an ``.sfc`` file."""
    if not sfc_path:
        return None
    p = Path(sfc_path)
    if not p.is_file():
        return None
    try:
        first_line = p.read_text(encoding="latin-1", errors="replace").splitlines()[0]
    except (OSError, IndexError):
        return None
    hdr = parse_sfc_header(first_line)
    ver = (hdr.version or "").strip()
    m = re.match(r"^(\d{5})", ver)
    return m.group(1) if m else (ver or None)


def inspect_epa_binaries(
    bin_dir: Optional[Union[str, Path]],
    *,
    probe_aermod: bool = True,
    aermod_out_file: Optional[Union[str, Path]] = None,
    aermet_sfc_file: Optional[Union[str, Path]] = None,
    aermet_out_file: Optional[Union[str, Path]] = None,
    aermap_out_file: Optional[Union[str, Path]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Inspect ``aermod``, ``aermet``, and ``aermap`` in ``bin_dir`` (versions + SHA-256).

    Does NOT download or bundle binaries, and never falls back to PATH.
    """
    aermod_exe = find_aermod_bin(bin_dir)
    aermet_exe = find_aermet_executable(bin_dir)
    aermap_exe = find_aermap_executable(bin_dir)

    aermod_ver: Optional[str] = None
    if aermod_out_file:
        aermod_ver = read_aermod_version(aermod_out_file)
    if aermod_ver is None and aermod_exe is not None and probe_aermod:
        aermod_ver = aermod_binary_version(aermod_exe)

    aermet_ver: Optional[str] = (
        read_aermet_version_from_sfc(aermet_sfc_file)
        or read_version_from_text_file(aermet_out_file)
    )
    aermap_ver: Optional[str] = read_version_from_text_file(aermap_out_file)

    return {
        "aermod": {
            "found": aermod_exe is not None,
            "path": str(aermod_exe) if aermod_exe else None,
            "version": aermod_ver,
            "sha256": sha256_file(aermod_exe),
        },
        "aermet": {
            "found": aermet_exe is not None,
            "path": str(aermet_exe) if aermet_exe else None,
            "version": aermet_ver,
            "sha256": sha256_file(aermet_exe),
        },
        "aermap": {
            "found": aermap_exe is not None,
            "path": str(aermap_exe) if aermap_exe else None,
            "version": aermap_ver,
            "sha256": sha256_file(aermap_exe),
        },
    }


def check_aermet_aermod_version_mismatch(
    aermet_version: Optional[str],
    aermod_version: Optional[str],
) -> Optional[str]:
    """Return a warning message if both 5-digit versions are known and differ."""
    if not aermet_version or not aermod_version:
        return None
    m1 = re.match(r"^(\d{5})", str(aermet_version).strip())
    m2 = re.match(r"^(\d{5})", str(aermod_version).strip())
    v_met = m1.group(1) if m1 else str(aermet_version).strip()
    v_mod = m2.group(1) if m2 else str(aermod_version).strip()
    if v_met != v_mod:
        return (
            f"EPA version mismatch: AERMET meteorology version is {v_met}, "
            f"but AERMOD executable version is {v_mod}. Confirm compatibility "
            "with your regulatory authority or re-process meteorology with matching AERMET."
        )
    return None


def hash_input_files(paths: Mapping[str, Optional[Union[str, Path]]]) -> Dict[str, Dict[str, Optional[str]]]:
    """Compute SHA-256 digests for a named mapping of input files."""
    out: Dict[str, Dict[str, Optional[str]]] = {}
    for label, p in paths.items():
        if not p:
            continue
        pp = Path(p)
        out[label] = {
            "path": str(pp),
            "sha256": sha256_file(pp),
        }
    return out


def write_run_record(
    run_dir: Union[str, Path],
    *,
    run_type: str,
    ok: bool,
    bin_dir: Optional[Union[str, Path]] = None,
    crs: Optional[str] = None,
    options: Optional[Mapping[str, Any]] = None,
    input_files: Optional[Mapping[str, Optional[Union[str, Path]]]] = None,
    surface_char_source: Optional[str] = None,
    warnings: Optional[Sequence[str]] = None,
    errors: Optional[Sequence[str]] = None,
    aermod_out_file: Optional[Union[str, Path]] = None,
    aermet_sfc_file: Optional[Union[str, Path]] = None,
    aermet_out_file: Optional[Union[str, Path]] = None,
    aermap_out_file: Optional[Union[str, Path]] = None,
    extra: Optional[Mapping[str, Any]] = None,
    probe_aermod: bool = True,
    precomputed_binaries: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Path:
    """Write ``run_record.json`` inside ``run_dir`` and return its path."""
    out_dir = Path(run_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    binaries = (
        precomputed_binaries
        if precomputed_binaries is not None
        else inspect_epa_binaries(
            bin_dir,
            probe_aermod=probe_aermod,
            aermod_out_file=aermod_out_file,
            aermet_sfc_file=aermet_sfc_file,
            aermet_out_file=aermet_out_file,
            aermap_out_file=aermap_out_file,
        )
    )

    warn_list = list(warnings or [])
    mismatch = check_aermet_aermod_version_mismatch(
        binaries["aermet"]["version"],
        binaries["aermod"]["version"],
    )
    if mismatch and mismatch not in warn_list:
        warn_list.append(mismatch)

    record: Dict[str, Any] = {
        "schema_version": 1,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "run_type": str(run_type),
        "ok": bool(ok),
        "plugin_commit": get_plugin_commit(),
        "pyaermod_version": getattr(pyaermod, "__version__", "unknown"),
        "crs": crs,
        "epa_binaries": binaries,
        "input_files": hash_input_files(input_files or {}),
        "options": dict(options or {}),
        "surface_char_source": surface_char_source,
        "warnings": warn_list,
        "errors": list(errors or []),
    }
    if extra:
        record["details"] = dict(extra)

    record_path = out_dir / "run_record.json"
    record_path.write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")
    return record_path
