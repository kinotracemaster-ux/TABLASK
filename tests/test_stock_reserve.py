"""Reserva de seguridad de stock: stock publicado = stock real − reserva, mínimo 0."""
from backend.pricing import aplicar_reserva, es_reserva_valida
from backend.propagation import build_shopify_updates
from backend.routers.shopify_subscriptions import build_updates_from_sheet


def test_aplicar_reserva_basico():
    assert aplicar_reserva("10", 3) == "7"
    assert aplicar_reserva("4", 3) == "1"
    assert aplicar_reserva("3", 3) == "0"   # 3 o menos → agotado
    assert aplicar_reserva("1", 3) == "0"
    assert aplicar_reserva("0", 3) == "0"
    assert aplicar_reserva("-2", 3) == "0"  # negativo → 0
    assert aplicar_reserva("5.0", 3) == "2"


def test_reserva_cero_deja_el_valor_tal_cual():
    assert aplicar_reserva("-2", 0) == "-2"  # regla del SYS sin reserva
    assert aplicar_reserva("7", 0) == "7"
    assert aplicar_reserva("7", None) == "7"


def test_valores_no_leibles_pasan_tal_cual():
    assert aplicar_reserva("", 3) == ""
    assert aplicar_reserva(None, 3) is None
    assert aplicar_reserva("abc", 3) == "abc"


def test_validacion():
    assert es_reserva_valida(0) and es_reserva_valida(3)
    assert not es_reserva_valida(-1)
    assert not es_reserva_valida(2.5)
    assert not es_reserva_valida("x")


def test_build_updates_from_sheet_aplica_reserva_solo_al_stock():
    raw = [["SKU", "Precio", "Stock"], ["A-1", "100", "10"], ["A-2", "100", "2"]]
    ups = build_updates_from_sheet(raw, "SKU", "Precio", "Stock", price_multiplier=2.8, stock_reserve=3)
    assert ups[0] == {"sku": "A-1", "price": "280", "stock": "7"}
    assert ups[1]["stock"] == "0"


def test_build_shopify_updates_aplica_reserva():
    changes = [{"sku": "A-1", "field": "Stock", "new": "5"}, {"sku": "A-2", "field": "Precio", "new": "10"}]
    ups = build_shopify_updates(changes, [], "Precio", "Stock", stock_reserve=3)
    by = {u["sku"]: u for u in ups}
    assert by["A-1"]["stock"] == "2"
    assert by["A-2"]["price"] == "10"
