# scraping/realtime_ole_scraper.py
from flask import jsonify
from playwright.sync_api import sync_playwright
import os, re, json
from datetime import datetime, timezone
from urllib.parse import urlparse

URL = "https://www.ubereats.com/do-en/store/hipermercados-ole-27-de-febrero/J0FwjFWQVMaL5tsuNyPZFA"
COOKIES = "cookies_ubereats.json"

# ---------- helpers ----------
def _now_iso():
    return datetime.now(timezone.utc).isoformat()

def _price_str(v):
    if v is None:
        return None
    if isinstance(v, dict):  # {"text": "DOP 13.95", ...}
        t = v.get("text")
        return t.replace("\u00a0", " ").strip() if isinstance(t, str) else None
    if isinstance(v, (int, float)):
        if isinstance(v, int) and v >= 1000:
            return f"DOP {v/100:.2f}"
        return f"DOP {float(v):.2f}"
    s = str(v).replace("\u00a0"," ").strip()
    if re.fullmatch(r"[\d\.,]+", s):
        return f"DOP {s}"
    return s if re.search(r"\bDOP\b|\bRD\$", s, re.I) else f"DOP {s}"

def _price_num(v):
    """Devuelve precio como float siempre que sea posible."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return round(v/100.0, 2) if isinstance(v, int) and v >= 1000 else float(v)
    if isinstance(v, dict):
        v = v.get("text")
    if not isinstance(v, str):
        return None
    s = v.replace("\u00a0", " ")
    m = re.findall(r"(\d+(?:[.,]\d{1,2})?)", s)
    if not m:
        return None
    num = m[-1].replace(",", "")
    try:
        return float(num)
    except Exception:
        return None

def _title_text(t):
    # extrae texto de campos comunes y richTextElements
    if isinstance(t, str):
        return t.strip()
    if isinstance(t, dict):
        acc = t.get("accessibilityText")
        if isinstance(acc, str) and acc.strip():
            return acc.strip()
        v = t.get("text") or t.get("title")
        if isinstance(v, str) and v.strip():
            return v.strip()
        if isinstance(v, dict):
            v2 = v.get("text") or v.get("title")
            if isinstance(v2, str) and v2.strip():
                return v2.strip()
            if isinstance(v2, dict):
                v3 = v2.get("text")
                if isinstance(v3, str) and v3.strip():
                    return v3.strip()
        r = t.get("richTextElements")
        if isinstance(r, list):
            for el in r:
                if not isinstance(el, dict): 
                    continue
                textobj = (el.get("text") or {}).get("text")
                if isinstance(textobj, dict):
                    s = textobj.get("text")
                    if isinstance(s, str) and s.strip():
                        return s.strip()
    return ""

def _maybe_json(resp):
    """Intenta parsear el body como JSON aunque el content-type no lo diga."""
    try:
        ct = (resp.headers.get("content-type") or "").lower()
        if any(k in ct for k in ("json", "javascript", "text/plain")):
            txt = resp.text()
            if not txt:
                return None
            i = txt.find("{")
            if i == -1:
                return None
            txt = txt[i:]
            return json.loads(txt)
    except Exception:
        pass
    return None

def _cat_from_meta(d):
    # breadcrumb o segmentedControl como pista de categoría de alto nivel
    try:
        bc = d.get("data", {}).get("breadcrumbs", {}).get("breadcrumbItems", [])
        for b in bc:
            t = _title_text(b.get("title"))
            if t:
                return t
    except Exception:
        pass
    try:
        seg = d.get("data", {}).get("segmentedControlData", {}).get("segmentedControlItems", [])
        for s in seg:
            t = _title_text(s.get("title"))
            if t:
                return t
    except Exception:
        pass
    return None

def _store_slug_from_url(url):
    try:
        path = urlparse(url).path
        parts = [p for p in path.split("/") if p]
        # .../store/<slug>/<id>
        idx = parts.index("store")
        return parts[idx+1] if len(parts) > idx+1 else None
    except Exception:
        return None

def _safe_uuid_like(s):
    return isinstance(s, str) and len(s) >= 32 and "-" in s

def _extract_store_meta(blobs):
    """Obtiene store_uuid, store_slug y currency desde el blob de store."""
    store_uuid = None
    store_slug = None
    currency = None
    for b in blobs:
        data = b.get("data")
        if not isinstance(data, dict):
            continue
        # señales típicas del blob de tienda
        if any(k in data for k in ("location", "currencyCode", "sections", "breadcrumbs", "storeInfoMetadata")):
            if _safe_uuid_like(data.get("uuid")):
                store_uuid = data.get("uuid")
            if isinstance(data.get("slug"), str) and data.get("slug"):
                store_slug = data.get("slug")
            if isinstance(data.get("currencyCode"), str) and data.get("currencyCode"):
                currency = data.get("currencyCode")
    return store_uuid, store_slug, currency

# --- Parse de presentación/cantidades ---
_FLUID_HINTS = re.compile(
    r"\b(jugo|yogurt|yoka|yop|bebida|refresco|agua|mineral|leche|aceite|vinagre|salsa|jarabe|sirop|caldo)\b",
    re.I
)
def _looks_fluid(name, section):
    s = f"{name} {section or ''}".lower()
    return bool(_FLUID_HINTS.search(s))

def _norm_unit(u):
    u = u.lower()
    return {
        "gr":"g","grs":"g","g":"g",
        "kg":"kg",
        "ml":"ml",
        "l":"l","lt":"l","lts":"l",
        "oz":"oz",
        "lb":"lb","lbs":"lb",
        "gal":"gal","gl":"gal"
    }.get(u, u)

def _to_base_qty(num, unit, is_fluid):
    """Convierte a base: g o ml. Devuelve (qty_base, unit_measure)."""
    if unit == "ml":
        return num, "ml"
    if unit == "l":
        return num * 1000.0, "ml"
    if unit == "gal":
        return num * 3785.41, "ml"
    if unit == "g":
        return num, "g"
    if unit == "kg":
        return num * 1000.0, "g"
    if unit == "lb":
        return num * 453.592, "g"
    if unit == "oz":
        if is_fluid:
            return num * 29.5735, "ml"
        else:
            return num * 28.3495, "g"
    # fallback unitario
    return 1.0, "unit"

# packs: 6x355 ml ; 4x12 oz ; 20 unidades
_PACK_RE = re.compile(r"(\d+)\s*[xX]\s*(\d+(?:[.,]\d+)?)\s*(ml|l|lt|oz|g|grs?|kg|lb|gal|gl)\b", re.I)
_UNITS_RE = re.compile(r"(\d+)\s*(?:u|ud|uds|unidad(?:es)?)\b", re.I)
# single cantidades: "1Lt", "64 oz", "200ml", "1 GL", "1.5 lb", etc.
_SINGLE_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(ml|l|lt|oz|g|grs?|kg|lb|gal|gl)\b", re.I)
_SINGLE_TIGHT_RE = re.compile(r"(\d+(?:[.,]\d+)?)(ml|l|lt|oz|g|grs?|kg|lb|gal|gl)\b", re.I)

def _parse_presentation(name, section=None):
    """Retorna (presentation:str, qty_base:float, unit_measure:str) o (None,1.0,'unit')."""
    if not isinstance(name, str):
        return None, 1.0, "unit"
    s = name
    sl = s.lower()
    is_fluid = _looks_fluid(name, section)

    m = _PACK_RE.search(sl)
    if m:
        n = int(m.group(1))
        per = float(m.group(2).replace(",", "."))
        unit = _norm_unit(m.group(3))
        pres = f"{n}x{m.group(2)} {unit}"
        qty, um = _to_base_qty(per, unit, is_fluid)
        return pres, n * qty, um

    m2 = _UNITS_RE.search(sl)
    if m2:
        n = int(m2.group(1))
        return f"{n} unidades", float(n), "unit"

    m3 = _SINGLE_RE.search(sl) or _SINGLE_TIGHT_RE.search(sl)
    if m3:
        num = float(m3.group(1).replace(",", "."))
        unit = _norm_unit(m3.group(2))
        # normaliza presentación (espacio y unidad canónica)
        pres_unit = unit
        pres_num = m3.group(1)
        pres = f"{pres_num} {pres_unit}"
        qty, um = _to_base_qty(num, unit, is_fluid)
        return pres, qty, um

    return None, 1.0, "unit"

def _collect_items(obj, out, current_section=None):
    if isinstance(obj, dict):
        # --- Sección estándar ---
        sip = (obj.get("payload") or {}).get("standardItemsPayload")
        if isinstance(sip, dict):
            section = _title_text(sip.get("title")) or current_section
            for it in (sip.get("catalogItems") or []):
                if not isinstance(it, dict):
                    continue
                name = _title_text(it.get("title") or it.get("name"))
                price_raw = it.get("price")
                if price_raw is None and isinstance(it.get("priceTagline"), dict):
                    price_raw = it["priceTagline"].get("text")
                img = it.get("imageUrl")
                if isinstance(img, dict):
                    img = img.get("url") or img.get("imageUrl")
                if not img and isinstance(it.get("images"), list) and it["images"]:
                    img = it["images"][0].get("imageUrl")

                # estado / disponibilidad
                is_sold_out = bool(it.get("isSoldOut", False))
                is_available = it.get("isAvailable")
                availability = (is_available is not False) and (not is_sold_out)

                # --- product_uuid / sku_ext ---
                prod_uuid = None
                pi = it.get("productInfo")
                if isinstance(pi, dict):
                    prod_uuid = pi.get("productUuid")
                if not prod_uuid:
                    prod_uuid = it.get("productUuid") or it.get("uuid")

                if name and (price_raw is not None):
                    pres, qty_base, unit_m = _parse_presentation(name, section)
                    out.append({
                        # base
                        "nombre": name,
                        "precio": _price_str(price_raw) or "",
                        "image_url": img,
                        "categoria": section or None,

                        # normalización extra (alineado a otros scrapers)
                        "availability": bool(availability),
                        "captured_at": _now_iso(),
                        "category_raw": section or None,
                        "currency": "DOP",                 # se ajusta luego con meta si existe
                        "is_promo": False,
                        "is_sold_out": bool(is_sold_out),
                        "price": _price_num(price_raw),
                        "price_regular": None,

                        # presentación / medidas
                        "presentation": pres,
                        "quantity_base": float(qty_base),
                        "unit_measure": unit_m,

                        # ids
                        "product_uuid": prod_uuid,
                        "sku_ext": prod_uuid,
                    })

        # --- Variante productCatalogSectionPayload -> catalogSection ---
        pcs = ((obj.get("payload") or {}).get("productCatalogSectionPayload") or {}).get("catalogSection")
        if isinstance(pcs, dict):
            section = current_section
            st = pcs.get("payload") or {}
            sip2 = st.get("standardItemsPayload")
            if isinstance(sip2, dict):
                section = _title_text(sip2.get("title")) or current_section
            _collect_items(pcs, out, section)

        # --- getMenuItemV1 trae item suelto en "data" ---
        d = obj.get("data")
        if isinstance(d, dict):
            name = _title_text(d.get("title") or d.get("name"))
            price_raw = d.get("price")
            if price_raw is None and isinstance(d.get("priceTagline"), dict):
                price_raw = d["priceTagline"].get("text")
            img = d.get("imageUrl")
            if not img and isinstance(d.get("images"), list) and d["images"]:
                img = d["images"][0].get("imageUrl")

            is_sold_out = bool(d.get("isSoldOut", False))
            is_available = d.get("isAvailable")
            availability = (is_available is not False) and (not is_sold_out)

            prod_uuid = d.get("productUuid") or d.get("uuid")

            if name and (price_raw is not None):
                pres, qty_base, unit_m = _parse_presentation(name, current_section)
                out.append({
                    "nombre": name,
                    "precio": _price_str(price_raw) or "",
                    "image_url": img,
                    "categoria": current_section,

                    "availability": bool(availability),
                    "captured_at": _now_iso(),
                    "category_raw": current_section,
                    "currency": "DOP",
                    "is_promo": False,
                    "is_sold_out": bool(is_sold_out),
                    "price": _price_num(price_raw),
                    "price_regular": None,

                    "presentation": pres,
                    "quantity_base": float(qty_base),
                    "unit_measure": unit_m,

                    "product_uuid": prod_uuid,
                    "sku_ext": prod_uuid,
                })

        # Recursión
        for v in obj.values():
            _collect_items(v, out, current_section)

    elif isinstance(obj, list):
        for v in obj:
            _collect_items(v, out, current_section)

# ---------- main ----------
def obtener_productos_ole():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = (browser.new_context(storage_state=COOKIES)
               if os.path.exists(COOKIES) else browser.new_context())
        page = ctx.new_page()

        blobs = []
        interesting = (
            "getMenuItemV1", "getMenuItem",
            "getCatalogPresentationV2", "getCatalogPresentation",
            "catalogPresentation", "getStoreV1", "getStore", "/menu"
        )

        def on_response(resp):
            try:
                u = resp.url
                if any(k in u for k in interesting):
                    data = _maybe_json(resp)
                    if data:
                        blobs.append(data)
            except Exception:
                pass

        page.on("response", on_response)
        page.goto(URL, timeout=120000, wait_until="domcontentloaded")

        # Scroll hasta estabilizar XHRs
        stable_ticks = 0
        last_n = 0
        for _ in range(60):  # ~60 * 400ms ≈ 24s máx
            page.evaluate("window.scrollBy(0, document.body.scrollHeight)")
            page.wait_for_timeout(400)
            n = len(blobs)
            if n == last_n:
                stable_ticks += 1
            else:
                stable_ticks = 0
                last_n = n
            if stable_ticks >= 6:  # 2.4s sin XHR nuevas
                break

        # Meta de store
        store_uuid, store_slug_meta, currency = _extract_store_meta(blobs)
        store_slug = store_slug_meta or _store_slug_from_url(URL)

        tmp = []
        for b in blobs:
            hint = _cat_from_meta(b)
            _collect_items(b, tmp, current_section=hint)

        browser.close()

    # dedup (nombre, precio, image_url)
    vistos, out = set(), []
    for it in tmp:
        key = (it["nombre"], it["precio"], it.get("image_url"))
        if key in vistos:
            continue
        vistos.add(key)

        # anexar/ajustar meta de tienda y moneda
        it["store_slug"] = store_slug
        it["store_uuid"] = store_uuid if isinstance(store_uuid, str) else None
        if currency:
            it["currency"] = currency

        out.append(it)

    return jsonify(out)

# Runner opcional para probar solo este archivo:
if __name__ == "__main__":
    from flask import Flask
    app = Flask(__name__)
    with app.app_context():
        resp = obtener_productos_ole()
        data = resp.get_json(force=True)
        print(f"✅ Olé XHR: {len(data)} productos")
        os.makedirs("resultados", exist_ok=True)
        with open("resultados/ole_realtime.json", "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        print("💾 Guardado en resultados/ole_realtime.json")
