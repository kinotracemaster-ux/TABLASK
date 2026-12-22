import json
from datetime import datetime
from typing import List, Dict, Any
from .models import FieldSubscription, Connection, ShopifySubscription, ApiSubscription, Project, Process
from .services import get_sheet_data, write_sheet_data_surgical
from .database import SessionLocal
from .pricing import aplicar_multiplicador, aplicar_reserva

def propagate_changes(project_id: int, changes: List[Dict[str, Any]], new_rows: List[Dict[str, Any]]):
    """
    Función para ejecutarse en background (BackgroundTasks).
    Revisa si algún campo cambiado o nueva fila afecta a alguna suscripción activa,
    y propaga los cambios a las hojas hijas. Después empuja precio/stock de los
    SKUs afectados a las suscripciones Shopify activas (fase B), y las filas
    afectadas a los canales API genéricos suscritos.

    IMPORTANTE: abre su propia sesión de DB. La sesión del request que originó
    la tarea ya está cerrada cuando esto corre, por lo que no debe reutilizarse.
    """
    if not changes and not new_rows:
        return

    db = SessionLocal()
    try:
        _propagate_changes(db, project_id, changes, new_rows)
        _push_shopify_subscriptions(db, changes, new_rows)
        _push_api_subscriptions(db, changes, new_rows)
    finally:
        db.close()


def _propagate_changes(db, project_id: int, changes: List[Dict[str, Any]], new_rows: List[Dict[str, Any]]):

    # Extraer qué campos (columnas de la maestra) fueron modificados
    modified_fields = set()
    for ch in changes:
        modified_fields.add(ch["field"])
    for nr in new_rows:
        modified_fields.update(nr["fields"].keys())

    # Buscar suscripciones activas
    subscriptions = db.query(FieldSubscription).filter(
        FieldSubscription.project_id == project_id,
        FieldSubscription.is_active == True
    ).all()

    for sub in subscriptions:
        try:
            mappings = json.loads(sub.field_mappings) if isinstance(sub.field_mappings, str) else sub.field_mappings
            # mappings es {"columna_maestra": "columna_hija"}
            
            # 1. ¿Le afecta este diff a esta hija?
            intersecting_fields = modified_fields.intersection(mappings.keys())
            if not intersecting_fields:
                continue # A esta hija no le importa ningún campo que cambió
                
            # 2. Leer hoja hija
            target_conn = db.query(Connection).filter(Connection.id == sub.target_connection_id).first()
            if not target_conn:
                continue
                
            target_raw = get_sheet_data(target_conn, f"{sub.target_sheet_name}!A1:Z")
            if not target_raw:
                # Si la hoja está vacía, iniciamos con cabeceras
                target_headers = [sub.sku_column_target] + list(set(mappings.values()))
                target_raw = [target_headers]
            else:
                target_headers = target_raw[0]

            # Asegurar que todas las columnas mapeadas existan en destino
            for tgt_col in mappings.values():
                if tgt_col not in target_headers:
                    target_headers.append(tgt_col)
            target_raw[0] = target_headers
            
            if sub.sku_column_target not in target_headers:
                # Si no tiene la llave principal, no podemos propagar
                continue
                
            target_sku_idx = target_headers.index(sub.sku_column_target)
            
            # Indexar hija
            target_by_sku = {}
            for i, row in enumerate(target_raw[1:]):
                sku_val = row[target_sku_idx] if target_sku_idx < len(row) else ""
                if sku_val:
                    padded_row = row + [""] * (len(target_headers) - len(row))
                    target_by_sku[sku_val] = {"index": i + 1, "data": padded_row}

            # 3. Filtrar diffs para esta hija
            sub_changes = []
            sub_new_rows = []
            
            # Aplicar cambios a SKUs existentes en la hija
            for change in changes:
                master_field = change["field"]
                if master_field in mappings:
                    sku = change["sku"]
                    if sku in target_by_sku:
                        tgt_field = mappings[master_field]
                        old_tgt_val = target_by_sku[sku]["data"][target_headers.index(tgt_field)]
                        new_val = change["new"]
                        
                        if old_tgt_val != new_val:
                            sub_changes.append({
                                "sku": sku,
                                "field": tgt_field,
                                "old": old_tgt_val,
                                "new": new_val,
                                "row_index": target_by_sku[sku]["index"]
                            })
                            
            # Propagar nuevas filas si la hija acepta adiciones (por defecto sí)
            for new_row in new_rows:
                # Solo extraemos los campos que la hija está suscrita
                sub_row_fields = {}
                for master_field, val in new_row["fields"].items():
                    if master_field in mappings:
                        sub_row_fields[mappings[master_field]] = val
                
                if sub_row_fields: # Si tiene algún campo relevante
                    sub_new_rows.append({
                        "sku": new_row["sku"],
                        "fields": sub_row_fields
                    })

            # 4. Escribir cambios quirúrgicamente en la hija
            if sub_changes or sub_new_rows:
                total_rows_before = len(target_raw) - 1 # Original data rows before adding
                write_sheet_data_surgical(
                    target_conn.spreadsheet_id, 
                    sub.target_sheet_name, 
                    target_headers, 
                    sub_changes, 
                    sub_new_rows, 
                    total_rows_before
                )
                
                # Opcional: Registrar en un log el éxito
                print(f"Propagado exitosamente a suscripción {sub.name}: {len(sub_changes)} cambios, {len(sub_new_rows)} nuevas filas")

        except Exception as e:
            print(f"Error propagando a suscripción {sub.name}: {str(e)}")
            # Log_event podría llamarse aquí también


# ═══════════════════════════════════════════════════════════════════
# ██ Maestra → Shopify (fase B): empujar el diff a las tiendas suscritas
# ═══════════════════════════════════════════════════════════════════

def build_shopify_updates(changes: List[Dict[str, Any]], new_rows: List[Dict[str, Any]],
                          price_col: str, stock_col: str,
                          compare_col: str = None, barcode_col: str = None,
                          title_col: str = None, product_type_col: str = None,
                          price_multiplier: float = 1.0, stock_reserve: int = 0) -> List[Dict[str, Any]]:
    """
    Convierte el diff de la Maestra en updates por SKU para Shopify:
    [{"sku": ..., "price"?: ..., "stock"?: ..., "compare_at_price"?: ..., "barcode"?: ...,
      "title"?: ..., "product_type"?: ...}].

    Solo entran los SKUs cuyo(s) campo(s) mapeado(s) cambiaron en ESTA corrida
    (escritura quirúrgica también hacia afuera: no se re-empujan los 3.000
    productos). Las filas nuevas de la Maestra se incluyen por si ya existen en la
    tienda; si no cruzan, push_updates las reporta como not_found y NUNCA las crea.
    """
    by_sku: Dict[str, Dict[str, Any]] = {}
    # {columna_maestra: clave_en_update}
    field_map = {}
    if price_col:        field_map[price_col] = "price"
    if stock_col:        field_map[stock_col] = "stock"
    if compare_col:      field_map[compare_col] = "compare_at_price"
    if barcode_col:      field_map[barcode_col] = "barcode"
    if title_col:        field_map[title_col] = "title"
    if product_type_col: field_map[product_type_col] = "product_type"

    def entry(sku):
        return by_sku.setdefault(sku, {"sku": sku})

    def valor(key, raw):
        # El margen del canal aplica SOLO al precio; la reserva SOLO al stock
        # (ver backend/pricing.py).
        if key == "price":
            return aplicar_multiplicador(raw, price_multiplier)
        if key == "stock":
            return aplicar_reserva(raw, stock_reserve)
        return raw

    for ch in changes:
        key = field_map.get(ch.get("field"))
        if key:
            entry(ch["sku"])[key] = valor(key, ch.get("new"))

    for nr in new_rows:
        fields = nr.get("fields", {}) or {}
        for col, key in field_map.items():
            if str(fields.get(col, "") or "").strip() != "":
                entry(nr["sku"])[key] = valor(key, fields[col])

    return list(by_sku.values())


def _push_shopify_subscriptions(db, changes: List[Dict[str, Any]], new_rows: List[Dict[str, Any]]):
    """Empuja el diff a cada suscripción Shopify activa. Cada tienda va en su
    propio try/except: un fallo contra Shopify se loggea pero no aborta ni la
    propagación a hojas hijas ni a las demás tiendas."""
    subs = db.query(ShopifySubscription).filter(ShopifySubscription.is_active == True).all()
    if not subs:
        return

    from .routers.logs import log_event

    for sub in subs:
        try:
            updates = build_shopify_updates(changes, new_rows, sub.price_column_master, sub.stock_column_master,
                                            sub.compare_price_column_master, sub.barcode_column_master,
                                            sub.title_column_master, sub.product_type_column_master,
                                            price_multiplier=sub.price_multiplier or 1.0,
                                            stock_reserve=sub.stock_reserve or 0)
            if not updates:
                continue  # El diff no tocó ningún campo mapeado: nada que enviar a esta tienda

            shop_conn = db.query(Connection).filter(Connection.id == sub.connection_id).first()
            if not shop_conn or shop_conn.connection_type != "shopify":
                continue

            from .services import _create_connector
            connector = _create_connector(shop_conn)
            summary = connector.push_updates(
                updates,
                do_price=bool(sub.price_column_master) and any("price" in u for u in updates),
                do_stock=bool(sub.stock_column_master) and any("stock" in u for u in updates),
                do_compare_price=bool(sub.compare_price_column_master) and any("compare_at_price" in u for u in updates),
                do_barcode=bool(sub.barcode_column_master) and any("barcode" in u for u in updates),
                do_title=bool(sub.title_column_master) and any("title" in u for u in updates),
                do_product_type=bool(sub.product_type_column_master) and any("product_type" in u for u in updates),
                dry_run=False,
                location_id=sub.location_id or None,
            )

            sub.last_pushed_at = datetime.utcnow()
            sub.last_push_summary = json.dumps(summary)
            db.commit()

            log_event(
                db=db,
                event_type="SHOPIFY_SUB_PUSH",
                status="success" if not summary.get("errors") else "warning",
                message=(f"Destino Shopify '{sub.name}': {summary['price_updated']} precios, "
                         f"{summary['stock_updated']} stock, {summary['not_found_count']} sin cruzar (no se crean)."),
                rows_affected=summary["price_updated"] + summary["stock_updated"],
            )
        except Exception as e:
            import traceback
            try:
                log_event(
                    db=db,
                    event_type="SHOPIFY_SUB_PUSH",
                    status="error",
                    message=f"Destino Shopify '{sub.name}' falló: {str(e)[:200]}",
                    technical_detail=traceback.format_exc(),
                )
            except Exception:
                print(f"Error empujando a Shopify '{sub.name}': {e}")


# ═══════════════════════════════════════════════════════════════════
# ██ Maestra → API genérica: empujar el diff a los canales API suscritos
# ═══════════════════════════════════════════════════════════════════

def _master_context_or_none(db):
    """(master_conn, master_sheet, sku_column) de la Maestra global, o None si
    falta algo. Versión para background: no lanza HTTPException, solo desiste."""
    project = db.query(Project).filter(Project.master_connection_id.isnot(None)).first()
    if not project:
        return None
    master_conn = db.query(Connection).filter(Connection.id == project.master_connection_id).first()
    if not master_conn:
        return None
    sku_column = project.master_sku_column
    if not sku_column:
        # Mismo fallback que el push-now: inferir desde los procesos activos.
        counts = {}
        for p in db.query(Process).filter(Process.is_active == True).all():
            if p.sku_column_master:
                counts[p.sku_column_master] = counts.get(p.sku_column_master, 0) + 1
        sku_column = max(counts, key=counts.get) if counts else None
    if not sku_column:
        return None
    return master_conn, project.master_sheet_name, sku_column


def _push_api_subscriptions(db, changes: List[Dict[str, Any]], new_rows: List[Dict[str, Any]]):
    """Empuja a cada canal API activo SOLO las filas de los SKUs tocados en
    esta corrida (diff quirúrgico, mismo principio que Shopify). Lee la Maestra
    una sola vez (recién escrita, caché ya invalidada) y arma el payload de
    cada canal con su plantilla. Un fallo se loggea y no aborta nada."""
    subs = db.query(ApiSubscription).filter(ApiSubscription.is_active == True).all()
    if not subs:
        return

    from .api_push import affected_skus_from_diff, rows_from_master, send_rows
    from .routers.logs import log_event

    skus = affected_skus_from_diff(changes, new_rows)
    if not skus:
        return

    ctx = _master_context_or_none(db)
    if not ctx:
        return
    master_conn, master_sheet, sku_column = ctx

    try:
        master_raw = get_sheet_data(master_conn, f"{master_sheet}!A1:Z")
    except Exception as e:
        print(f"No se pudo leer la Maestra para el push API: {e}")
        return

    for sub in subs:
        try:
            spec = json.loads(sub.transform_spec) if sub.transform_spec else None
            rows = rows_from_master(master_raw, transform_spec=spec,
                                    only_skus=skus, sku_column=sku_column)
            if not rows:
                continue

            summary = send_rows(sub, rows)
            sub.last_pushed_at = datetime.utcnow()
            sub.last_push_summary = json.dumps(summary, ensure_ascii=False)
            db.commit()

            log_event(
                db=db,
                event_type="API_SUB_PUSH",
                status="success" if summary.get("ok") else "error",
                message=(f"Canal API '{sub.name}': {summary.get('sent', 0)} filas enviadas "
                         f"(HTTP {summary.get('status_code')})." if summary.get("ok")
                         else f"Canal API '{sub.name}' falló: {summary.get('error') or summary.get('response_excerpt', '')}"),
                rows_affected=summary.get("sent", 0),
            )
        except Exception as e:
            import traceback
            try:
                log_event(
                    db=db,
                    event_type="API_SUB_PUSH",
                    status="error",
                    message=f"Canal API '{sub.name}' falló: {str(e)[:200]}",
                    technical_detail=traceback.format_exc(),
                )
            except Exception:
                print(f"Error empujando al canal API '{sub.name}': {e}")
