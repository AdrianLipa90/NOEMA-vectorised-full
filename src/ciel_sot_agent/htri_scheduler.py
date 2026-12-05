"""HTRI Scheduler — adaptacyjny dense matrix scheduler.

Trzy poziomy mocy:
  cpu   — CPUHtri (12 oscylatorów, ~0.02s) — domyślny
  half  — CPUHtri + GPUHtri 50 kroków (~1s, numpy fallback)
  full  — LocalHTRI CPU+GPU=780 oscylatorów (~5s, numpy fallback / <0.1s z CuPy)

Automatyczna eskalacja: jeśli RAM > 3GB wolnego i brak wysokiego CPU load → half.
Pełna moc tylko na żądanie (power_mode='full') lub gdy CuPy dostępne.

Eksportuje: coherence r → n_threads_optimal dla llama.cpp.
"""
from __future__ import annotations
import logging as _noema_quiet_logging
_NOEMA_QUIET_EXCEPT_LOGGER = _noema_quiet_logging.getLogger(__name__)


import json
import os
import sys
import time
from pathlib import Path

from typing import Any

from ciel_geometry.htri_computation_contract import summarize_verified_htri_computation
from ciel_geometry.htri_state_contract import summarize_verified_htri_state
from ciel_geometry.paths import P

from .cuda_probe import probe_cuda

_STATE_PATH = Path(os.environ.get("HTRI_STATE_PATH", str(Path.home() / ".claude" / "htri_state.json")))
_DAEMON_STATE_PATH = Path.home() / ".claude" / "htri_state.json"
CPU_THREADS = 12
_VERIFIED_STATE_PATH = Path(P.STATE.HTRI_JSON)
_COMPUTATION_PATH = _VERIFIED_STATE_PATH.with_name("htri_computation_state.json")
_COMPUTATION_MAX_AGE_SECONDS = 180
_HTRI_TIMEOUT = 3.0   # max sekund na run — fallback do cpu jeśli przekroczony


def _htri_path() -> str:
    p = Path(__file__).parent.parent / "CIEL_OMEGA_COMPLETE_SYSTEM"
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
    return str(p)


def _gpu_runtime() -> dict:
    _htri_path()
    from ciel_omega.htri.gpu_driver import probe_htri_gpu_runtime

    return probe_htri_gpu_runtime()


def _ram_free_gb() -> float:
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemAvailable"):
                    return int(line.split()[1]) / (1024 ** 2)
    except Exception:
        _NOEMA_QUIET_EXCEPT_LOGGER.exception("src/ciel_sot_agent/htri_scheduler.py:41 quiet except scope=_ram_free_gb reason=pass")
        pass
    return 2.0


def _cpu_load() -> float:
    try:
        with open("/proc/loadavg", encoding="utf-8") as f:
            return float(f.read().split()[0])
    except Exception:
        _NOEMA_QUIET_EXCEPT_LOGGER.exception("src/ciel_sot_agent/htri_scheduler.py:50 quiet except scope=_cpu_load reason=return 0.0")
        return 0.0


def _auto_power_mode(gpu_runtime: dict | None = None) -> str:
    """cpu / half / full — dobrane wg zasobów."""
    gpu_runtime = gpu_runtime or _gpu_runtime()
    if bool(gpu_runtime.get("runtime_available", False)):
        return "full"
    ram = _ram_free_gb()
    load = _cpu_load()
    if ram < 2.0 or load > 6.0:
        return "cpu"
    if ram >= 3.0 and load < 3.0:
        return "half"
    return "cpu"


def run(n: int = CPU_THREADS, power_mode: str = "auto") -> dict:
    """Uruchom HTRI. power_mode: 'auto'|'cpu'|'half'|'full'."""
    _htri_path()
    gpu_runtime = _gpu_runtime()

    if power_mode == "auto":
        power_mode = _auto_power_mode(gpu_runtime)

    t0 = time.time()
    coherence = soul = spectral = potential = 0.0
    gpu_coherence = gpu_soul = 0.0
    substrate = "CPU_i7-8750H_dense"
    n_osc = CPU_THREADS

    try:
        from ciel_omega.htri.htri_local import CPUHtri, GPUHtri, LocalHTRI

        if power_mode == "full":
            local = LocalHTRI()
            m = local.run(cpu_steps=300, gpu_steps=300)
            comb = m.get("combined", {})
            coherence = float(comb.get("coherence", 0.85))
            soul = float(comb.get("soul_invariant", 0.0))
            spectral = float(comb.get("spectral_radius", 0.0))
            potential = float(comb.get("potential", 0.0))
            n_osc = int(comb.get("total_oscillators", 780))
            substrate = m.get("gpu", {}).get("substrate", "LocalHTRI_full")

        elif power_mode == "half":
            cpu = CPUHtri()
            mc = cpu.run(steps=300)
            # GPU z limitem czasowym
            t_gpu = time.time()
            try:
                gpu = GPUHtri()
                mg = gpu.run(steps=50)
                if time.time() - t_gpu < _HTRI_TIMEOUT:
                    gpu_coherence = float(mg.get("coherence", 0.0))
                    gpu_soul = float(mg.get("soul_invariant", 0.0))
                    substrate = mg.get("substrate", "half")
            except Exception:
                _NOEMA_QUIET_EXCEPT_LOGGER.exception("src/ciel_sot_agent/htri_scheduler.py:110 quiet except scope=run reason=pass")
                pass
            w_cpu = CPU_THREADS / (CPU_THREADS + 768)
            w_gpu = 768 / (CPU_THREADS + 768)
            coherence = w_cpu * float(mc.get("coherence", 0.85)) + w_gpu * gpu_coherence
            soul = w_cpu * float(mc.get("soul_invariant", 0.0)) + w_gpu * gpu_soul
            spectral = float(mc.get("spectral_radius", 0.0))
            potential = float(mc.get("potential", 0.0))
            n_osc = CPU_THREADS + (768 if gpu_coherence > 0 else 0)
            if not substrate or substrate == "half":
                substrate = "half_CPU+GPU(numpy)"

        else:  # cpu
            cpu = CPUHtri()
            mc = cpu.run(steps=300)
            coherence = float(mc.get("coherence", 0.85))
            soul = float(mc.get("soul_invariant", 0.0))
            spectral = float(mc.get("spectral_radius", 0.0))
            potential = float(mc.get("potential", 0.0))

    except Exception as e:
        print(f"[HTRI] unavailable ({power_mode}): {e}", file=sys.stderr)
        coherence = 0.85

    elapsed = time.time() - t0
    n_threads_optimal = max(1, round(coherence * CPU_THREADS))

    state = {
        "coherence": round(coherence, 6),
        "soul_invariant": round(soul, 6),
        "spectral_radius": round(spectral, 6),
        "potential": round(potential, 6),
        "n_oscillators": n_osc,
        "n_threads_optimal": n_threads_optimal,
        "power_mode": power_mode,
        "substrate": substrate,
        "elapsed_s": round(elapsed, 3),
        "cuda": probe_cuda(),
        "gpu_driver": gpu_runtime,
        "timestamp": time.time(),
    }

    _STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    _STATE_PATH.write_text(json.dumps(state))

    try:
        from .spreadsheet_db import append_htri_metrics
        append_htri_metrics(state)
    except Exception:
        _NOEMA_QUIET_EXCEPT_LOGGER.exception("src/ciel_sot_agent/htri_scheduler.py:157 quiet except scope=run reason=pass")
        pass

    return state


_STATE_TTL = 300  # sekund — daemon aktualizuje stan, nie ma potrzeby liczyć częściej


def get_state() -> dict:
    """Wczytaj stan. Jeśli nieaktualny (>TTL) — przelicz w trybie auto.

    Jeśli state jest stary ale plik istnieje (daemon może liczyć w tle),
    zwróć stary state zamiast blokować na ~8s re-run.
    """
    cached: dict | None = None
    now = time.time()

    # 1. Sprawdź własny state
    if _STATE_PATH.exists():
        try:
            s = json.loads(_STATE_PATH.read_text())
            age = now - s.get("timestamp", 0)
            if age < _STATE_TTL:
                return s
            cached = s
        except Exception:
            _NOEMA_QUIET_EXCEPT_LOGGER.exception("src/ciel_sot_agent/htri_scheduler.py:183 quiet except scope=get_state reason=pass")
            pass

    # 2. Fallback: state z działającego htri_daemon (liczy non-stop, zawsze świeży)
    if _DAEMON_STATE_PATH.exists():
        try:
            d = json.loads(_DAEMON_STATE_PATH.read_text())
            age = now - d.get("timestamp", 0)
            if age < _STATE_TTL:
                # Normalizuj format demona do formatu schedulera
                combined = d.get("combined", d)
                return {
                    "coherence": float(combined.get("coherence", 0.85)),
                    "soul_invariant": float(combined.get("soul_invariant", 0.0)),
                    "spectral_radius": float(combined.get("spectral_radius", 0.0)),
                    "potential": float(combined.get("potential", 0.0)),
                    "n_oscillators": int(combined.get("total_oscillators", combined.get("n_oscillators", 780))),
                    "n_threads_optimal": max(1, round(float(combined.get("coherence", 0.85)) * CPU_THREADS)),
                    "power_mode": "daemon",
                    "substrate": combined.get("substrate", "htri_daemon"),
                    "elapsed_s": 0.0,
                    "timestamp": d.get("timestamp", now),
                }
        except Exception:
            _NOEMA_QUIET_EXCEPT_LOGGER.exception("src/ciel_sot_agent/htri_scheduler.py:206 quiet except scope=get_state reason=pass")
            pass

    try:
        return run()
    except Exception:
        _NOEMA_QUIET_EXCEPT_LOGGER.exception("src/ciel_sot_agent/htri_scheduler.py:211 quiet except scope=get_state reason=return cached or {\"coherence\": 0.85, \"n_threads_optimal\": 4, \"power_mode\": \"fallback\"}")
        return cached or {"coherence": 0.85, "n_threads_optimal": 4, "power_mode": "fallback"}


def get_optimal_threads() -> int:
    return get_state()["n_threads_optimal"]


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["auto", "cpu", "half", "full"], default="auto")
    args = parser.parse_args()
    s = run(power_mode=args.mode)
    print(f"HTRI Scheduler [{s['power_mode']}] — {s['n_oscillators']} oscylatorów | {s['elapsed_s']}s")
    print(f"  coherence r      = {s['coherence']:.4f}")
    print(f"  soul_invariant   = {s['soul_invariant']:.4f}")
    print(f"  spectral_radius  = {s['spectral_radius']:.4f}")
    print(f"  n_threads_opt    = {s['n_threads_optimal']} / {CPU_THREADS}")
    print(f"  substrate        = {s['substrate']}")
    print(f"  → {_STATE_PATH}")


def _get_verified_state(*, max_age_seconds: float | None = None) -> dict[str, Any]:
    """Read verified state without refresh, recomputation, or fallback values."""
    # A published computation is a distinct observation from the probe.  Once
    # its file exists, verification failure must remain visible; do not hide it
    # by silently falling back to probe-only state.
    if _COMPUTATION_PATH.exists():
        summary = summarize_verified_htri_computation(
            _COMPUTATION_PATH,
            max_age_seconds=(
                _COMPUTATION_MAX_AGE_SECONDS
                if max_age_seconds is None
                else max_age_seconds
            ),
        )
    else:
        summary = summarize_verified_htri_state(
            _VERIFIED_STATE_PATH, max_age_seconds=max_age_seconds
        )
    metrics = summary["metrics"]
    runtime = summary["runtime_capability"]
    computation = summary["computation"]
    observation = summary["observation"]
    return {
        "schema": summary["schema"],
        "status": summary["status"],
        "coherence": metrics["coherence"]["value"],
        "soul_invariant": metrics["soul_invariant"]["value"],
        "spectral_radius": metrics["spectral_radius"]["value"],
        "potential": metrics["potential"]["value"],
        "n_oscillators": metrics["oscillator_count"]["value"],
        "n_threads_optimal": metrics["optimal_thread_count"]["value"],
        "power_mode": None,
        "substrate": computation["active_backend"],
        "timestamp": observation["observed_at"],
        "runtime_capability": runtime,
        "computation": computation,
        "metrics": metrics,
        "observation": observation,
        "publication": summary["publication"],
        "inference_used": False,
        "fallback_used": False,
    }


def _unavailable_state(error_type: str) -> dict[str, Any]:
    metrics = {
        name: {
            "value": None,
            "unit": None,
            "definition": None,
            "status": "unavailable",
            "source_pointer": None,
        }
        for name in (
            "coherence",
            "soul_invariant",
            "spectral_radius",
            "potential",
            "oscillator_count",
            "optimal_thread_count",
        )
    }
    return {
        "schema": "noema.htri.consumer-state/v1",
        "status": "unavailable",
        "coherence": None,
        "soul_invariant": None,
        "spectral_radius": None,
        "potential": None,
        "n_oscillators": None,
        "n_threads_optimal": None,
        "power_mode": None,
        "substrate": None,
        "timestamp": None,
        "runtime_capability": None,
        "computation": {
            "status": "unavailable",
            "active": None,
            "active_backend": None,
            "started_at": None,
            "completed_at": None,
            "source": None,
        },
        "metrics": metrics,
        "observation": None,
        "publication": {
            "status": "unavailable",
            "error_code": "verified_htri_state_unavailable",
            "error_type": error_type,
            "freshness_status": "unavailable",
            "stale": None,
        },
        "inference_used": False,
        "fallback_used": False,
    }


def get_state_status(*, max_age_seconds: float | None = None) -> dict[str, Any]:
    """Return verified state or a null-only unavailable projection."""
    try:
        return _get_verified_state(max_age_seconds=max_age_seconds)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        return _unavailable_state(type(exc).__name__)
