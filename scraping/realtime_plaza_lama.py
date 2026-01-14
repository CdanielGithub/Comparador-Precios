''''
# scraping/realtime_plaza_lama.py
from flask import jsonify
from playwright.sync_api import sync_playwright
import os, re
from datetime import datetime, timezone
from urllib.parse import urlparse

URL = "https://www.ubereats.com/do-en/store/plaza-lama-27-de-febrero/m69OjGP4SjyGYIMPfqyhcg"
COOKIES = "cookies_ubereats.json"

IGNORAR = {"sign in", "sign up", "log in", "quick view", "ver rápido"}

# ----------------- helpers -----------------
def _now_iso():
    return datetime.now(timezone.utc).isoformat()

def _text(x):
    if isinstance(x, dict):
        v = (x.get("text") or x.get("title") or "").strip()
        if v:
            return v
        t = (x.get("titleBadge") or {}).get("text")
        if isinstance(t, str) and t.strip():
            return t.strip()
        return ""
    return (x or "").strip()

def _rich_text(rt):
    try:
        els = ((rt or {}).get("richTextElements") or [])
        for el in els:
            t = _text(el.get("text"))
            if t:
                return t
    except Exception:
        pass
    return None

def _normalize_spaces(s):
    return re.sub(r"\s+", " ", s.replace("\u00a0", " ")).strip()

def _price_str(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        if isinstance(v, int) and v >= 1000:
            s = f"DOP {v/100:.2f}"
        else:
            s = f"DOP {float(v):.2f}"
        return s
    s = _normalize_spaces(str(v))
    m = re.search(r"(?:DOP|RD\$)\s*[\d\.,]+(?:\s*/[a-z]+)?", s, re.I)
    if m:
        return m.group(0).rstrip(" ,;")
    m2 = re.search(r"([\d\.,]+)(\s*/[A-Za-z]+)?", s)
    if m2:
        base = m2.group(1)
        suf = m2.group(2) or ""
        return f"DOP {base}{suf}".rstrip(" ,;")
    return s.rstrip(" ,;")

def _price_num(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return round(v/100.0, 2) if isinstance(v, int) and v >= 1000 else float(v)
    if isinstance(v, dict):
        v = v.get("text") or v.get("accessibilityText")
    if not isinstance(v, str):
        return None
    s = _normalize_spaces(v)
    nums = re.findall(r"(\d+(?:[.,]\d{1,2})?)", s)
    if not nums:
        return None
    num = nums[-1].replace(",", "")
    try:
        return float(num)
    except Exception:
        return None

def _get_image(it):
    url = it.get("imageUrl") or it.get("image")
    if isinstance(url, dict):
        url = url.get("url") or url.get("imageUrl")
    if not url and isinstance(it.get("images"), list) and it["images"]:
        url = it["images"][0].get("imageUrl")
    return url

def _is_liquid(nombre: str):
    n = (nombre or "").lower()
    LIQ = [
        "leche","jugo","zumo","aceite","agua","refresco","soda","malta","bebida",
        "yogurt","yoghurt","yogur","salsa","vinagre","caldo","sopa","cerveza","vino",
        "ron","licor","te ","té ","milk","juice"
    ]
    return any(k in n for k in LIQ)

_WORD2NUM = {
    "one":1,"two":2,"three":3,"four":4,"five":5,"six":6,"seven":7,"eight":8,"nine":9,"ten":10,
    "uno":1,"dos":2,"tres":3,"cuatro":4,"cinco":5,"seis":6,"siete":7,"ocho":8,"nueve":9,"diez":10,
}

def _parse_pack(nombre):
    s = _normalize_spaces(nombre).lower()
    m = re.search(r"\b([a-z]+|\d+)\s*pack\b.*?\b(\d+(?:\.\d+)?)\s*(ml|g|gr|kg|l|lt|oz)\b", s, re.I)
    if m:
        c = m.group(1)
        cnt = _WORD2NUM.get(c, None)
        if cnt is None:
            try: cnt = int(c)
            except Exception: cnt = None
        size = float(m.group(2))
        unit = m.group(3).lower().replace("gr","g").replace("lt","l")
        if cnt and size and unit:
            return (cnt, size, unit)
    m2 = re.search(r"\b(\d+)\s*[xX]\s*(\d+(?:\.\d+)?)\s*(ml|g|gr|kg|l|lt|oz)\b", s)
    if m2:
        return (int(m2.group(1)), float(m2.group(2)), m2.group(3).lower().replace("gr","g").replace("lt","l"))
    m3 = re.search(r"\bpack(?:\s*de)?\s*(\d+)\b.*?\b(\d+(?:\.\d+)?)\s*(ml|g|gr|kg|l|lt|oz)\b", s)
    if m3:
        return (int(m3.group(1)), float(m3.group(2)), m3.group(3).lower().replace("gr","g").replace("lt","l"))
    return None

def _unit_to_base(amount, unit, as_liquid=False):
    u = unit.lower()
    if u == "ml": return float(amount), "ml"
    if u in ("l","lt"): return float(amount)*1000.0, "ml"
    if u in ("g","gr"): return float(amount), "g"
    if u == "kg": return float(amount)*1000.0, "g"
    if u == "oz":
        if as_liquid: return float(amount)*29.5735, "ml"
        else: return float(amount)*28.3495, "g"
    return 1.0, "unit"

def _infer_presentation(nombre, precio, categoria):
    n = _normalize_spaces(nombre or "")
    p = _normalize_spaces(precio or "")
    if "/lb" in p.lower() or re.search(r"\bpor\s+libras?\b", n.lower()):
        return "1 lb", 453.592, "g"
    if re.search(r"\bpor\s+unidad\b", n.lower()) or re.search(r"\bunidad(es)?\b", n.lower()):
        return "1 unidad", 1.0, "unit"
    pack = _parse_pack(n)
    if pack:
        cnt, size, unit = pack
        qb, um = _unit_to_base(size, unit, as_liquid=_is_liquid(n))
        return f"{cnt}x{int(size) if float(size).is_integer() else size} {unit}", cnt * qb, um
    m = re.search(r"\b(\d+(?:\.\d+)?)\s*(ml|g|gr|kg|l|lt|oz)\b", n.lower())
    if m:
        amount = float(m.group(1)); unit = m.group(2)
        qb, um = _unit_to_base(amount, unit, as_liquid=_is_liquid(n))
        pres = f"{int(amount) if amount.is_integer() else amount} {unit}"
        return pres, qb, um
    return None, 1.0, "unit"

def _store_slug_from_url(url):
    try:
        path = urlparse(url).path
        parts = [p for p in path.split("/") if p]
        idx = parts.index("store")
        return parts[idx+1] if len(parts) > idx+1 else None
    except Exception:
        return None

def _find_first_key(d, keys):
    if isinstance(d, dict):
        for k in keys:
            if k in d and d[k]:
                return d[k]
        for v in d.values():
            r = _find_first_key(v, keys)
            if r is not None:
                return r
    elif isinstance(d, list):
        for v in d:
            r = _find_first_key(v, keys)
            if r is not None:
                return r
    return None

def _uuid_like(s):
    return isinstance(s, str) and re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", s) is not None

def _extract_store_uuid(captured_blobs):
    # 1) directo por nombre de key
    for blob, _ in captured_blobs:
        val = _find_first_key(blob, ["storeUuid", "storeUUID", "store_id"])
        if isinstance(val, str) and _uuid_like(val):
            return val
    # 2) clave del mapa catalogSectionsMap (Uber suele usar store_uuid como key)
    for blob, _ in captured_blobs:
        data = (blob or {}).get("data") or {}
        csm = data.get("catalogSectionsMap") or blob.get("catalogSectionsMap")
        if isinstance(csm, dict):
            for k in csm.keys():
                if _uuid_like(k):
                    return k
    # 3) objetos tipo store / storeInfoMetadata con uuid
    for blob, _ in captured_blobs:
        store_obj = _find_first_key(blob, ["store", "storeInfoMetadata", "vendor"])
        if isinstance(store_obj, dict):
            for k in ("uuid", "storeUuid", "storeUUID"):
                v = store_obj.get(k)
                if isinstance(v, str) and _uuid_like(v):
                    return v
    return None

# ----------------- main -----------------
def obtener_productos_plazalama():
    captured = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(storage_state=COOKIES) if os.path.exists(COOKIES) else browser.new_context()
        page = ctx.new_page()
        page.set_default_timeout(90000)

        INTERESTING = (
            "getCatalogPresentationV2", "getCatalogPresentation", "catalogPresentation",
            "getStoreV1", "getStore", "/menu"
        )
        current_cat_ctx = {"value": None}

        def on_resp(resp):
            try:
                if any(k in resp.url for k in INTERESTING):
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if "application/json" in ctype or "text/plain" in ctype or "javascript" in ctype:
                        try:
                            data = resp.json()
                        except Exception:
                            txt = resp.text() or ""
                            i = txt.find("{")
                            data = None
                            if i != -1:
                                import json
                                try:
                                    data = json.loads(txt[i:])
                                except Exception:
                                    data = None
                        if data:
                            captured.append((data, current_cat_ctx["value"]))
            except Exception:
                pass

        page.on("response", on_resp)

        page.goto(URL, wait_until="domcontentloaded", timeout=120000)

        try:
            page.wait_for_response(
                lambda r: any(k in r.url for k in INTERESTING)
                and any(t in (r.headers.get("content-type") or "").lower() for t in ("application/json","text/plain","javascript")),
                timeout=15000,
            )
        except Exception:
            pass

        try:
            nav = None
            for sel in ["nav[role='navigation']", "aside nav", "[data-testid='store-section-list'] nav"]:
                nav = page.query_selector(sel)
                if nav:
                    break

            buttons = nav.query_selector_all("button") if nav else []
            if not buttons:
                buttons = page.query_selector_all("button")

            seen_names = set()
            for btn in buttons:
                try:
                    name = (btn.inner_text() or "").strip()
                except Exception:
                    continue
                low = name.lower()
                if not name or len(name) > 40 or low in IGNORAR or name in seen_names:
                    continue
                if not re.search(r"[A-Za-zÁÉÍÓÚÑáéíóúñ]", name):
                    continue

                seen_names.add(name)
                current_cat_ctx["value"] = name
                try:
                    btn.click(force=True)
                except Exception:
                    try:
                        btn.press("Enter")
                    except Exception:
                        pass

                page.wait_for_timeout(600)
                try:
                    page.wait_for_response(
                        lambda r: any(k in r.url for k in INTERESTING)
                        and any(t in (r.headers.get("content-type") or "").lower() for t in ("application/json","text/plain","javascript")),
                        timeout=8000,
                    )
                except Exception:
                    pass

                page.evaluate("window.scrollBy(0, window.innerHeight)")
                page.wait_for_timeout(400)
                page.evaluate("window.scrollTo(0, 0)")
        except Exception:
            pass

        prev_h = 0
        for _ in range(16):
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(500)
            h = page.evaluate("document.body.scrollHeight")
            if h == prev_h:
                break
            prev_h = h

        page.wait_for_timeout(900)
        browser.close()

    # ---------- parseo de blobs ----------
    cat_by_uuid = {}
    for blob, _ctx in captured:
        try:
            data = (blob or {}).get("data") or {}
            for c in ((data.get("breadcrumbs") or {}).get("breadcrumbItems") or []):
                uid = c.get("uuid")
                title = _rich_text(c.get("title")) or _text(c.get("title"))
                if uid and title:
                    cat_by_uuid[uid] = title
            for s in ((data.get("segmentedControlData") or {}).get("segmentedControlItems") or []):
                uid = s.get("uuid")
                title = _rich_text(s.get("title")) or _text(s.get("title"))
                if uid and title:
                    cat_by_uuid[uid] = title
        except Exception:
            pass

    def walk(obj, ctx_cat=None, sec_uuid=None):
        out = []
        if isinstance(obj, dict):
            payload = (obj.get("payload") or {})
            std = payload.get("standardItemsPayload") or obj.get("standardItemsPayload")

            std_title = None
            if isinstance(std, dict):
                std_title = _text(std.get("title")) or _rich_text(std.get("title"))
            if std_title:
                ctx_cat = std_title

            section_uuid = obj.get("catalogSectionUUID") or (std.get("sectionUUID") if isinstance(std, dict) else None)
            if section_uuid and std_title:
                cat_by_uuid.setdefault(section_uuid, std_title)

            if isinstance(std, dict):
                items = std.get("catalogItems") or std.get("items") or []
                if isinstance(items, dict):
                    items = list(items.values())

                for it in items:
                    if not isinstance(it, dict):
                        continue
                    nombre = _text(it.get("title") or (it.get("titleBadge") or {}).get("text"))
                    if not nombre:
                        continue
                    if nombre.strip().lower() in IGNORAR:
                        continue

                    precio = (
                        _price_str((it.get("priceTagline") or {}).get("accessibilityText"))
                        or _price_str((it.get("priceTagline") or {}).get("text"))
                        or _price_str(it.get("price"))
                    )
                    if not precio:
                        continue

                    img = _get_image(it)
                    su = it.get("sectionUuid") or section_uuid
                    ss = it.get("subsectionUuid")
                    categoria = (
                        (su and cat_by_uuid.get(su))
                        or (ss and cat_by_uuid.get(ss))
                        or ctx_cat
                        or "Sin categoría"
                    )

                    is_sold_out = bool(it.get("isSoldOut", False))
                    is_available = it.get("isAvailable")
                    availability = (is_available is not False) and (not is_sold_out)

                    prod_uuid = (it.get("productInfo") or {}).get("productUuid") \
                                or it.get("productUuid") or it.get("uuid")

                    pres, qty_base, unit_meas = _infer_presentation(nombre, precio, categoria)

                    out.append({
                        "nombre": nombre.strip(),
                        "precio": precio.strip(),
                        "image_url": img,
                        "categoria": categoria,

                        "availability": bool(availability),
                        "captured_at": _now_iso(),
                        "category_raw": categoria,
                        "currency": "DOP",
                        "is_promo": False,
                        "is_sold_out": bool(is_sold_out),
                        "price": _price_num(precio),
                        "price_regular": None,

                        "presentation": pres,
                        "quantity_base": float(qty_base),
                        "unit_measure": unit_meas,

                        "product_uuid": prod_uuid,
                        "sku_ext": prod_uuid,
                    })

            for v in obj.values():
                if isinstance(v, (dict, list)):
                    out += walk(v, ctx_cat=ctx_cat, sec_uuid=section_uuid or sec_uuid)

        elif isinstance(obj, list):
            for v in obj:
                out += walk(v, ctx_cat=ctx_cat, sec_uuid=sec_uuid)

        return out

    productos = []
    for blob, ctx in captured:
        productos.extend(walk(blob, ctx_cat=ctx))

    vistos, salida = set(), []
    for it in productos:
        key = (it["nombre"], it["precio"], it.get("image_url"))
        if key not in vistos:
            vistos.add(key)
            salida.append(it)

    # ------- anexar store info (slug + uuid) -------
    store_slug = _store_slug_from_url(URL) or "plaza-lama-27-de-febrero"
    store_uuid = _extract_store_uuid(captured)

    for it in salida:
        it["store_slug"] = store_slug
        it["store_uuid"] = store_uuid if isinstance(store_uuid, str) else None

    return jsonify(salida)

# (opcional para correr directo)
if __name__ == "__main__":
    from flask import Flask
    app = Flask(__name__)
    with app.app_context():
        print("Probando Plaza Lama…")
        r = obtener_productos_plazalama()
        data = r.get_json(force=True)
        print("Productos:", len(data))
        # Debug rápido del store_uuid
        print("store_uuid:", (data[0].get("store_uuid") if data else None))

        
        '''
# scraping/realtime_plaza_lama.py
from flask import jsonify
from playwright.sync_api import sync_playwright
import os, re, json
from datetime import datetime, timezone
from urllib.parse import urlparse

# —— Forzar conexión directa: evita errores tipo ERR_PROXY_CONNECTION_FAILED
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
    os.environ.pop(_k, None)

URL = "https://www.ubereats.com/do-en/store/plaza-lama-27-de-febrero/m69OjGP4SjyGYIMPfqyhcg"
COOKIES = "cookies_ubereats.json"

IGNORAR = {"sign in", "sign up", "log in", "quick view", "ver rápido"}

# ----------------- helpers -----------------
def _now_iso():
    return datetime.now(timezone.utc).isoformat()

def _normalize_spaces(s: str):
    return re.sub(r"\s+", " ", (s or "").replace("\u00a0", " ")).strip()

def _text(x):
    if isinstance(x, dict):
        v = (x.get("text") or x.get("title") or "").strip()
        if v:
            return v
        t = (x.get("titleBadge") or {}).get("text")
        if isinstance(t, str) and t.strip():
            return t.strip()
        return ""
    return (x or "").strip()

def _rich_text(rt):
    try:
        els = ((rt or {}).get("richTextElements") or [])
        for el in els:
            t = _text(el.get("text"))
            if t:
                return t
    except Exception:
        pass
    return None

def _get_image(it):
    url = it.get("imageUrl") or it.get("image")
    if isinstance(url, dict):
        url = url.get("url") or url.get("imageUrl")
    if not url and isinstance(it.get("images"), list) and it["images"]:
        url = it["images"][0].get("imageUrl")
    return url

def _digits_to_cents(s: str):
    """'DOP 1,399.00' -> 139900 ; '13.99' -> 1399 ; None si no hay dígitos."""
    if not isinstance(s, str):
        return None
    digits = re.sub(r"[^\d]", "", s)
    return int(digits) if digits else None

def _raw_price_from_item(it):
    """
    Prioridad (siempre queremos CENTAVOS como entero):
      1) it['price'] (Uber lo manda en centavos, p.ej. 139900)
      2) productDetailsItems[].payload.pricingPayload.pricingRichText.accessibilityText
      3) priceTagline.{accessibilityText|text|richTextElements[].text.text}
    Devuelve (cents:int, pretty:str|None)
    """
    # 1) entero crudo
    p = it.get("price")
    if isinstance(p, int):
        return p, None

    # 2) pricingRichText.accessibilityText
    try:
        pdi = it.get("productDetailsItems")
        if isinstance(pdi, list):
            for ent in pdi:
                pr = (((ent or {}).get("payload") or {}).get("pricingPayload") or {}).get("pricingRichText") or {}
                acc = pr.get("accessibilityText") or pr.get("text")
                if isinstance(acc, str) and acc.strip():
                    cents = _digits_to_cents(acc)
                    if cents is not None:
                        return cents, acc
    except Exception:
        pass

    # 3) priceTagline
    pt = it.get("priceTagline") or {}
    for k in ("accessibilityText", "text"):
        s = pt.get(k)
        if isinstance(s, str) and s.strip():
            cents = _digits_to_cents(s)
            if cents is not None:
                return cents, s
    r = pt.get("richTextElements")
    if isinstance(r, list):
        for el in r:
            txt = (((el or {}).get("text") or {}).get("text"))
            if isinstance(txt, str) and txt.strip():
                cents = _digits_to_cents(txt)
                if cents is not None:
                    return cents, txt
    return None, None

def _is_liquid(nombre: str):
    n = (nombre or "").lower()
    LIQ = [
        "leche","jugo","zumo","aceite","agua","refresco","soda","malta","bebida",
        "yogurt","yoghurt","yogur","salsa","vinagre","caldo","sopa","cerveza","vino",
        "ron","licor","te ","té ","milk","juice"
    ]
    return any(k in n for k in LIQ)

_WORD2NUM = {
    "one":1,"two":2,"three":3,"four":4,"five":5,"six":6,"seven":7,"eight":8,"nine":9,"ten":10,
    "uno":1,"dos":2,"tres":3,"cuatro":4,"cinco":5,"seis":6,"siete":7,"ocho":8,"nueve":9,"diez":10,
}

def _parse_pack(nombre):
    s = _normalize_spaces(nombre).lower()
    m = re.search(r"\b([a-z]+|\d+)\s*pack\b.*?\b(\d+(?:\.\d+)?)\s*(ml|g|gr|kg|l|lt|oz)\b", s, re.I)
    if m:
        c = m.group(1)
        cnt = _WORD2NUM.get(c, None)
        if cnt is None:
            try:
                cnt = int(c)
            except Exception:
                cnt = None
        size = float(m.group(2))
        unit = m.group(3).lower().replace("gr","g").replace("lt","l")
        if cnt and size and unit:
            return (cnt, size, unit)
    m2 = re.search(r"\b(\d+)\s*[xX]\s*(\d+(?:\.\d+)?)\s*(ml|g|gr|kg|l|lt|oz)\b", s)
    if m2:
        return (int(m2.group(1)), float(m2.group(2)), m2.group(3).lower().replace("gr","g").replace("lt","l"))
    m3 = re.search(r"\bpack(?:\s*de)?\s*(\d+)\b.*?\b(\d+(?:\.\d+)?)\s*(ml|g|gr|kg|l|lt|oz)\b", s)
    if m3:
        return (int(m3.group(1)), float(m3.group(2)), m3.group(3).lower().replace("gr","g").replace("lt","l"))
    return None

def _unit_to_base(amount, unit, as_liquid=False):
    u = unit.lower()
    if u == "ml": return float(amount), "ml"
    if u in ("l","lt"): return float(amount)*1000.0, "ml"
    if u in ("g","gr"): return float(amount), "g"
    if u == "kg": return float(amount)*1000.0, "g"
    if u == "oz":
        if as_liquid: return float(amount)*29.5735, "ml"
        else: return float(amount)*28.3495, "g"
    return 1.0, "unit"

def _infer_presentation(nombre, precio_pretty, categoria):
    n = _normalize_spaces(nombre or "")
    p = _normalize_spaces(precio_pretty or "")
    if "/lb" in p.lower() or re.search(r"\bpor\s+libras?\b", n.lower()):
        return "1 lb", 453.592, "g"
    if re.search(r"\bpor\s+unidad\b", n.lower()) or re.search(r"\bunidad(es)?\b", n.lower()):
        return "1 unidad", 1.0, "unit"
    pack = _parse_pack(n)
    if pack:
        cnt, size, unit = pack
        qb, um = _unit_to_base(size, unit, as_liquid=_is_liquid(n))
        return f"{cnt}x{int(size) if float(size).is_integer() else size} {unit}", cnt * qb, um
    m = re.search(r"\b(\d+(?:\.\d+)?)\s*(ml|g|gr|kg|l|lt|oz)\b", n.lower())
    if m:
        amount = float(m.group(1)); unit = m.group(2)
        qb, um = _unit_to_base(amount, unit, as_liquid=_is_liquid(n))
        pres = f"{int(amount) if amount.is_integer() else amount} {unit}"
        return pres, qb, um
    return None, 1.0, "unit"

def _store_slug_from_url(url):
    try:
        path = urlparse(url).path
        parts = [p for p in path.split("/") if p]
        idx = parts.index("store")
        return parts[idx+1] if len(parts) > idx+1 else None
    except Exception:
        return None

def _find_first_key(d, keys):
    if isinstance(d, dict):
        for k in keys:
            if k in d and d[k]:
                return d[k]
        for v in d.values():
            r = _find_first_key(v, keys)
            if r is not None:
                return r
    elif isinstance(d, list):
        for v in d:
            r = _find_first_key(v, keys)
            if r is not None:
                return r
    return None

def _uuid_like(s):
    return isinstance(s, str) and re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", s) is not None

def _extract_store_uuid(captured_blobs):
    for blob, _ in captured_blobs:
        val = _find_first_key(blob, ["storeUuid", "storeUUID", "store_id"])
        if isinstance(val, str) and _uuid_like(val):
            return val
    for blob, _ in captured_blobs:
        data = (blob or {}).get("data") or {}
        csm = data.get("catalogSectionsMap") or blob.get("catalogSectionsMap")
        if isinstance(csm, dict):
            for k in csm.keys():
                if _uuid_like(k):
                    return k
    for blob, _ in captured_blobs:
        store_obj = _find_first_key(blob, ["store", "storeInfoMetadata", "vendor"])
        if isinstance(store_obj, dict):
            for k in ("uuid", "storeUuid", "storeUUID"):
                v = store_obj.get(k)
                if isinstance(v, str) and _uuid_like(v):
                    return v
    return None

# ----------------- main -----------------
def obtener_productos_plazalama():
    captured = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)  # sin proxy
        ctx = browser.new_context(storage_state=COOKIES) if os.path.exists(COOKIES) else browser.new_context()
        page = ctx.new_page()
        page.set_default_timeout(90000)

        INTERESTING = (
            "getCatalogPresentationV2", "getCatalogPresentation", "catalogPresentation",
            "getStoreV1", "getStore", "/menu", "getMenuItemV1", "getMenuItem"
        )
        current_cat_ctx = {"value": None}

        def on_resp(resp):
            try:
                if any(k in resp.url for k in INTERESTING):
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if "application/json" in ctype or "text/plain" in ctype or "javascript" in ctype:
                        try:
                            data = resp.json()
                        except Exception:
                            txt = resp.text() or ""
                            i = txt.find("{")
                            data = None
                            if i != -1:
                                try:
                                    data = json.loads(txt[i:])
                                except Exception:
                                    data = None
                        if data:
                            captured.append((data, current_cat_ctx["value"]))
            except Exception:
                pass

        page.on("response", on_resp)

        page.goto(URL, wait_until="domcontentloaded", timeout=120000)

        # Clic en navegación para hidratar más secciones
        try:
            nav = None
            for sel in ["nav[role='navigation']", "aside nav", "[data-testid='store-section-list'] nav"]:
                nav = page.query_selector(sel)
                if nav:
                    break

            buttons = nav.query_selector_all("button") if nav else []
            if not buttons:
                buttons = page.query_selector_all("button")

            seen_names = set()
            for btn in buttons:
                try:
                    name = (btn.inner_text() or "").strip()
                except Exception:
                    continue
                low = name.lower()
                if not name or len(name) > 40 or low in IGNORAR or name in seen_names:
                    continue
                if not re.search(r"[A-Za-zÁÉÍÓÚÑáéíóúñ]", name):
                    continue

                seen_names.add(name)
                current_cat_ctx["value"] = name
                try:
                    btn.click(force=True)
                except Exception:
                    try:
                        btn.press("Enter")
                    except Exception:
                        pass
                page.wait_for_timeout(600)
        except Exception:
            pass

        # Scroll profundo
        prev_h = 0
        for _ in range(16):
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(500)
            h = page.evaluate("document.body.scrollHeight")
            if h == prev_h:
                break
            prev_h = h

        page.wait_for_timeout(900)
        browser.close()

    # ---------- parseo de blobs ----------
    cat_by_uuid = {}
    for blob, _ctx in captured:
        try:
            data = (blob or {}).get("data") or {}
            for c in ((data.get("breadcrumbs") or {}).get("breadcrumbItems") or []):
                uid = c.get("uuid")
                title = _rich_text(c.get("title")) or _text(c.get("title"))
                if uid and title:
                    cat_by_uuid[uid] = title
            for s in ((data.get("segmentedControlData") or {}).get("segmentedControlItems") or []):
                uid = s.get("uuid")
                title = _rich_text(s.get("title")) or _text(s.get("title"))
                if uid and title:
                    cat_by_uuid[uid] = title
        except Exception:
            pass

    def walk(obj, ctx_cat=None, sec_uuid=None):
        out = []
        if isinstance(obj, dict):
            payload = (obj.get("payload") or {})
            std = payload.get("standardItemsPayload") or obj.get("standardItemsPayload")

            std_title = None
            if isinstance(std, dict):
                std_title = _text(std.get("title")) or _rich_text(std.get("title"))
            if std_title:
                ctx_cat = std_title

            section_uuid = obj.get("catalogSectionUUID") or (std.get("sectionUUID") if isinstance(std, dict) else None)
            if section_uuid and std_title:
                cat_by_uuid.setdefault(section_uuid, std_title)

            if isinstance(std, dict):
                items = std.get("catalogItems") or std.get("items") or []
                if isinstance(items, dict):
                    items = list(items.values())

                for it in items:
                    if not isinstance(it, dict):
                        continue
                    nombre = _text(it.get("title") or (it.get("titleBadge") or {}).get("text"))
                    if not nombre:
                        continue
                    if nombre.strip().lower() in IGNORAR:
                        continue

                    cents, pretty = _raw_price_from_item(it)
                    if cents is None:
                        continue

                    img = _get_image(it)
                    su = it.get("sectionUuid") or section_uuid
                    ss = it.get("subsectionUuid")
                    categoria = (
                        (su and cat_by_uuid.get(su))
                        or (ss and cat_by_uuid.get(ss))
                        or ctx_cat
                        or "Sin categoría"
                    )

                    is_sold_out = bool(it.get("isSoldOut", False))
                    is_available = it.get("isAvailable")
                    availability = (is_available is not False) and (not is_sold_out)

                    prod_uuid = (it.get("productInfo") or {}).get("productUuid") \
                                or it.get("productUuid") or it.get("uuid")

                    pres, qty_base, unit_meas = _infer_presentation(nombre, pretty, categoria)

                    out.append({
                        "nombre": nombre.strip(),

                        # —— PRECIOS EN CENTAVOS (sin conversión)
                        "precio": str(int(cents)),     # string crudo
                        "precio_num": int(cents),      # entero crudo
                        "price": int(cents),           # compat
                        "precio_str": (pretty if isinstance(pretty, str) else None),

                        "image_url": img,
                        "categoria": categoria,

                        "availability": bool(availability),
                        "captured_at": _now_iso(),
                        "category_raw": categoria,
                        "currency": "DOP",
                        "is_promo": False,
                        "is_sold_out": bool(is_sold_out),

                        # presentación / medidas
                        "presentation": pres,
                        "quantity_base": float(qty_base),
                        "unit_measure": unit_meas,

                        # ids
                        "product_uuid": prod_uuid,
                        "sku_ext": prod_uuid,
                    })

            for v in obj.values():
                if isinstance(v, (dict, list)):
                    out += walk(v, ctx_cat=ctx_cat, sec_uuid=section_uuid or sec_uuid)

        elif isinstance(obj, list):
            for v in obj:
                out += walk(v, ctx_cat=ctx_cat, sec_uuid=sec_uuid)

        return out

    productos = []
    for blob, ctx in captured:
        productos.extend(walk(blob, ctx_cat=ctx))

    # de-dup (nombre, precio_num, image)
    vistos, salida = set(), []
    for it in productos:
        key = (it["nombre"], it["precio_num"], it.get("image_url"))
        if key not in vistos:
            vistos.add(key)
            salida.append(it)

    # ------- anexar store info (slug + uuid) -------
    store_slug = _store_slug_from_url(URL) or "plaza-lama-27-de-febrero"
    store_uuid = _extract_store_uuid(captured)

    for it in salida:
        it["store_slug"] = store_slug
        it["store_uuid"] = store_uuid if isinstance(store_uuid, str) else None

    return jsonify(salida)

# (opcional para probar solo este archivo)
if __name__ == "__main__":
    from flask import Flask
    app = Flask(__name__)
    with app.app_context():
        print("Probando Plaza Lama…")
        r = obtener_productos_plazalama()
        data = r.get_json(force=True)
        print("Productos:", len(data))
        if data:
            print(json.dumps(data[:5], indent=2, ensure_ascii=False))
