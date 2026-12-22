"""Hoja master en solo lectura (decisión del dueño, 17-dic-2026).

Varias herramientas escribían la misma Hoja master (TablasK, el visor de Kino y
cargas a mano) y se pisaban. Desde ahora:

  - el VISOR es la única puerta de ENTRADA a la Hoja master (SYS y KYTE);
  - TablasK solo la LEE y lleva sus datos a Shopify (× 2,8, reserva).

Con TABLASK_MAESTRA_SOLO_LECTURA=1 (por defecto) TablasK no escribe en la
pestaña de la Maestra: las Fuentes no corren hacia ella y cualquier escritura
que se escape se frena acá, en el único punto por donde pasan todas
(services.write_sheet_data*). Las hojas hijas (Shopi-Poe, Shopi-Kino) siguen
permitidas. Poner TABLASK_MAESTRA_SOLO_LECTURA=0 vuelve al modo viejo.
"""
import os

from fastapi import HTTPException

# La Hoja master de Kino («MAESTRA DE PRODUCTOS KINO»).
HOJA_MASTER_ID = "1fjpAJUk_wfAR5lcxRza7Zqn18yLqh_w_Q-FmSfgtXTM"
PESTANAS_MAESTRA = {"master", "maestra"}

MENSAJE = ("La Hoja master es de solo lectura para TablasK: la actualiza el visor de Kino "
           "(archivos SYS y KYTE). TablasK solo la lee y la lleva a Shopify.")


# Fase 3 de unificación (22-dic-2026): el visor (main) es también el único que
# escribe en Shopify. TablasK solo lee la tienda y compara.
MENSAJE_SHOPIFY = ("TablasK ya no escribe en Shopify: el envío se hace desde el visor de Kino "
                   "(Admin → Shopify).")


def _encendido(nombre: str) -> bool:
    return os.getenv(nombre, "1").strip().lower() not in ("0", "false", "no", "off")


def solo_lectura() -> bool:
    return _encendido("TABLASK_MAESTRA_SOLO_LECTURA")


def shopify_solo_lectura() -> bool:
    return _encendido("TABLASK_SHOPIFY_SOLO_LECTURA")


def _maestra_enlazada():
    """(spreadsheet_id, pestaña) de la Maestra configurada en la app, o None."""
    try:
        from .database import SessionLocal
        from . import models
    except Exception:
        return None
    db = SessionLocal()
    try:
        p = db.query(models.Project).filter(models.Project.master_connection_id.isnot(None)).first()
        if not p:
            return None
        c = db.query(models.Connection).filter(models.Connection.id == p.master_connection_id).first()
        return (c.spreadsheet_id, p.master_sheet_name) if c else None
    except Exception:
        return None
    finally:
        db.close()


def es_maestra(spreadsheet_id, sheet_name) -> bool:
    hoja = (sheet_name or "").strip().lower()
    if spreadsheet_id == HOJA_MASTER_ID and hoja in PESTANAS_MAESTRA:
        return True
    enlazada = _maestra_enlazada()
    return bool(enlazada and spreadsheet_id == enlazada[0]
                and hoja in PESTANAS_MAESTRA | {(enlazada[1] or "").strip().lower()})


def frenar_si_maestra(spreadsheet_id, sheet_name) -> None:
    if solo_lectura() and es_maestra(spreadsheet_id, sheet_name):
        raise HTTPException(status_code=409, detail=MENSAJE)
