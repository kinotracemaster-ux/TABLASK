"""La Hoja master es de solo lectura para TablasK (la escribe el visor)."""
import pytest
from fastapi import HTTPException

from backend import maestra_protegida as mp
from backend import services


def test_frena_pestana_master(monkeypatch):
    monkeypatch.delenv("TABLASK_MAESTRA_SOLO_LECTURA", raising=False)
    with pytest.raises(HTTPException) as e:
        mp.frenar_si_maestra(mp.HOJA_MASTER_ID, "Master")
    assert e.value.status_code == 409


def test_hojas_hijas_siguen_permitidas(monkeypatch):
    monkeypatch.delenv("TABLASK_MAESTRA_SOLO_LECTURA", raising=False)
    mp.frenar_si_maestra(mp.HOJA_MASTER_ID, "Shopi-Poe")  # no levanta
    mp.frenar_si_maestra("otra-hoja", "Master")


def test_apagado_vuelve_al_modo_viejo(monkeypatch):
    monkeypatch.setenv("TABLASK_MAESTRA_SOLO_LECTURA", "0")
    mp.frenar_si_maestra(mp.HOJA_MASTER_ID, "Master")


def test_escritura_quirurgica_no_llega_a_google(monkeypatch):
    monkeypatch.delenv("TABLASK_MAESTRA_SOLO_LECTURA", raising=False)
    monkeypatch.setattr(services, "get_sheets_service", lambda: pytest.fail("no debía escribir"))
    with pytest.raises(HTTPException):
        services.write_sheet_data_surgical(mp.HOJA_MASTER_ID, "Master", ["sku"], [], [{"fields": {"sku": "X"}}], 1)
    with pytest.raises(HTTPException):
        services.write_sheet_data(mp.HOJA_MASTER_ID, "Maestra", [["sku"]])


def test_scheduler_auto_no_escribe(monkeypatch):
    from backend.scheduler import run_scheduled_sync
    monkeypatch.delenv("TABLASK_MAESTRA_SOLO_LECTURA", raising=False)
    out = run_scheduled_sync(db=None)
    assert out["ran"] is False


def test_shopify_no_recibe_escrituras(monkeypatch):
    from backend.connectors import shopify
    monkeypatch.delenv("TABLASK_SHOPIFY_SOLO_LECTURA", raising=False)
    monkeypatch.setattr(shopify.requests, "post", lambda *a, **k: pytest.fail("no debía salir a Shopify"))
    c = shopify.ShopifyConnector.__new__(shopify.ShopifyConnector)
    with pytest.raises(ValueError):
        c.push_updates([{"sku": "X", "stock": "1"}], do_price=False, do_stock=True, dry_run=False)
    with pytest.raises(ValueError):
        c._inventory_set([])
    with pytest.raises(ValueError):
        c._price_bulk_update("gid://p/1", [])
