"""
scrape_runner.py — alerta.pe  ·  Scrapeo Playwright en SUBPROCESO matable
═══════════════════════════════════════════════════════════════════════
Por qué (incidente 02/12): `asyncio.to_thread` NO se puede matar. Un Chromium
colgado dejaba el hilo + el navegador vivos (nunca llegaba al finally) y los
procesos/hilos se acumulaban hasta "can't start new thread".

Aquí cada scrapeo de un RUC corre en un PROCESO HIJO en su propio grupo de
sesión (POSIX `setsid`). Si se pasa del timeout, el padre MATA TODO EL GRUPO
(SIGKILL) → el sistema operativo se lleva a Chromium y a todos sus hilos. No
queda nada colgado.

IPC seguro:
  · ENTRADA (incluye la Clave SOL descifrada) → por STDIN (pickle). Nunca toca
    disco. El hijo la lee de stdin, la usa y muere.
  · SALIDA (dict del scraper, puede traer BYTES de PDF) → a un archivo temporal
    pickle cuyo path se pasa por argv. Evita los bloqueos de buffer de un pipe
    con binarios grandes. Se borra siempre al terminar.

Uso como módulo (padre):
    from scrape_runner import ejecutar_scrapeo
    res = ejecutar_scrapeo(cfg_kwargs, scrape_kwargs, timeout=180, label="20…")

Uso como proceso (hijo, lo invoca el padre, no a mano):
    python -u scrape_runner.py <archivo_salida.pkl>   # entrada por stdin
"""
from __future__ import annotations

import os
import pickle
import signal
import subprocess
import sys
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

TZ_LIMA = ZoneInfo("America/Lima")
_POSIX = (os.name == "posix")


def _log(msg: str, nivel: str = "INFO") -> None:
    print(f"[{datetime.now(TZ_LIMA).strftime('%d/%m/%Y %H:%M:%S')}] "
          f"[{nivel}] [subproc] {msg}", flush=True)


# ═══════════════════════════ LADO PADRE ═══════════════════════════
def ejecutar_scrapeo(cfg_kwargs: dict, scrape_kwargs: dict,
                     timeout: int, label: str = "") -> dict:
    """Corre scraper.scrapear_ruc(SunatConfig(**cfg_kwargs), **scrape_kwargs) en un
    subproceso matable. Devuelve el dict del scraper tal cual, o un dict de fallo
    {'exito': False, 'motivo': 'timeout'|'subproc'} si se mató o reventó.

    BLOQUEANTE (hace subprocess.wait): el que llama lo corre con asyncio.to_thread,
    pero ese hilo SIEMPRE termina en ~timeout (ya no se puede colgar para siempre)."""
    salida = tempfile.NamedTemporaryFile(
        prefix="scrape_", suffix=".pkl", delete=False)
    salida_path = salida.name
    salida.close()

    kwargs_popen = dict(
        stdin=subprocess.PIPE,   # entrada (clave) por stdin, no por disco
        stdout=None, stderr=None,  # hereda: los logs del scraper salen a Railway
    )
    if _POSIX:
        kwargs_popen["start_new_session"] = True            # setsid → grupo propio
    else:
        kwargs_popen["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

    p = subprocess.Popen(
        [sys.executable, "-u", os.path.abspath(__file__), salida_path],
        **kwargs_popen)

    try:
        try:
            p.stdin.write(pickle.dumps({"cfg": cfg_kwargs, "scrape": scrape_kwargs}))
            p.stdin.close()
        except Exception as e:
            _log(f"{label}: no pude enviar la entrada al hijo: {e}", "WARN")

        try:
            rc = p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            ram = ""
            try:
                from recursos import memoria_texto
                t = memoria_texto()
                ram = f" · {t}" if t else ""
            except Exception:
                pass
            _log(f"{label}: TIMEOUT a los {timeout}s — mato el grupo "
                 f"(Chromium incluido){ram}.", "ERROR")
            _matar_grupo(p)
            return {"exito": False, "motivo": "timeout"}

        if rc != 0:
            _log(f"{label}: el hijo salió con código {rc} (scrapeo no completó).",
                 "ERROR")
            return {"exito": False, "motivo": "subproc"}

        try:
            with open(salida_path, "rb") as f:
                datos = f.read()
            if not datos:
                _log(f"{label}: el hijo no dejó resultado.", "ERROR")
                return {"exito": False, "motivo": "subproc"}
            return pickle.loads(datos)
        except Exception as e:
            _log(f"{label}: no pude leer el resultado del hijo: {e}", "ERROR")
            return {"exito": False, "motivo": "subproc"}
    finally:
        _matar_grupo(p)   # idempotente: si ya murió, no hace nada
        try:
            os.unlink(salida_path)
        except Exception:
            pass


def _matar_grupo(p: subprocess.Popen) -> None:
    """Mata el proceso hijo Y sus descendientes (Chromium). POSIX: killpg sobre el
    grupo de sesión. Windows: kill del árbol best-effort. Idempotente."""
    if p.poll() is not None:
        return
    try:
        if _POSIX:
            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
        else:
            p.kill()
    except Exception:
        try:
            p.kill()
        except Exception:
            pass
    try:
        p.wait(timeout=10)
    except Exception:
        pass


# ═══════════════════════════ LADO HIJO ═══════════════════════════
def _hijo(salida_path: str) -> int:
    """Lee la entrada de stdin (pickle), corre el scraper y escribe el resultado
    (pickle) en salida_path. Devuelve 0 si escribió resultado, !=0 si reventó."""
    try:
        entrada = pickle.loads(sys.stdin.buffer.read())
        cfg_kwargs = entrada["cfg"]
        scrape_kwargs = entrada["scrape"]
    except Exception as e:
        _log(f"entrada ilegible: {e}", "ERROR")
        return 2

    try:
        import scraper_sunat_playwgth as scraper
        cfg = scraper.SunatConfig(**cfg_kwargs)
        resultado = scraper.scrapear_ruc(cfg, **scrape_kwargs)
    except Exception as e:
        _log(f"scrapeo reventó: {e}", "ERROR")
        return 3

    try:
        with open(salida_path, "wb") as f:
            f.write(pickle.dumps(resultado))
    except Exception as e:
        _log(f"no pude escribir el resultado: {e}", "ERROR")
        return 4
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        _log("falta el path de salida (uso interno).", "ERROR")
        sys.exit(2)
    sys.exit(_hijo(sys.argv[1]))
