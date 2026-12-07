"""
worker.py — alerta.pe   (C:\\alertape\\worker.py)
═══════════════════════════════════════════════════════════════════════
Worker de scraping (Playwright + Chromium). Proceso SEPARADO de la WebApp.

La WebApp (webapp/) es LIVIANA y NO tiene Playwright: nunca scrapea. Este
worker SÍ tiene Playwright y es el único que toca SUNAT. Comparte la misma
BD (DATABASE_URL) que la web.

Cada ciclo corto (INTERVALO_SEGUNDOS):
  1) PRIORIDAD — contribuyentes con `actualizar_solicitado = true`
     (el botón "Actualizar ahora" de la web): se scrapean YA (forzar=True),
     ignorando frescura, y se limpia el flag tras el intento.
  2) FONDO — todos los contribuyentes activos: se scrapean solo si su
     frescura venció (>FRESCURA_HORAS); si están frescos, se sirven de BD.

Usa el scraper validado (scraper_sunat_playwgth) + ingesta con dedup, vía
run_scraper.procesar_contribuyente. NO sirve HTTP (no necesita healthcheck).

Uso (local o Railway):
    python worker.py

ENV opcionales:
    WORKER_INTERVALO_SEG   (default 90)   — segundos entre ciclos
    WORKER_FRESCURA_HORAS  (default 3)    — frescura del ciclo de fondo
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from collections import defaultdict

import recursos   # lectura de RAM del contenedor (cgroup), best-effort
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select, func
from sqlalchemy.orm import selectinload

from db import get_session
from datetime import timedelta

from models import (
    Contribuyente, EstadoContribuyente, Notificacion,
    SolicitudValidacionCredencial, EstadoValidacion, ahora_lima,
    EstudioContable, CredencialSol, EstadoSuscripcion, TipoCuenta,
    Recordatorio, ModoRecordatorio, Usuario, ETIQUETA_TIPO_DOCUMENTO,
    TipoDocumento, PushSuscripcion, PushEnviado, WorkerEstado,
)

# Horarios (hora Lima) en que se permiten los push de recordatorio (no spamear).
HORAS_RECORDATORIO = {8, 12, 17}
# Horarios fijos del PUSH AGRUPADO (zAlerta-48 FASE C). 06:00 avisa lo de la
# madrugada; el resto, lo nuevo desde el push anterior. Nada entre 19h y 06h.
HORAS_PUSH = {6, 9, 11, 14, 17}
# Tipos de deuda a destacar en el push agrupado.
_DEUDA_TIPOS = {TipoDocumento.ORDEN_PAGO, TipoDocumento.MULTA,
                TipoDocumento.COBRANZA_COACTIVA, TipoDocumento.FRACCIONAMIENTO,
                TipoDocumento.RESOLUCION_DETERMINACION}

# Días de prueba (zAlerta-11c D): arrancan al CONFIRMAR la conexión, no antes.
DIAS_PRUEBA_EMPRESARIO = 7
# Reutilizamos la lógica validada del orquestador (scraper + ingesta + dedup).
from run_scraper import (procesar_contribuyente, procesar_sunafil, log,
                         FRESCURA_HORAS_DEFAULT, SCRAPE_TIMEOUT_SEG)
from cifrado import descifrar_clave_sol
# Login-only para "Comprobar conexión" (reusa el login del scraper, no lo toca).
from validar_login import comprobar_conexion_sync
import push_service

TZ_LIMA = ZoneInfo("America/Lima")

INTERVALO_SEGUNDOS = int(os.getenv("WORKER_INTERVALO_SEG", "90"))
FRESCURA_HORAS = int(os.getenv("WORKER_FRESCURA_HORAS", str(FRESCURA_HORAS_DEFAULT)))
# AISLAMIENTO POR RUC: tiempo máximo TOTAL por contribuyente. Si se cuelga o se
# pasa, se registra "no se pudo leer", se sigue con el siguiente — un RUC NUNCA
# detiene el ciclo (incidente 27/10). Desde feat/scrape-subproceso el corte REAL
# lo hace el subproceso (SCRAPE_TIMEOUT_SEG mata Chromium por grupo); este
# wait_for es GUARDA secundaria, con +30s de margen para no pre-emptarlo (si lo
# pre-empta igual no hay fuga: el hilo retorna en cuanto el subproceso muere).
RUC_TIMEOUT_SEG = int(os.getenv("WORKER_RUC_TIMEOUT_SEG",
                                str(SCRAPE_TIMEOUT_SEG + 30)))

# RED DE SEGURIDAD contra la DEGRADACIÓN del worker (incidente 02/12: fuga de
# hilos → "can't start new thread" cada 90s, proceso "vivo" pero sin trabajar).
# Causa raíz: asyncio.wait_for() cancela la corrutina pero NO mata el hilo de
# to_thread; si un scrapeo se cuelga pasado RUC_TIMEOUT_SEG, su hilo (con el
# navegador Playwright) queda VIVO y nunca llega al finally que cierra Chromium.
# Ciclo a ciclo se acumulan hilos/procesos hasta reventar. Un timeout NO hace
# fallar el ciclo (cuenta como 'timeout'), por eso además del contador de ciclos
# con error vigilamos el Nº de HILOS. Si cualquiera de los dos se dispara, el
# proceso SALE con código !=0 para que Railway lo reinicie LIMPIO.
MAX_CICLOS_ERROR = int(os.getenv("WORKER_MAX_CICLOS_ERROR", "3"))
MAX_HILOS = int(os.getenv("WORKER_MAX_HILOS", "40"))

# Ventana NOCTURNA de lectura (zAlerta-12 P1.a): la conexión a SUNAT es mejor de
# noche. El ciclo de FONDO (scrapeo masivo) solo corre dentro de esta franja
# (hora Lima). Las validaciones y las solicitudes manuales (botón "Actualizar
# ahora") corren SIEMPRE. Configurable por env. Si INICIO==FIN, fondo 24h.
VENTANA_INICIO = int(os.getenv("WORKER_VENTANA_INICIO", "23"))   # 23:00
VENTANA_FIN = int(os.getenv("WORKER_VENTANA_FIN", "6"))          # 06:00


def _en_ventana_nocturna() -> bool:
    if VENTANA_INICIO == VENTANA_FIN:
        return True   # sin restricción
    h = datetime.now(TZ_LIMA).hour
    if VENTANA_INICIO < VENTANA_FIN:
        return VENTANA_INICIO <= h < VENTANA_FIN
    # Franja que cruza medianoche (ej. 23 → 6)
    return h >= VENTANA_INICIO or h < VENTANA_FIN


async def _arrancar_prueba_si_corresponde(session, contrib) -> None:
    """Prueba diferida del empresario (zAlerta-11c D): si este contribuyente
    pertenece a una cuenta-empresario en PRUEBA cuyo vence_at aún es NULL y el
    último scrapeo fue OK (login real confirmado), AHORA arranca la prueba:
    fija vence_at = hoy+7 y sella la credencial como verificada. Idempotente
    (si ya tenía vence_at, no hace nada). No toca el motor de login."""
    if not contrib.ultimo_scrapeo_ok:
        return
    estudio = await session.get(EstudioContable, contrib.estudio_id)
    if (estudio and estudio.tipo_cuenta == TipoCuenta.EMPRESARIO.value
            and estudio.estado_suscripcion == EstadoSuscripcion.PRUEBA.value
            and estudio.suscripcion_vence_at is None):
        ahora = ahora_lima()
        estudio.suscripcion_vence_at = ahora + timedelta(days=DIAS_PRUEBA_EMPRESARIO)
        cred = await session.scalar(
            select(CredencialSol).where(
                CredencialSol.contribuyente_id == contrib.id))
        if cred and cred.ultimo_login_ok_at is None:
            cred.ultimo_login_ok_at = ahora
        log(f"  {contrib.ruc}: prueba de 7 días iniciada (conexión confirmada).",
            "OK")
        # zAlerta-18 P4: avisar que el buzón ya quedó VIGILADO.
        for uid in await _usuarios_de(session, contrib):
            try:
                await push_service.notificar_usuario(
                    session, uid, "¡Tu buzón ya está vigilado!",
                    "Conectamos tu buzón SUNAT. Tus 7 días de prueba comienzan hoy.",
                    url="/resumen?from=push")
            except Exception as e:
                log(f"  {contrib.ruc}: aviso 'vigilado' falló (sigo): {e}", "WARN")


async def _revisar_credencial(session, contrib) -> None:
    """Marca ERROR_CREDENCIAL y avisa por push cuando una credencial deja de
    servir (zAlerta-13 P2). Al reconectar, vuelve a ACTIVO y limpia el aviso.

    Heurística prudente: solo aplica si el contribuyente TIENE credencial (un
    fallo con credencial cargada es, casi siempre, clave caducada). Si fue un
    fallo transitorio de red, el próximo scrapeo OK lo reactiva."""
    cred = await session.scalar(
        select(CredencialSol).where(CredencialSol.contribuyente_id == contrib.id))
    if not cred:
        return
    # Bug de confianza: SOLO es "revisa tu clave" si el motivo fue 'login'
    # (credencial rechazada). Un fallo técnico/red/timeout NO debe decirle al
    # cliente que cambie su clave — se registra, pero el estado sigue ACTIVO y
    # el fallo técnico se ve en el panel de salud.
    es_fallo_login = (contrib.ultimo_scrapeo_ok is False
                      and contrib.ultimo_error_motivo == "login")
    if es_fallo_login:
        if contrib.estado != EstadoContribuyente.ERROR_CREDENCIAL:
            contrib.estado = EstadoContribuyente.ERROR_CREDENCIAL
        if not contrib.credencial_error_avisada:
            usuarios = await _usuarios_de(session, contrib)
            for uid in usuarios:
                try:
                    await push_service.notificar_usuario(
                        session, uid, "No pudimos entrar a tu buzón",
                        "¿Cambiaste tu Clave SOL? Actualízala para seguir vigilando.",
                        url="/")
                except Exception as e:
                    log(f"  {contrib.ruc}: aviso credencial falló (sigo): {e}", "WARN")
            contrib.credencial_error_avisada = True
    elif contrib.ultimo_scrapeo_ok:
        # Reconectó: limpiar el estado de error, el motivo y el flag de aviso.
        if contrib.estado == EstadoContribuyente.ERROR_CREDENCIAL:
            contrib.estado = EstadoContribuyente.ACTIVO
        contrib.credencial_error_avisada = False
        contrib.ultimo_error_motivo = None


async def _usuarios_de(session, contrib) -> list:
    """IDs de usuarios a notificar de este RUC (estudio que vigila + empresario)."""
    ids = list(await session.scalars(
        select(Usuario.id).where(Usuario.estudio_id == contrib.estudio_id,
                                 Usuario.activo.is_(True))))
    if contrib.cuenta_empresario_id:
        ids += list(await session.scalars(
            select(Usuario.id).where(
                Usuario.estudio_id == contrib.cuenta_empresario_id,
                Usuario.activo.is_(True))))
    return ids


async def _procesar_y_notificar(session, contrib, forzar: bool,
                                full: bool = False) -> None:
    """Scrapea/ingesta y, si aparecieron notificaciones NUEVAS, envía push.

    Detectamos las nuevas contando antes/después (sin tocar run_scraper, que es
    motor). El push NUNCA rompe el ciclo: cualquier fallo se loguea y se sigue.

    full (zAlerta-46): True fuerza barrido COMPLETO (nocturno de seguridad);
    False deja que run_scraper elija incremental si ya hubo un full previo.
    """
    n_antes = await session.scalar(
        select(func.count(Notificacion.id)).where(
            Notificacion.contribuyente_id == contrib.id)) or 0
    await procesar_contribuyente(session, contrib, FRESCURA_HORAS,
                                 forzar=forzar, full=full)
    # Prueba diferida del empresario: si el login real recién se confirmó, arranca.
    await _arrancar_prueba_si_corresponde(session, contrib)
    # ¿La credencial dejó de servir? marcar ERROR_CREDENCIAL + avisar (1 vez).
    await _revisar_credencial(session, contrib)
    n_despues = await session.scalar(
        select(func.count(Notificacion.id)).where(
            Notificacion.contribuyente_id == contrib.id)) or 0
    nuevas = n_despues - n_antes
    # zAlerta-48 FASE C: NO se envía push aquí. Las notificaciones nuevas quedan
    # con notificado_push=False y el push se AGRUPA en horarios fijos
    # (_enviar_push_agrupado). Así no se despierta al usuario a media madrugada ni
    # se le manda un push por cada revisión.
    if nuevas > 0:
        log(f"  {contrib.ruc}: {nuevas} nueva(s) — push diferido a horario fijo.", "OK")


async def _procesar_ruc_aislado(session, contrib, forzar: bool,
                                full: bool = False) -> str:
    """AÍSLA un RUC con tiempo máximo TOTAL (RUC_TIMEOUT_SEG). Si se cuelga o se
    pasa, lo registra como "no se pudo leer" (motivo 'timeout'), hace rollback y
    SIGUE. Un RUC nunca detiene a los demás ni al ciclo (incidente 27/10).

    Devuelve 'ok' | 'timeout' | 'error'. El scraper corre en un hilo
    (to_thread); wait_for libera el ciclo aunque el hilo tarde en soltar su
    navegador — con las capturas diag apagadas el cuelgue indefinido desaparece.
    """
    try:
        await asyncio.wait_for(
            _procesar_y_notificar(session, contrib, forzar=forzar, full=full),
            timeout=RUC_TIMEOUT_SEG)
        return "ok"
    except asyncio.TimeoutError:
        log(f"  {contrib.ruc}: NO SE PUDO LEER — superó {RUC_TIMEOUT_SEG}s "
            f"({ahora_lima().strftime('%d/%m/%Y %H:%M:%S')}). Sigo con el siguiente.",
            "ERROR")
        try:
            await session.rollback()
        except Exception:
            pass
        try:
            contrib.ultimo_scrapeo_at = ahora_lima()
            contrib.ultimo_scrapeo_ok = False
            contrib.ultimo_error_motivo = "timeout"
            contrib.ultimo_error_at = ahora_lima()
            await _revisar_credencial(session, contrib)   # timeout ≠ "revisa tu clave"
            await session.commit()
        except Exception as e:
            log(f"  {contrib.ruc}: no pude registrar el timeout: {e}", "WARN")
            try:
                await session.rollback()
            except Exception:
                pass
        return "timeout"
    except Exception as e:
        log(f"  {contrib.ruc}: error inesperado (aislado): {e}", "ERROR")
        try:
            await session.rollback()
        except Exception:
            pass
        return "error"


async def _actualizar_latido(session, inicio_at, rucs_total: int,
                             rucs_ok: int, rucs_fallo: int,
                             rucs_timeout: int, hilos: int = 0) -> None:
    """Sella el fin de un ciclo COMPLETO en worker_estado (latido). El vigilante
    externo y el panel leen esto. Nunca rompe el ciclo si falla.

    `hilos` (threading.active_count()) se guarda en detalle_json para seguir la
    fuga, y un ciclo OK LIMPIA el último error (señal de salud para el vigilante)."""
    try:
        est = await session.get(WorkerEstado, "singleton")
        if est is None:
            est = WorkerEstado(id="singleton")
            session.add(est)
        ahora = ahora_lima()
        est.ultimo_ciclo_inicio_at = inicio_at
        est.ultimo_ciclo_ok_at = ahora
        est.rucs_total = rucs_total
        est.rucs_ok = rucs_ok
        est.rucs_fallo = rucs_fallo
        est.rucs_timeout = rucs_timeout
        est.detalle_json = {"hilos_activos": hilos, "ultimo_error": None}
        est.actualizado_at = ahora
        await session.commit()
    except Exception as e:
        log(f"latido: no pude actualizar worker_estado (sigo): {e}", "WARN")
        try:
            await session.rollback()
        except Exception:
            pass


async def _registrar_incidente(motivo: str, hilos: int,
                               ciclos_error: int) -> None:
    """Guarda en worker_estado.detalle_json la CAUSA del problema (último error +
    Nº de hilos) para que el vigilante la muestre, SIN tocar ultimo_ciclo_ok_at
    (el ciclo NO completó → el latido sigue viejo y el vigilante lo detecta).
    Usa su PROPIA sesión y nunca relanza: asyncpg es async (no abre hilos del SO),
    así que esto funciona aun bajo 'can't start new thread'."""
    try:
        async with get_session() as session:
            est = await session.get(WorkerEstado, "singleton")
            if est is None:
                est = WorkerEstado(id="singleton")
                session.add(est)
            est.detalle_json = {
                "ultimo_error": (motivo or "")[:500],
                "ultimo_error_at": ahora_lima().isoformat(),
                "hilos_activos": hilos,
                "ciclos_error_consecutivos": ciclos_error,
            }
            est.actualizado_at = ahora_lima()
            await session.commit()
    except Exception as e:
        log(f"no pude registrar incidente en worker_estado (sigo): {e}", "WARN")


async def _procesar_solicitudes_manuales(session) -> int:
    """Scrapea YA los contribuyentes con flag de actualización (prioridad)."""
    solicitados = list(await session.scalars(
        select(Contribuyente)
        .options(selectinload(Contribuyente.credencial))
        .where(Contribuyente.actualizar_solicitado.is_(True))
        .order_by(Contribuyente.actualizar_solicitado_at)))

    if not solicitados:
        return 0

    log(f"PRIORIDAD: {len(solicitados)} actualización(es) solicitada(s).")
    for contrib in solicitados:
        # Manual "Actualizar ahora" → INCREMENTAL (rápido), AISLADO por timeout.
        await _procesar_ruc_aislado(session, contrib, forzar=True, full=False)
        try:
            # Limpiar el flag tras el INTENTO (éxito o no) para no reprocesar en
            # bucle. Si falló, el ciclo de fondo lo reintentará por frescura.
            contrib.actualizar_solicitado = False
            await session.commit()
        except Exception as e:
            log(f"  {contrib.ruc}: no pude limpiar flag manual: {e}", "WARN")
            await session.rollback()
    return len(solicitados)


async def _procesar_validaciones_credencial(session) -> int:
    """Procesa las solicitudes de "Comprobar conexión" (zAlerta-10 B).

    Hace un login-only REAL a SUNAT con la credencial cifrada que encoló la
    web, escribe el resultado (CONECTA / NO_CONECTA / ERROR) y BORRA la clave
    cifrada (higiene: la solicitud es efímera). Cada fallo se aísla: una
    validación que reviente no detiene a las demás ni al ciclo.
    """
    pendientes = list(await session.scalars(
        select(SolicitudValidacionCredencial)
        .where(SolicitudValidacionCredencial.estado == EstadoValidacion.PENDIENTE)
        .order_by(SolicitudValidacionCredencial.creado_at)))

    if not pendientes:
        return 0

    log(f"VALIDACIÓN: {len(pendientes)} credencial(es) por comprobar.")
    for sol in pendientes:
        sol.estado = EstadoValidacion.COMPROBANDO
        await session.commit()
        try:
            clave = descifrar_clave_sol(sol.clave_sol_cifrada)
            # login-only + peek del último aviso (evidencia de LECTURA real).
            # `conecta` sale solo del login; `ultimo` es best-effort (o None).
            res = await asyncio.to_thread(
                comprobar_conexion_sync, sol.ruc, sol.usuario_sol, clave)
            conecta = bool(res.get("conecta"))
            sol.estado = (EstadoValidacion.CONECTA if conecta
                          else EstadoValidacion.NO_CONECTA)
            if conecta and res.get("ultimo"):
                sol.ultimo_aviso = res["ultimo"]
            log(f"  {sol.ruc}: {'conecta' if conecta else 'NO conecta'}"
                + (f" · último: {res['ultimo']}"
                   if conecta and res.get("ultimo") else "") + ".",
                "OK" if conecta else "WARN")
        except Exception as e:
            sol.estado = EstadoValidacion.ERROR
            log(f"  {sol.ruc}: error al validar (sigo): {e}", "ERROR")
        finally:
            # Nunca conservar la clave cifrada más allá del intento.
            sol.clave_sol_cifrada = None
            sol.procesado_at = ahora_lima()
            await session.commit()
    return len(pendientes)


def _debe_recordar(modo, dias_a_vencer: int, dias_desde_activacion: int) -> bool:
    """¿Toca recordar hoy según el modo? (dias_a_vencer = venc - hoy)."""
    if dias_a_vencer < 0:
        return False                       # ya venció
    if modo == ModoRecordatorio.HASTA_VENCER:
        return True
    if modo == ModoRecordatorio.ULTIMOS_3:
        return 0 <= dias_a_vencer <= 3
    if modo == ModoRecordatorio.PROXIMOS_3:
        return dias_desde_activacion < 3
    return False


async def _procesar_recordatorios(session) -> int:
    """"Recuérdame esto" (zAlerta-13 P1): reenvía push recordatorio según el modo,
    máximo 1 vez al día y solo en los horarios definidos. Desactiva los vencidos."""
    ahora = ahora_lima()
    if ahora.hour not in HORAS_RECORDATORIO:
        return 0   # fuera de los horarios 8/12/17: no spamear
    hoy = ahora.date()
    activos = list(await session.scalars(
        select(Recordatorio).where(Recordatorio.activo.is_(True))))
    enviados = 0
    for rec in activos:
        venc = rec.fecha_vencimiento
        if not venc:
            continue
        dias_a_vencer = (venc.date() - hoy).days
        if dias_a_vencer < 0:
            rec.activo = False             # venció → dejar de recordar
            continue
        # Ya enviado hoy → no repetir.
        if rec.ultimo_envio_at and rec.ultimo_envio_at.date() == hoy:
            continue
        dias_desde = (hoy - rec.creado_at.date()).days
        if not _debe_recordar(rec.modo, dias_a_vencer, dias_desde):
            continue
        notif = await session.get(Notificacion, rec.notificacion_id)
        if not notif:
            rec.activo = False
            continue
        etq = ETIQUETA_TIPO_DOCUMENTO.get(
            notif.tipo_documento_enum.value if notif.tipo_documento_enum else None,
            notif.tipo_documento or "Notificación")
        fecha_txt = venc.astimezone(TZ_LIMA).strftime("%d/%m/%Y")
        try:
            # Enrutar por la columna presente: persona_id (login por DNI) o
            # usuario_id (legacy). Un recordatorio de login-persona lleva
            # usuario_id NULL → debe notificarse por persona, no se pierde.
            titulo_rec = "Recordatorio de alerta.pe"
            body_rec = f"{etq} vence el {fecha_txt}. No dejes pasar el plazo."
            if rec.persona_id:
                await push_service.notificar_persona(
                    session, rec.persona_id, titulo_rec, body_rec, url="/resumen")
            elif rec.usuario_id:
                await push_service.notificar_usuario(
                    session, rec.usuario_id, titulo_rec, body_rec, url="/resumen")
            enviados += 1
        except Exception as e:
            log(f"  recordatorio {rec.id}: push falló (sigo): {e}", "WARN")
        rec.ultimo_envio_at = ahora
    await session.commit()
    if enviados:
        log(f"RECORDATORIOS: {enviados} push enviado(s).", "OK")
    return enviados


def _sunafil_habilitado(ruc: str) -> bool:
    """SUNAFIL en el worker está OFF salvo que la env `SUNAFIL_RUCS` liste el RUC
    (coma-separado) o sea '*' (todos). Arranque CONTROLADO: por defecto (env vacía)
    NO corre para nadie, así se activa primero para un RUC de prueba y luego se amplía."""
    raw = os.getenv("SUNAFIL_RUCS", "").strip()
    if not raw:
        return False
    rucs = {r.strip() for r in raw.split(",") if r.strip()}
    return "*" in rucs or ruc in rucs


async def _procesar_sunafil_seguro(session, contrib) -> None:
    """Paso SUNAFIL del ciclo (gated). Lee+ingesta la casilla SUNAFIL; el push se
    agrupa aparte por `notificado_push` (solo NO-leídas nuevas). AISLADO: cualquier
    fallo se loguea, hace rollback y NO rompe el ciclo ni a los demás contribuyentes.
    Las categorías con mapeo no validado (FISC/COBR/AFOR) registran su señal sin
    frenar al resto (ver procesar_sunafil)."""
    try:
        await procesar_sunafil(session, contrib, diagnostico=False)
    except Exception as e:
        log(f"  {contrib.ruc}: SUNAFIL falló (aislado, sigo): {e}", "ERROR")
        try:
            await session.rollback()
        except Exception:
            pass


async def _procesar_fondo(session, full: bool = False) -> int:
    """Scrapea por frescura vencida (ciclo de fondo, no fuerza).

    zAlerta-48 FASE B: corre SIEMPRE (día y noche); la FRESCURA (FRESCURA_HORAS)
    limita a ~1 revisión/RUC cada pocas horas, sin martillear. De DÍA va
    INCREMENTAL (full=False, ~20s/RUC); de NOCHE va FULL (full=True), que es la
    red de seguridad de zAlerta-46 (recupera cualquier hueco + sella
    ultimo_barrido_full_at). El push NO se envía aquí (se agrupa por horario).
    """
    # Excluir estudios DEMO (para videos): siguen activos y visibles en la app,
    # pero el worker NO los scrapea (join + es_demo=False). estudio_id es NOT NULL
    # (FK), así que el inner join no descarta ningún contribuyente real.
    activos = list(await session.scalars(
        select(Contribuyente)
        .join(EstudioContable, EstudioContable.id == Contribuyente.estudio_id)
        .options(selectinload(Contribuyente.credencial))
        .where(Contribuyente.estado == EstadoContribuyente.ACTIVO,
               EstudioContable.es_demo.is_(False))))

    ok = fallo = timeout = 0
    for contrib in activos:
        antes_scr = contrib.ultimo_scrapeo_at
        estado = await _procesar_ruc_aislado(session, contrib, forzar=False, full=full)
        if estado == "ok":
            ok += 1
        elif estado == "timeout":
            timeout += 1
        else:
            fallo += 1
        # SUNAFIL (arranque controlado por SUNAFIL_RUCS): solo si está habilitado,
        # SUNAT leyó OK esta pasada y realmente scrapeó (misma frescura → no
        # martillea la casilla). Aislado: su fallo no rompe el ciclo.
        if (estado == "ok" and _sunafil_habilitado(contrib.ruc)
                and contrib.ultimo_scrapeo_at != antes_scr):
            await _procesar_sunafil_seguro(session, contrib)
    _procesar_fondo.ultimo_conteo = {   # lo lee ciclo() para el latido
        "total": len(activos), "ok": ok, "fallo": fallo, "timeout": timeout}
    return len(activos)


def _nombre_contrib(contrib) -> str:
    """Razón social si la hay; si no, el RUC. Nunca vacío (para el push)."""
    if contrib is None:
        return "tu contribuyente"
    return (contrib.razon_social or "").strip() or contrib.ruc


def _copy_push(nuevos, contribs, deuda: int) -> tuple[str, str]:
    """Título y cuerpo del push. Incluye la RAZÓN SOCIAL del contribuyente para que
    el contador sepa DE QUÉ empresa es el aviso sin abrir la app. Sigue respetando la
    FUENTE (SUNAT ≠ SUNAFIL) para no mandarlo al buzón equivocado. Un destinatario
    puede traer avisos de VARIOS RUCs en el mismo lote → se distingue 1 empresa vs.
    varias. SOLO arma el texto; no cambia el disparo ni la dedup.

    `nuevos`   : list[Notificacion] del destinatario (ya deduplicadas).
    `contribs` : dict {contribuyente_id: Contribuyente} para la razón social.
    `deuda`    : nº de avisos SUNAT con deuda (señal de urgencia)."""
    total = len(nuevos)
    por_cid = defaultdict(list)
    for n in nuevos:
        por_cid[n.contribuyente_id].append(n)

    n_sunafil = sum(1 for n in nuevos if (n.fuente or "sunat") == "sunafil")
    n_sunat = total - n_sunafil

    def _buzon() -> str:
        if n_sunafil and n_sunat:
            return "tus buzones SUNAT y SUNAFIL"
        if n_sunafil:
            return "tu Casilla SUNAFIL"
        return "tu Buzón SUNAT"

    # ── UN solo contribuyente: título = razón social, cuerpo con el aviso ──
    if len(por_cid) == 1:
        cid, lst = next(iter(por_cid.items()))
        titulo = _nombre_contrib(contribs.get(cid))
        if total == 1:
            asunto = (lst[0].asunto or "").strip()
            body = f"1 aviso nuevo: {asunto}" if asunto else f"1 aviso nuevo en {_buzon()}."
            if deuda > 0:
                body = body.rstrip(".") + ". Deuda por atender."
        else:
            extra = f", {deuda} con deuda por atender" if deuda > 0 else ""
            body = f"{total} avisos nuevos en {_buzon()}{extra}. Toca RESUMEN para revisarlos."
        return (titulo, body)

    # ── VARIOS contribuyentes en el mismo lote del destinatario ──
    nombres = [_nombre_contrib(contribs.get(cid)) for cid in por_cid]
    if len(nombres) <= 2:
        lista = " y ".join(nombres)
    else:
        lista = f"{nombres[0]}, {nombres[1]} y {len(nombres) - 2} más"
    extra = f", {deuda} con deuda" if deuda > 0 else ""
    titulo = f"Novedades en {_buzon()}"
    body = (f"{total} avisos nuevos en {len(por_cid)} empresas{extra}: {lista}. "
            f"Toca RESUMEN para revisarlos.")
    return (titulo, body)


# Ventana de RECENCIA del push (default 30 días, env PUSH_VENTANA_BACKLOG_DIAS):
# si una notif se PUBLICÓ (fecha_publica) más de N días ANTES de entrar a la BD
# (creado_at), es BACKLOG histórico recién descubierto por el barrido, no una
# novedad. 30 cubre notifs legítimamente recientes (y outages largos del worker,
# donde la brecha publicación↔descubrimiento sigue chica) sin re-anunciar histórico.
PUSH_VENTANA_BACKLOG = timedelta(days=int(os.getenv("PUSH_VENTANA_BACKLOG_DIAS", "30")))


def _es_novedad(n, ahora) -> bool:
    """True si la notif es NOTICIA reciente; False si es BACKLOG histórico recién
    descubierto (p.ej. un doc de 2015 que aparece hoy). Señal robusta: brecha entre
    la publicación oficial (fecha_publica_sunat) y el descubrimiento (creado_at).
    Sin fecha_publica → se trata como novedad (no arriesgar a callar algo legítimo;
    SUNAFIL trae su propio silenciado en la ingesta). El backlog NO se anuncia pero
    SÍ se marca como visto (queda visible en el panel, no vuelve a colar)."""
    fp = n.fecha_publica_sunat
    if fp is None:
        return True
    return (n.creado_at or ahora) - fp <= PUSH_VENTANA_BACKLOG


async def _enviar_push_agrupado(session) -> int:
    """PUSH AGRUPADO por horarios fijos (zAlerta-48 FASE C + zAlerta-67).

    Solo en HORAS_PUSH. Reúne las notificaciones nuevas (notificado_push=False) y
    las dirige a CADA DESTINATARIO del buzón — PERSONAS con acceso nominal vigente
    (modelo nuevo) y USUARIOS viejos (respaldo dual) — enviando UN push por
    destinatario ("Tienes N avisos nuevos…"). Deduplica por endpoint (un mismo
    dispositivo suscrito en dos cuentas no recibe doble). Cada persona recibe lo
    suyo aunque otra ya haya sido notificada; se registra en push_enviado para no
    re-enviar a la MISMA persona (y alimenta la Capa 3). SOPORTE_GLOBAL no recibe
    push de buzones ajenos (personas_del_buzon solo mira accesos nominales)."""
    ahora = ahora_lima()
    if ahora.hour not in HORAS_PUSH:
        return 0
    notifs = list(await session.scalars(
        select(Notificacion).where(Notificacion.notificado_push.is_(False))))
    if not notifs:
        return 0

    # Guard de RECENCIA (zAlerta-48): el backlog histórico recién descubierto por el
    # barrido NO se anuncia como "novedad" (entrena a ignorar el push). Se separa:
    # no entra al push, pero el bucle de cierre (abajo) lo marca notificado_push=True
    # igual → queda visible en el panel y no vuelve a colar. Espejo permanente del
    # arranque-silencioso, que solo cubre la PRIMERA ingesta del cliente.
    novedades = [n for n in notifs if _es_novedad(n, ahora)]
    backlog = len(notifs) - len(novedades)
    if backlog:
        log(f"PUSH: {backlog} histórica(s) NO anunciada(s) (backlog recién "
            f"descubierto; se marcan como vistas).", "OK")
    if not novedades:
        for n in notifs:                     # nada nuevo real: solo silenciar backlog
            n.notificado_push = True
            n.notificado_push_at = ahora
        await session.commit()
        return 0

    por_contrib = defaultdict(list)
    for n in novedades:
        por_contrib[n.contribuyente_id].append(n)
    contribs = {c.id: c for c in await session.scalars(
        select(Contribuyente).where(Contribuyente.id.in_(list(por_contrib.keys()))))}

    # Destinatario = ("p", persona_id) | ("u", usuario_id) → sus notifs + deuda.
    recip = defaultdict(lambda: {"notifs": [], "deuda": 0})
    for cid, lst in por_contrib.items():
        contrib = contribs.get(cid)
        if not contrib:
            continue
        deuda = sum(1 for n in lst if n.tipo_documento_enum in _DEUDA_TIPOS)
        for pid in await push_service.personas_del_buzon(session, contrib):
            recip[("p", pid)]["notifs"].extend(lst)
            recip[("p", pid)]["deuda"] += deuda
        for uid in await _usuarios_de(session, contrib):
            recip[("u", uid)]["notifs"].extend(lst)
            recip[("u", uid)]["deuda"] += deuda

    enviados_endpoints = set()   # dedup global por endpoint (mismo device, 2 cuentas)
    avisados = 0
    for (kind, rid), d in recip.items():
        lst = d["notifs"]
        # Personas: excluir lo YA enviado a ELLA (no re-avisar a la misma persona).
        if kind == "p":
            ya = set(await session.scalars(
                select(PushEnviado.notificacion_id).where(
                    PushEnviado.persona_id == rid,
                    PushEnviado.notificacion_id.in_([n.id for n in lst]))))
            nuevos = [n for n in lst if n.id not in ya]
        else:
            nuevos = lst
        if not nuevos:
            continue
        if kind == "p":
            subs = list(await session.scalars(select(PushSuscripcion).where(
                PushSuscripcion.persona_id == rid, PushSuscripcion.activa.is_(True))))
        else:
            subs = list(await session.scalars(select(PushSuscripcion).where(
                PushSuscripcion.usuario_id == rid, PushSuscripcion.activa.is_(True))))
        subs = [s for s in subs if s.endpoint not in enviados_endpoints]

        # Copy según FUENTE + RAZÓN SOCIAL del/los contribuyente(s) del destinatario.
        titulo, body = _copy_push(nuevos, contribs, d["deuda"])
        payload = json.dumps({
            "title": titulo, "body": body,
            "url": "/resumen?from=push", "acciones": True,
            "tag": "alertape-buzon", "requiere": (d["deuda"] > 0)})

        envio_ok = False
        for s in subs:
            try:
                status = await asyncio.to_thread(
                    push_service._enviar_webpush_sync, s, payload)
            except Exception as e:
                log(f"  push {kind}:{str(rid)[:8]} sub falló (sigo): {e}", "WARN")
                continue
            if status in (400, 404, 410):
                s.activa = False
            else:
                enviados_endpoints.add(s.endpoint)
                envio_ok = True
        if envio_ok:
            avisados += 1
            # Ledger por-persona: solo lo REALMENTE avisado (verdad para Capa 3).
            if kind == "p":
                for n in nuevos:
                    session.add(PushEnviado(persona_id=rid, notificacion_id=n.id))

    # Cierre del ciclo (legacy): evita reprocesar las mismas en el próximo horario.
    for n in notifs:
        n.notificado_push = True
        n.notificado_push_at = ahora
    await session.commit()
    log(f"PUSH AGRUPADO ({ahora.hour}h): {len(novedades)} novedad(es) "
        f"(+{backlog} backlog silenciado) → {avisados} destinatario(s).", "OK")
    return avisados


async def ciclo() -> None:
    """Un ciclo: primero solicitudes manuales (prioridad), luego frescura."""
    inicio = ahora_lima()
    # MEDICIÓN de la fuga: hilos vivos al arrancar el ciclo. Si crece ciclo a
    # ciclo, hay navegadores/hilos que no se soltaron (ver MAX_HILOS). Además la
    # RAM del CONTENEDOR (cgroup): incluye a los Chromium (ahora subprocesos), así
    # que si uno se cuelga por memoria se ve aquí (incidente 02/12).
    hilos = threading.active_count()
    ram = recursos.memoria_texto()
    log(f"Ciclo: inicio (hilos activos={hilos}" + (f" · {ram}" if ram else "") + ").")
    async with get_session() as session:
        # Validaciones, solicitudes manuales y recordatorios: SIEMPRE (los
        # recordatorios solo disparan en sus horarios 8/12/17).
        await _procesar_validaciones_credencial(session)
        await _procesar_recordatorios(session)
        await _procesar_solicitudes_manuales(session)
        # Revisión de fondo SIEMPRE (zAlerta-48 FASE B): de noche FULL (seguridad),
        # de día INCREMENTAL (~20s/RUC). La frescura limita la frecuencia (~cada
        # FRESCURA_HORAS h), sin martillear. El push va aparte, por horario.
        full = _en_ventana_nocturna()
        n = await _procesar_fondo(session, full=full)
        c = getattr(_procesar_fondo, "ultimo_conteo",
                    {"total": n, "ok": n, "fallo": 0, "timeout": 0})
        log(f"Ciclo completo ({n} activo(s); ok={c['ok']} fallo={c['fallo']} "
            f"timeout={c['timeout']}; modo "
            f"{'FULL nocturno' if full else 'incremental diurno'}).", "OK")
        # Push AGRUPADO en horarios fijos (zAlerta-48 FASE C).
        await _enviar_push_agrupado(session)
        # LATIDO: sella el fin de un ciclo completo (lo vigila el watchdog externo).
        await _actualizar_latido(session, inicio, c["total"], c["ok"],
                                 c["fallo"], c["timeout"], hilos=hilos)


async def main() -> None:
    log("═══ alerta.pe — worker de scraping (Playwright) ═══")
    log(f"Intervalo: {INTERVALO_SEGUNDOS}s · Frescura fondo: {FRESCURA_HORAS}h · "
        f"Red de seguridad: exit(1) si {MAX_CICLOS_ERROR} ciclos con error "
        f"seguidos o hilos > {MAX_HILOS}.")
    ciclos_error = 0
    while True:
        try:
            await ciclo()
            ciclos_error = 0                       # ciclo OK → corta la racha
        except Exception as e:
            # Un fallo de ciclo NO mata al worker… salvo que se repita (abajo).
            ciclos_error += 1
            hilos = threading.active_count()
            log(f"Error en el ciclo {ciclos_error}/{MAX_CICLOS_ERROR} "
                f"(hilos={hilos}; continúo): {e}", "ERROR")
            await _registrar_incidente(f"ciclo: {e}", hilos, ciclos_error)
            if ciclos_error >= MAX_CICLOS_ERROR:
                await _registrar_incidente(
                    f"SALIDA exit(1): {ciclos_error} ciclos con error seguidos. "
                    f"Último: {e}", hilos, ciclos_error)
                log(f"RED DE SEGURIDAD: {ciclos_error} ciclos con error seguidos. "
                    f"Salgo con exit(1) para que Railway reinicie limpio.", "ERROR")
                os._exit(1)
        # Chequeo de FUGA DE HILOS al margen de si el ciclo erró: un timeout deja
        # el hilo del navegador vivo SIN reventar el ciclo, así que la acumulación
        # no la ve el contador de errores — la ve este umbral.
        hilos = threading.active_count()
        if hilos > MAX_HILOS:
            await _registrar_incidente(
                f"SALIDA exit(1): {hilos} hilos activos (umbral {MAX_HILOS}); "
                f"fuga de navegadores Playwright tras timeouts.",
                hilos, ciclos_error)
            log(f"RED DE SEGURIDAD: {hilos} hilos activos > umbral {MAX_HILOS}. "
                f"Salgo con exit(1) para que Railway reinicie limpio.", "ERROR")
            os._exit(1)
        await asyncio.sleep(INTERVALO_SEGUNDOS)


if __name__ == "__main__":
    asyncio.run(main())
