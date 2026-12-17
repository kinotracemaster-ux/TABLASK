from googleapiclient.discovery import build
from google.oauth2 import service_account
import os
import re
import time
import pandas as pd
from .sheets_retry import execute_with_retry


# --- Caché corta de lecturas de Sheets (para no pegar el límite de 60 lecturas/min) ---
# Clave: (spreadsheet_id, sheet_name) -> (timestamp, datos). TTL corto: colapsa
# relecturas de la misma hoja dentro de un mismo ciclo (ej. la Maestra al
# sincronizar varios procesos). Se invalida al escribir esa hoja.
_READ_CACHE = {}
_READ_CACHE_TTL = float(os.getenv("SHEETS_READ_CACHE_TTL", "45"))


# --- El Guardián inteligente (crear filas nuevas sin ser tan limitante ni tan
# creativo) ---
# En vez de bloquear por un umbral plano de coherencia (que trataba igual a un
# producto genuinamente nuevo y a un typo de formato), se mira si los SKUs
# "nuevos" son CASI IDÉNTICOS a alguno que ya está en la Maestra.
NEAR_DUP_RATIO = float(os.getenv("GUARDIAN_NEAR_DUP_RATIO", "0.85"))   # similitud (0..1) a partir de la cual un "nuevo" se considera casi-idéntico a un existente
BROKEN_FORMAT_MIN = float(os.getenv("GUARDIAN_BROKEN_FORMAT_MIN", "0.5"))  # fracción de nuevos casi-idénticos a partir de la cual se declara "formato roto" y se bloquea
NEW_ROWS_SUSPECT_SAMPLE = int(os.getenv("GUARDIAN_SUSPECT_SAMPLE", "80"))  # máximo de filas nuevas a evaluar (costo acotado en catálogos grandes)

# --- Marca de productos recién creados en la Master ---
# Los productos nuevos SÍ se crean (BASE da de alta), pero se marcan para que se
# vean resaltados y el humano los enriquezca/revise (no crear basura silenciosa).
# La marca vive en una columna de control 'estado'; si no existe, se agrega al
# final sin tocar las columnas ni los datos existentes. Solo se marca la fila
# recién creada; las filas ya existentes nunca se pisan.
ESTADO_COL = os.getenv("MASTER_ESTADO_COL", "estado")   # nombre de la columna de control
ESTADO_NUEVO = os.getenv("MASTER_ESTADO_NUEVO", "NUEVO")  # valor con que se marca un alta nueva


def _cache_get(spreadsheet_id, sheet_name):
    entry = _READ_CACHE.get((spreadsheet_id, sheet_name))
    if entry and (time.time() - entry[0]) < _READ_CACHE_TTL:
        # copia defensiva para que quien la use no mute la versión cacheada
        return [list(row) for row in entry[1]]
    return None


def _cache_put(spreadsheet_id, sheet_name, data):
    _READ_CACHE[(spreadsheet_id, sheet_name)] = (time.time(), [list(row) for row in data])


def invalidate_read_cache(spreadsheet_id=None, sheet_name=None):
    """Borra la caché de lectura. Llamar tras escribir una hoja para que la
    próxima lectura traiga datos frescos."""
    if spreadsheet_id is None:
        _READ_CACHE.clear()
        return
    for key in list(_READ_CACHE.keys()):
        if key[0] == spreadsheet_id and (sheet_name is None or key[1] == sheet_name):
            _READ_CACHE.pop(key, None)


# La normalización de SKU vive en sku_utils (única fuente de verdad, compartida
# con el conector de Shopify). Se re-exporta acá para no romper imports previos.
from .sku_utils import find_header_index, normalize_sku_for_match, sku_reference_base, sku_variant_suffix


# Configuración de credenciales (Service Account)
SCOPES = ['https://www.googleapis.com/auth/spreadsheets']
# En Railway u otro host, esto vendrá de variables de entorno o archivo seguro
SERVICE_ACCOUNT_FILE = os.getenv('GOOGLE_CREDENTIALS_FILE', '../credentials.json')

def get_sheets_service():
    creds_json = os.getenv('GOOGLE_CREDENTIALS_JSON')
    if creds_json:
        import json
        try:
            creds_dict = json.loads(creds_json)
            creds = service_account.Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
            return build('sheets', 'v4', credentials=creds)
        except Exception as e:
            print("Error cargando GOOGLE_CREDENTIALS_JSON:", e)
            return None

    if os.path.exists(SERVICE_ACCOUNT_FILE):
        creds = service_account.Credentials.from_service_account_file(
            SERVICE_ACCOUNT_FILE, scopes=SCOPES)
        return build('sheets', 'v4', credentials=creds)
    return None

from .connectors import get_connector

def _create_connector(connection):
    config = {
        "spreadsheet_id": connection.spreadsheet_id,
        "file_path": connection.file_path,
        "file_content": getattr(connection, "file_content", None),
        "file_name": connection.file_path,
        "drive_folder_id": getattr(connection, "drive_folder_id", None),
        "http_url": connection.http_url,
        "http_method": connection.http_method,
        "http_headers": connection.http_headers,
        "shopify_domain": connection.shopify_domain,
        "shopify_client_id": connection.shopify_client_id,
        "shopify_client_secret": connection.shopify_client_secret,
        "shopify_access_token": connection.shopify_access_token,
        "shopify_api_version": connection.shopify_api_version,
    }
    return get_connector(connection.connection_type, config)

def get_sheet_metadata(connection):
    """Obtiene los nombres de las hojas y sus encabezados usando conectores modulares."""
    if connection.connection_type == "local_file":
        # Leer los encabezados desde los bytes guardados en la DB (persisten a los
        # redeploys de Railway); si no hay bytes, caer al archivo en disco.
        import io
        content = getattr(connection, "file_content", None)
        name = (connection.file_path or "").lower()
        if content:
            src = io.BytesIO(content)
        elif connection.file_path and os.path.exists(connection.file_path):
            src = connection.file_path
        else:
            from fastapi import HTTPException
            raise HTTPException(status_code=400, detail=(
                "El archivo subido ya no está disponible (probablemente se perdió "
                "tras un redeploy del servidor). Volvé a subirlo para actualizar la fuente."
            ))
        result = {}
        if name.endswith('.csv'):
            df = pd.read_csv(src, nrows=0)
            result["CSV Data"] = df.columns.tolist()
        elif name.endswith(('.xls', '.xlsx')):
            xls = pd.ExcelFile(src)
            for sheet_name in xls.sheet_names:
                df = pd.read_excel(xls, sheet_name=sheet_name, nrows=0)
                result[sheet_name] = df.columns.tolist()
        return result

    if connection.connection_type == "google_drive":
        # El archivo vive en Drive: el conector baja el más reciente y devuelve
        # sus hojas y columnas, igual que si se hubiera subido a mano.
        return _create_connector(connection).metadata()

    if connection.connection_type == "shopify":
        # Shopify no tiene "hojas". Exponemos una pseudo-hoja "Products" con las
        # columnas planas (sku, price, inventory_quantity, ...) para el mapeo.
        connector = _create_connector(connection)
        return {"Products": connector.get_available_columns()}

    # Google Sheets logic usando api existente (para metadata es más simple directo por ahora)
    service = get_sheets_service()
    if not service:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Faltan credenciales de Google Sheets en el servidor (GOOGLE_CREDENTIALS_JSON no configurado).")
        
    sheet_metadata = execute_with_retry(service.spreadsheets().get(spreadsheetId=connection.spreadsheet_id))
    sheets = sheet_metadata.get('sheets', '')

    result = {}
    for sheet in sheets:
        title = sheet['properties']['title']
        range_name = f"{title}!A1:ZZZ1"
        response = execute_with_retry(service.spreadsheets().values().get(
            spreadsheetId=connection.spreadsheet_id, range=range_name))
        
        headers = response.get('values', [[]])[0] if response.get('values') else []
        result[title] = headers
        
    return result

def get_sheet_data(connection, range_name: str):
    """Obtiene los datos usando los conectores modulares."""
    # Extraer el nombre de la hoja de range_name (ej: "Inventario!A1:Z" -> "Inventario")
    sheet_name = range_name.split('!')[0] if '!' in range_name else range_name

    # Caché solo para Google Sheets (es el que tiene cuota). Local/HTTP no.
    cache_key = getattr(connection, "spreadsheet_id", None)
    if cache_key:
        cached = _cache_get(cache_key, sheet_name)
        if cached is not None:
            return cached

    connector = _create_connector(connection)
    # Obtener diccionarios y convertir a lista de listas para compatibilidad
    try:
        dict_data = connector.fetch_data(sheet_name)
    except Exception as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=f"Error en conector: {str(e)}")

    if not dict_data:
        return []

    # Convertir dict_data (lista de diccionarios) a lista de listas
    headers = list(dict_data[0].keys())
    result = [headers]
    for row in dict_data:
        result.append([str(row.get(h, "")) for h in headers])

    if cache_key:
        _cache_put(cache_key, sheet_name, result)

    return result

def write_sheet_data(spreadsheet_id: str, sheet_name: str, data: list) -> dict:
    """
    Escribe data (lista de listas, incluida cabecera) en un Google Sheet destino.
    Limpia el rango primero y luego escribe los datos frescos.
    data[0] debe ser la fila de cabeceras.
    """
    from .maestra_protegida import frenar_si_maestra
    frenar_si_maestra(spreadsheet_id, sheet_name)
    service = get_sheets_service()
    if not service:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Faltan credenciales de Google Sheets en el servidor (GOOGLE_CREDENTIALS_JSON no configurado).")

    range_name = f"{sheet_name}!A1"

    # 1. Limpiar el rango actual (A:ZZZ para no dejar columnas viejas sin borrar)
    execute_with_retry(service.spreadsheets().values().clear(
        spreadsheetId=spreadsheet_id,
        range=f"{sheet_name}!A:ZZZ"
    ))

    # 2. Escribir los datos nuevos
    # RAW (no USER_ENTERED): evita que Sheets reformatee los SKU (notación
    # científica, fechas, ceros a la izquierda), lo que rompía la coincidencia
    # de SKU y causaba productos duplicados en cada sincronización.
    body = {"values": data}
    result = execute_with_retry(service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=range_name,
        valueInputOption="RAW",
        body=body
    ))

    invalidate_read_cache(spreadsheet_id, sheet_name)
    return {"rows_written": result.get("updatedRows", 0)}

def column_index_to_letter(col_idx: int) -> str:
    """Convierte índice (0-based) a letra de columna (A, B, ..., Z, AA, AB...)"""
    letter = ""
    col_idx += 1
    while col_idx > 0:
        col_idx, remainder = divmod(col_idx - 1, 26)
        letter = chr(65 + remainder) + letter
    return letter

def write_sheet_data_surgical(spreadsheet_id: str, sheet_name: str, headers: list, changes: list, new_rows: list, total_rows_before: int) -> dict:
    """
    Escribe quirúrgicamente solo las celdas que cambiaron y añade nuevas filas.
    - changes: [{"field": "precio", "new": "120", "row_index": 1}, ...] (row_index 1 = Fila 2 en Sheet)
    - new_rows: [{"fields": {"precio": "90", "SKU": "NEW1"}}, ...]
    - total_rows_before: Cantidad de filas antes de añadir (para saber dónde apendizar)
    """
    from .maestra_protegida import frenar_si_maestra
    frenar_si_maestra(spreadsheet_id, sheet_name)
    service = get_sheets_service()
    if not service:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Faltan credenciales de Google Sheets.")

    updates = []

    # 0. Encabezados: al apendizar filas nuevas pueden haberse agregado columnas
    # nuevas (la columna de estado, o un campo recién mapeado) que todavía no
    # tienen título en la hoja. Reescribimos la fila 1 con los headers actuales
    # para que ninguna columna nueva quede sin encabezado (y su valor no caiga en
    # una columna anónima). Es idempotente: si ya coincide, no cambia nada.
    if new_rows and headers:
        last_col_h = column_index_to_letter(max(len(headers) - 1, 0))
        updates.append({
            "range": f"{sheet_name}!A1:{last_col_h}1",
            "values": [list(headers)],
        })

    # 1. Actualizaciones de celdas específicas
    # Agrupar por fila para minimizar el número de rangos si es posible, o simplemente mapear celdas
    for change in changes:
        try:
            col_idx = headers.index(change["field"])
            col_letter = column_index_to_letter(col_idx)
            # row_index 1 en array = Fila 2 en Google Sheets
            sheet_row = change["row_index"] + 1 
            range_name = f"{sheet_name}!{col_letter}{sheet_row}"
            
            updates.append({
                "range": range_name,
                "values": [[change["new"]]]
            })
        except ValueError:
            continue

    # 2. Añadir nuevas filas al final usando append.
    if new_rows:
        append_values = []
        for row_data in new_rows:
            new_row_values = [row_data["fields"].get(h, "") for h in headers]
            append_values.append(new_row_values)

        # Acotamos el rango-tabla a los datos reales (A1 : última_col última_fila).
        # Si solo se pasa "A1", Google busca la última fila con CUALQUIER contenido
        # en toda la hoja y pega ahí; si hay datos/formato residual muy abajo, las
        # filas nuevas se "desbordan" dejando un hueco gigante. Acotando el rango,
        # append escribe justo después de la última fila de datos real.
        last_col = column_index_to_letter(max(len(headers) - 1, 0))
        last_row = max(total_rows_before, 1)
        table_range = f"{sheet_name}!A1:{last_col}{last_row}"

        execute_with_retry(service.spreadsheets().values().append(
            spreadsheetId=spreadsheet_id,
            range=table_range,
            # RAW: preserva los SKU exactos también en filas nuevas (si no, Sheets
            # los deforma y la próxima sync los duplica).
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": append_values}
        ))

    # Ejecutar Batch Update
    if updates:
        body = {
            # RAW: preserva los SKU exactos (ver nota en write_sheet_data).
            "valueInputOption": "RAW",
            "data": updates
        }
        result = execute_with_retry(service.spreadsheets().values().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body=body
        ))
        invalidate_read_cache(spreadsheet_id, sheet_name)
        return {"total_updates": result.get("totalUpdatedCells", 0)}

    invalidate_read_cache(spreadsheet_id, sheet_name)
    return {"total_updates": 0}

from .models import Project, Connection

def _get_master_info(db):
    project = db.query(Project).first()
    if not project or not project.master_connection_id:
        return None, None, None
    master_conn = db.query(Connection).filter(Connection.id == project.master_connection_id).first()
    return project, master_conn, project.master_sheet_name

def _compute_master_sync(project, req, db, src_raw_override=None):
    """src_raw_override: matriz [[headers], [fila]...] ya en memoria que
    reemplaza la lectura del origen (la usa el intake API empujado: los datos
    llegan en el request, no se leen de una conexión). El resto del túnel
    (Lavadero, Guardián, cruce por SKU normalizado) es idéntico."""
    from fastapi import HTTPException
    if src_raw_override is not None:
        src_raw = src_raw_override
    else:
        src_conn = db.query(Connection).filter(Connection.id == req.source_connection_id).first()
        if not src_conn:
            raise HTTPException(status_code=404, detail="Conexión origen no encontrada")
        src_raw = get_sheet_data(src_conn, f"{req.source_sheet_name}!A1:Z")
    if not src_raw or len(src_raw) < 2:
        raise HTTPException(status_code=400, detail="La tabla origen está vacía")
    
    src_headers = src_raw[0]
    
    # Encabezados sin distinguir mayúsculas ('sku' guardado vs 'SKU' real).
    _i = find_header_index(src_headers, req.sku_column_source)
    if _i < 0:
        raise HTTPException(status_code=400, detail=f"Columna '{req.sku_column_source}' no encontrada en el origen.")
    req.sku_column_source = src_headers[_i]
    src_sku_idx = src_headers.index(req.sku_column_source)
    
    # Respetar destino explícito del proceso, o caer a la maestra global
    if getattr(req, 'target_connection_id', None) and getattr(req, 'target_sheet_name', None):
        master_conn = db.query(Connection).filter(Connection.id == req.target_connection_id).first()
        target_sheet_name = req.target_sheet_name
    else:
        master_conn = db.query(Connection).filter(Connection.id == project.master_connection_id).first()
        target_sheet_name = project.master_sheet_name
    master_raw = get_sheet_data(master_conn, f"{target_sheet_name}!A1:Z")
    
    if not master_raw:
        master_headers = [req.sku_column_master] + list(set(req.field_mappings.values()))
        master_raw = [master_headers]
    else:
        master_headers = master_raw[0]
        
    for dst_col in req.field_mappings.values():
        if dst_col not in master_headers:
            master_headers.append(dst_col)
    # Columna de control para marcar las altas nuevas. Si no existe, se agrega al
    # final (sin tocar el resto); si ya existe, se respeta su posición.
    if ESTADO_COL not in master_headers:
        master_headers.append(ESTADO_COL)
    master_raw[0] = master_headers
    estado_idx = master_headers.index(ESTADO_COL)

    _i = find_header_index(master_headers, req.sku_column_master)
    if _i < 0:
        raise HTTPException(status_code=400, detail=f"Columna SKU '{req.sku_column_master}' no encontrada en la maestra")
    req.sku_column_master = master_headers[_i]
    master_sku_idx = master_headers.index(req.sku_column_master)
    
    master_by_sku = {}
    # Índice por SKU NORMALIZADO: el cruce se hace por aquí para que la suciedad
    # de formato (1203.0 / 01203 / mayúsculas / espacios) no genere falsos
    # "no cruza". La normalización es SOLO para comparar; el SKU guardado no se toca.
    master_by_norm = {}          # normalizado -> {index, data, sku}
    for i, row in enumerate(master_raw[1:]):
        sku_val = (row[master_sku_idx] if master_sku_idx < len(row) else "").strip()
        if sku_val:
            padded_row = row + [""] * (len(master_headers) - len(row))
            master_by_sku[sku_val] = {"index": i + 1, "data": padded_row}
            norm = normalize_sku_for_match(sku_val)
            if norm:
                master_by_norm.setdefault(norm, {"index": i + 1, "data": padded_row, "sku": sku_val})

    # Índice por REFERENCIA BASE (para sugerir enriquecimiento de altas
    # nuevas): 968B-1/968B-2/968B-3 son la misma referencia con distinto
    # sufijo de variante -> comparten categoría/marca/etc, aunque casi
    # seguro difieren en color/talle. Se arma con lo que YA estaba en la
    # Maestra ANTES de esta corrida (nunca con otras filas nuevas del mismo
    # archivo, para no sugerir en base a un dato recién inventado).
    reference_siblings = {}   # referencia_base -> [{columna: valor}, ...]
    for info in master_by_norm.values():
        base = sku_reference_base(info["sku"])
        if base:
            reference_siblings.setdefault(base, []).append({
                master_headers[i]: (info["data"][i] if i < len(info["data"]) else "")
                for i in range(len(master_headers))
            })

    # Filas de la Maestra ANTES de crear nuevas (para el diagnóstico: distinguir
    # SKUs preexistentes de los recién agregados en esta corrida).
    master_rows_before = len(master_raw) - 1

    rows_updated = 0
    rows_added = 0
    rows_unchanged = 0
    rows_skipped = 0  # filas de origen descartadas por SKU vacío o inválido
    rows_new_ignored = 0  # SKU nuevo pero add_new_rows=False: no se crea

    # Formato granular (El Guardián)
    granular_changes = []
    granular_new_rows = []
    granular_unchanged_skus = []
    matched_norms = set()  # SKUs normalizados de la Maestra que SÍ aparecen en BASE
    skipped_skus = []
    # SKU que el origen trae más de una vez (ej. el SYS con 938B-6 repetido):
    # se cruzan igual, pero la Revisión los avisa porque el último pisa al primero.
    seen_src_norms = {}
    duplicate_skus = []

    # El Lavadero (MEJORAS_TABLASK §3): clasificar las columnas del núcleo y
    # lavar cada valor ANTES de compararlo/escribirlo. Lo rechazado o sospechoso
    # no se escribe: se retiene y se reporta con motivo en la vista previa.
    from .lavadero import classify_columns, wash_value, WashReport
    col_kinds = classify_columns(req.field_mappings)
    wash_report = WashReport()

    def _wash(dst_col, raw_val, sku_for_report):
        """Devuelve (valor_a_usar, escribir: bool). Registra en el reporte."""
        value, status, reason = wash_value(col_kinds.get(dst_col), raw_val)
        if status == "rejected":
            wash_report.add_rejected(sku_for_report, dst_col, raw_val, reason)
            return None, False
        if status == "review":
            wash_report.add_review(sku_for_report, dst_col, raw_val, reason)
            return None, False
        if status == "cleaned":
            wash_report.add_cleaned()
        return value, True

    for src_row in src_raw[1:]:
        sku_val = (src_row[src_sku_idx] if src_sku_idx < len(src_row) else "").strip()
        if not sku_val:
            continue

        # Guard anti-basura: las filas-encabezado del proveedor (ej. "RELOJES 3D")
        # repiten el mismo texto en varias columnas (sku = name = categoría = marca).
        # Si el SKU coincide con el valor de 2+ columnas mapeadas de la misma fila,
        # casi seguro NO es un producto, sino una fila divisoria. Se descarta para
        # no crear "productos" basura ni duplicados.
        sku_norm = sku_val.lower()
        repeated_in_other_cols = 0
        for src_col in req.field_mappings.keys():
            if src_col not in src_headers:
                continue
            ci = src_headers.index(src_col)
            if ci == src_sku_idx:
                continue
            other_val = (src_row[ci] if ci < len(src_row) else "").strip().lower()
            if other_val and other_val == sku_norm:
                repeated_in_other_cols += 1
        if repeated_in_other_cols >= 2:
            rows_skipped += 1
            skipped_skus.append(sku_val)
            continue

        norm = normalize_sku_for_match(sku_val)
        seen_src_norms[norm] = seen_src_norms.get(norm, 0) + 1
        if seen_src_norms[norm] == 2:
            duplicate_skus.append(sku_val)
        mr_info = master_by_norm.get(norm)

        if mr_info is not None:
            # CRUZA (por SKU normalizado): se rellena el NÚCLEO. El enriquecimiento
            # (columnas que no están en field_mappings) nunca se toca.
            matched_norms.add(norm)
            mr_data = mr_info["data"]
            master_sku = mr_info["sku"]  # se conserva el SKU tal cual está en la Maestra
            changed = False

            for src_col, dst_col in req.field_mappings.items():
                if src_col in src_headers and dst_col in master_headers:
                    s_idx = src_headers.index(src_col)
                    m_idx = master_headers.index(dst_col)
                    raw_val = src_row[s_idx] if s_idx < len(src_row) else ""
                    old_val = mr_data[m_idx]

                    new_val, writable = _wash(dst_col, raw_val, master_sku)
                    if not writable:
                        continue  # rechazado o en revisión: se conserva el valor actual
                    if new_val == "" and str(old_val).strip() != "":
                        # Un vacío del origen nunca borra núcleo existente en la Maestra.
                        wash_report.add_empty_skipped()
                        continue

                    if old_val != new_val:
                        granular_changes.append({
                            "sku": master_sku,
                            "field": dst_col,
                            "old": old_val,
                            "new": new_val,
                            "row_index": mr_info["index"]
                        })
                        mr_data[m_idx] = new_val
                        changed = True

            if changed:
                master_raw[mr_info["index"]] = mr_data
                rows_updated += 1
            else:
                rows_unchanged += 1
                granular_unchanged_skus.append(master_sku)

        else:
            if not getattr(req, "add_new_rows", True):
                # La Fuente tiene destildado "Agregar filas nuevas que no
                # existan en la Maestra": un SKU que no cruza se ignora (no se
                # crea), en vez de darlo de alta igual.
                rows_new_ignored += 1
                continue
            # NO está en la Maestra: como "todo lo de BASE debe estar en Master",
            # se CREA con los datos de núcleo (el enriquecimiento queda vacío para
            # llenarse luego). Se indexa para no duplicar si BASE lo trae 2 veces.
            # El SKU va dentro de fields para que la escritura quirúrgica
            # (que arma la fila nueva desde fields) escriba el código.
            new_fields = {req.sku_column_master: sku_val}
            new_mr_data = [""] * len(master_headers)
            new_mr_data[master_sku_idx] = sku_val
            for src_col, dst_col in req.field_mappings.items():
                if src_col in src_headers and dst_col in master_headers:
                    s_idx = src_headers.index(src_col)
                    raw_val = src_row[s_idx] if s_idx < len(src_row) else ""
                    new_val, writable = _wash(dst_col, raw_val, sku_val)
                    if not writable:
                        new_val = ""  # sucio/sospechoso: la celda queda vacía, no se escribe basura
                    new_mr_data[master_headers.index(dst_col)] = new_val
                    new_fields[dst_col] = new_val
            # Marca de alta nueva: se resalta en la Master para que el humano la
            # enriquezca/revise. Solo la fila recién creada; las existentes no se tocan.
            new_mr_data[estado_idx] = ESTADO_NUEVO
            new_fields[ESTADO_COL] = ESTADO_NUEVO

            # Sugerencia de enriquecimiento (categoría, marca...): busca "hermanos"
            # con la misma referencia base (968B-1/-2/-3) ya existentes en la
            # Maestra. Solo sugiere una columna si TODOS los hermanos coinciden en
            # un único valor no vacío — si difieren (típico de "color", que sí
            # cambia entre variantes), no hay nada inequívoco que sugerir. Nunca
            # se escribe sola: queda aparte de "fields", el humano confirma antes
            # de aplicarla (ver /api/staging/execute-bulk, apply_suggestions).
            suggested_fields = {}
            siblings = reference_siblings.get(sku_reference_base(sku_val), [])
            if siblings:
                enrichment_cols = [h for h in master_headers
                                    if h not in req.field_mappings.values()
                                    and h != req.sku_column_master and h != ESTADO_COL]
                for col in enrichment_cols:
                    sibling_values = {str(s.get(col, "")).strip() for s in siblings if str(s.get(col, "")).strip()}
                    if len(sibling_values) == 1:
                        suggested_fields[col] = next(iter(sibling_values))

            master_raw.append(new_mr_data)
            new_index = len(master_raw) - 1
            master_by_norm[norm] = {"index": new_index, "data": new_mr_data, "sku": sku_val}
            matched_norms.add(norm)
            rows_added += 1
            granular_new_rows.append({"sku": sku_val, "fields": new_fields, "suggested_fields": suggested_fields})

    # Coherencia: SKUs que están en la Maestra pero NO llegaron desde BASE (huérfanos).
    # "Agotar faltantes" (§4 del flujo de stock): si el proceso es la fuente de
    # verdad del inventario (zero_missing_stock), esos huérfanos pasan a stock 0.
    # Solo se toca la columna de STOCK y solo si tenía un valor > 0 (no se pisa
    # vacío ni lo que ya está en 0, para no meter ruido). NUNCA se agota si el
    # flag está apagado: una fuente parcial no debe vaciar el catálogo.
    zero_stock = bool(getattr(req, "zero_missing_stock", False))
    stock_idxs = [master_headers.index(dst) for dst, kind in col_kinds.items()
                  if kind == "stock" and dst in master_headers]
    granular_orphans = []
    granular_zeroed = []  # SKUs que se agotaron (stock -> 0) en esta corrida
    for norm, info in master_by_norm.items():
        if norm not in matched_norms:
            granular_orphans.append(info["sku"])
            if zero_stock and stock_idxs:
                changed = False
                for s_idx in stock_idxs:
                    old_val = info["data"][s_idx] if s_idx < len(info["data"]) else ""
                    if str(old_val).strip() not in ("", "0"):
                        # Se agrega a granular_changes (igual que antes) porque la
                        # escritura quirúrgica y la propagación a destinos usan ESA
                        # lista para saber qué celdas tocar — sacarlo de ahí dejaría
                        # de escribir el agotado de verdad. Se marca "orphan_zero"
                        # para que la vista previa lo pueda separar de los cambios
                        # que sí vinieron en el archivo (si no, confunde: parece que
                        # el archivo trae un SKU que en realidad NO trae).
                        granular_changes.append({
                            "sku": info["sku"],
                            "field": master_headers[s_idx],
                            "old": old_val,
                            "new": "0",
                            "row_index": info["index"],
                            "orphan_zero": True,
                        })
                        info["data"][s_idx] = "0"
                        changed = True
                if changed:
                    master_raw[info["index"]] = info["data"]
                    granular_zeroed.append(info["sku"])
    rows_orphan = len(granular_orphans)
    rows_zeroed = len(granular_zeroed)

    total_base = len(src_raw) - 1
    # Índice de coherencia: % de BASE que ya estaba en la Maestra ANTES de crear.
    ya_estaban = rows_updated + rows_unchanged
    coherence_index = round(100.0 * ya_estaban / total_base, 1) if total_base else 100.0

    # Diagnóstico de SKU: cuando muchos no cruzan, mostrar para una muestra el SKU
    # del origen vs. el MÁS PARECIDO de la Maestra, para ver la diferencia real
    # (guion, prefijo, columna equivocada…). También una muestra cruda de SKUs de
    # la Maestra para eyeball del formato. Solo lectura, no cambia el cruce.
    import difflib
    # Solo SKUs que ya existían en la Maestra ANTES de esta corrida: así el "más
    # parecido" no matchea contra otro SKU recién agregado (sería engañoso).
    original_norms = [norm for norm, info in master_by_norm.items() if info["index"] <= master_rows_before]
    orig_norm_to_sku = {norm: master_by_norm[norm]["sku"] for norm in original_norms}
    master_sku_samples = list(orig_norm_to_sku.values())[:12]
    sku_diagnosis = []
    for nr in granular_new_rows[:12]:
        src_sku = nr["sku"]
        src_norm = normalize_sku_for_match(src_sku)
        close = difflib.get_close_matches(src_norm, original_norms, n=1, cutoff=0.4)
        sku_diagnosis.append({
            "source_sku": src_sku,
            "closest_master_sku": orig_norm_to_sku[close[0]] if close else None,
        })

    # El Guardián inteligente: decide si las filas nuevas son ALTAS LEGÍTIMAS o
    # un FORMATO DE SKU ROTO, en vez de mirar solo el % de coherencia (que trataba
    # igual a un producto genuinamente nuevo y a un typo de formato).
    # Señal: ¿cuántos SKUs "nuevos" son CASI IDÉNTICOS a uno que YA está en la
    # Maestra? Si muchos lo son, casi seguro es el mismo producto escrito distinto
    # (guion perdido, dígito de más…) que el cruce exacto no atrapó → formato roto,
    # se bloquea. Si los nuevos NO se parecen a nada existente → altas legítimas,
    # pasan aunque la coherencia sea baja (BASE da de alta productos nuevos).
    # Solo compara contra SKUs que ya estaban ANTES de esta corrida y sobre una
    # muestra acotada de las filas nuevas (costo controlado en catálogos grandes).
    suspect_sample = granular_new_rows[:NEW_ROWS_SUSPECT_SAMPLE]
    near_dup_count = 0
    for nr in suspect_sample:
        src_norm = normalize_sku_for_match(nr["sku"])
        if not src_norm:
            continue
        close = difflib.get_close_matches(src_norm, original_norms, n=1, cutoff=NEAR_DUP_RATIO)
        if not close:
            continue
        matched_sku = orig_norm_to_sku.get(close[0], close[0])
        # Alta legítima de la MISMA referencia (ej. "300834723-3" nuevo cuando
        # ya está "300834723-2"): comparte base con el más parecido pero el
        # NÚMERO de variante es distinto — es un color/talle nuevo, no un typo
        # del mismo SKU (eso da el mismo número de variante escrito distinto,
        # ej. "726B-04" vs "726B-4"). Sin esta excepción, cualquier alta nueva
        # de una referencia con sufijo "-<número>" ya existente (el formato de
        # SKU más común del catálogo) se contaba como "formato roto" solo por
        # parecerse a su hermano — bloqueando altas 100% legítimas.
        same_family_new_variant = (
            sku_reference_base(nr["sku"]) == sku_reference_base(matched_sku)
            and sku_variant_suffix(nr["sku"]) is not None
            and sku_variant_suffix(nr["sku"]) != sku_variant_suffix(matched_sku)
        )
        if not same_family_new_variant:
            near_dup_count += 1
    new_rows_suspect_ratio = round(near_dup_count / len(suspect_sample), 3) if suspect_sample else 0.0
    # "Formato roto" solo si HAY con qué comparar (Maestra no vacía) y la mayoría
    # de los nuevos resultan casi-idénticos a existentes.
    new_rows_look_broken = bool(suspect_sample) and bool(original_norms) \
        and new_rows_suspect_ratio >= BROKEN_FORMAT_MIN

    return {
        "master_raw": master_raw,
        "master_conn": master_conn,
        "target_sheet_name": target_sheet_name,
        "rows_updated": rows_updated,
        "rows_added": rows_added,          # faltaban en Master y se crearon
        "rows_unchanged": rows_unchanged,
        "rows_skipped": rows_skipped,
        "rows_new_ignored": rows_new_ignored,  # SKU nuevo pero "Agregar filas nuevas" está apagado
        "rows_orphan": rows_orphan,        # en Master pero no en BASE (revisar)
        "rows_zeroed": rows_zeroed,        # agotados (stock -> 0) por "agotar faltantes"
        "detail_zeroed": [c for c in granular_changes if c.get("orphan_zero")],  # sku/campo/
                          # antes/después de los agotados (huérfanos: NO vinieron en el archivo)
        "coherence_index": coherence_index,
        "new_rows_suspect_ratio": new_rows_suspect_ratio,  # % de nuevos casi-idénticos a existentes
        "new_rows_look_broken": new_rows_look_broken,       # Guardián: True = probable formato de SKU roto
        "skipped_skus": skipped_skus,
        "duplicate_skus": duplicate_skus,   # SKU repetidos dentro del origen
        "total_origen": total_base,
        "total_maestra": len(master_raw) - 1,
        "detail_updated": granular_changes,
        "detail_added": granular_new_rows,
        "detail_unchanged": granular_unchanged_skus,
        "detail_orphan": granular_orphans,
        "changes": granular_changes,
        "new_rows": granular_new_rows,     # se escriben (BASE debe existir en Master)
        "unchanged_skus": granular_unchanged_skus,
        "orphans": granular_orphans,
        "lavadero": wash_report.to_dict(),  # limpiados / rechazados / a revisar
        "sku_diagnosis": sku_diagnosis,       # muestra: SKU origen vs. más parecido en Maestra
        "master_sku_samples": master_sku_samples,  # muestra de SKUs reales de la Maestra
    }

