"""
recursos.py — alerta.pe  ·  Lectura de RAM del CONTENEDOR (sin dependencias)
═══════════════════════════════════════════════════════════════════════
Mide la memoria del contenedor (cgroup) para verlo en el log por ciclo. Como el
scrapeo ahora corre en un SUBPROCESO (scrape_runner), el Chromium NO está en el
RSS del worker sino como proceso aparte; el límite de cgroup SÍ los suma a todos
→ es la señal correcta para "Chromium se colgó por memoria" (incidente 02/12).

Todo es best-effort: en local (Windows) no hay cgroup → devuelve None y el que
llama simplemente no loguea RAM. Nunca lanza.
"""
from __future__ import annotations


def _leer_int(path: str) -> int | None:
    try:
        with open(path) as f:
            return int(f.read().strip())
    except Exception:
        return None


def leer_memoria_contenedor() -> dict | None:
    """Devuelve {usado_bytes, limite_bytes|None, pct|None} o None si no hay cgroup.
    Soporta cgroup v2 (Railway/moderno) y v1 (fallback)."""
    # cgroup v2: un solo archivo plano.
    usado = _leer_int("/sys/fs/cgroup/memory.current")
    if usado is not None:
        try:
            raw = open("/sys/fs/cgroup/memory.max").read().strip()
        except Exception:
            raw = "max"
        limite = None if raw == "max" else int(raw)
    else:
        # cgroup v1: rutas con sufijo.
        usado = _leer_int("/sys/fs/cgroup/memory/memory.usage_in_bytes")
        limite = _leer_int("/sys/fs/cgroup/memory/memory.limit_in_bytes")
        # v1 usa un límite "infinito" gigante cuando no hay tope real.
        if limite is not None and limite > (1 << 60):
            limite = None
    if usado is None:
        return None
    pct = (usado / limite * 100.0) if limite else None
    return {"usado_bytes": usado, "limite_bytes": limite, "pct": pct}


def memoria_texto() -> str | None:
    """Texto listo para el log: 'RAM contenedor: 512.0/1024.0 MB (50%)'. None si
    no hay cgroup (no se loguea nada)."""
    m = leer_memoria_contenedor()
    if not m:
        return None
    mb = m["usado_bytes"] / (1 << 20)
    if m["limite_bytes"]:
        lim_mb = m["limite_bytes"] / (1 << 20)
        return f"RAM contenedor: {mb:.0f}/{lim_mb:.0f} MB ({m['pct']:.0f}%)"
    return f"RAM contenedor: {mb:.0f} MB (sin límite de cgroup)"
