'''

# scraping/realtime_sirena_scraper.py
from flask import jsonify
from playwright.sync_api import sync_playwright
import os, re, json
from datetime import datetime, timezone
from urllib.parse import urlparse

URL = "https://www.ubereats.com/store/supermercados-sirena-winston-churchill/0b7e4af8-6019-4a2d-94cf-914602771a53"
COOKIES = "cookies_ubereats.json"

IGNORAR = {"sign in", "sign up", "log in", "quick view", "ver rápido", "ver todo", "see all"}

def _now_iso():
    return datetime.now(timezone.utc).isoformat()

def _normalize_spaces(s):
    return re.sub(r"\s+", " ", (s or "").replace("\u00a0", " ")).strip()

def _text(x):
    if isinstance(x, dict):
        v = (x.get("text") or x.get("title") or "").strip()
        if v: return v
        t = (x.get("titleBadge") or {}).get("text")
        if isinstance(t, str) and t.strip(): return t.strip()
        return ""
    return (x or "").strip()

def _rich_text(rt):
    try:
        els = ((rt or {}).get("richTextElements") or [])
        for el in els:
            t = _text(el.get("text"))
            if t: return t
    except Exception:
        pass
    return None

def _price_str(v):
    if v is None: return None
    if isinstance(v, (int, float)):
        # UberEats a veces manda centavos como int >= 1000
        return f"DOP {v/100:.2f}" if isinstance(v, int) and v >= 1000 else f"DOP {float(v):.2f}"
    s = _normalize_spaces(str(v))
    m = re.search(r"(?:DOP|RD\$)\s*[\d\.,]+(?:\s*/[a-z]+)?", s, re.I)
    if m: return m.group(0).rstrip(" ,;")
    m2 = re.search(r"([\d\.,]+)(\s*/[A-Za-z]+)?", s)
    return f"DOP {m2.group(1)}{m2.group(2) or ''}".rstrip(" ,;") if m2 else s.rstrip(" ,;")

def _price_num(v):
    if v is None: return None
    if isinstance(v, (int, float)):
        return round(v/100.0, 2) if isinstance(v, int) and v >= 1000 else float(v)
    if isinstance(v, dict):
        v = v.get("text") or v.get("accessibilityText")
    if not isinstance(v, str): return None
    s = _normalize_spaces(v)
    nums = re.findall(r"(\d+(?:[.,]\d{1,2})?)", s)
    if not nums: return None
    try: return float(nums[-1].replace(",", ""))
    except Exception: return None

def _get_image(it):
    url = it.get("imageUrl") or it.get("image")
    if isinstance(url, dict): url = url.get("url") or url.get("imageUrl")
    if not url and isinstance(it.get("images"), list) and it["images"]:
        url = it["images"][0].get("imageUrl")
    return url

def _is_liquid(nombre):
    n = (nombre or "").lower()
    LIQ = ["leche","jugo","zumo","aceite","agua","refresco","soda","malta","bebida","yogurt","salsa","vinagre","caldo","sopa","cerveza","vino","ron","licor","té","te "]
    return any(k in n for k in LIQ)

def _unit_to_base(amount, unit, as_liquid=False):
    u = unit.lower()
    if u == "ml": return float(amount), "ml"
    if u in ("l","lt"): return float(amount)*1000.0, "ml"
    if u in ("g","gr"): return float(amount), "g"
    if u == "kg": return float(amount)*1000.0, "g"
    if u == "oz":
        return (float(amount)*29.5735, "ml") if as_liquid else (float(amount)*28.3495, "g")
    return 1.0, "unit"

def _parse_pack(nombre):
    s = _normalize_spaces(nombre).lower()
    m = re.search(r"\b(\d+)\s*[xX]\s*(\d+(?:\.\d+)?)\s*(ml|g|gr|kg|l|lt|oz)\b", s)
    return (int(m.group(1)), float(m.group(2)), m.group(3).lower().replace("gr","g").replace("lt","l")) if m else None

def _infer_presentation(nombre, precio):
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

# ----------------- principal -----------------
def obtener_productos_sirena():
    captured = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(storage_state=COOKIES) if os.path.exists(COOKIES) else browser.new_context()
        page = ctx.new_page()
        page.set_default_timeout(90000)

        INTERESTING = ("getCatalogPresentationV2","getCatalogPresentation","catalogPresentation","getStoreV1","getStore","/menu")
        current_cat_ctx = {"value": None}

        def on_resp(resp):
            try:
                if any(k in resp.url for k in INTERESTING):
                    ct = (resp.headers.get("content-type") or "").lower()
                    if "application/json" in ct or "text/plain" in ct or "javascript" in ct:
                        try:
                            data = resp.json()
                        except Exception:
                            txt = resp.text() or ""
                            i = txt.find("{")
                            data = json.loads(txt[i:]) if i != -1 else None
                        if isinstance(data, dict):
                            captured.append((data, current_cat_ctx["value"]))
            except Exception:
                pass

        page.on("response", on_resp)

        page.goto(URL, wait_until="domcontentloaded", timeout=120000)

        # Tocar navegación lateral (si existe) para hidratar secciones
        try:
            nav = None
            for sel in ["nav[role='navigation']", "aside nav", "[data-testid='store-section-list'] nav"]:
                nav = page.query_selector(sel)
                if nav: break

            buttons = nav.query_selector_all("button,a[href]") if nav else []
            if not buttons:
                buttons = page.query_selector_all("button,a[href]")

            seen = set()
            for btn in buttons:
                try:
                    name = (btn.inner_text() or "").strip()
                except Exception:
                    continue
                low = name.lower()
                if not name or len(name) > 40 or low in IGNORAR or name in seen:
                    continue
                if not re.search(r"[A-Za-zÁÉÍÓÚÑáéíóúñ]", name):
                    continue

                seen.add(name)
                current_cat_ctx["value"] = name
                try: btn.click(force=True)
                except Exception:
                    try: btn.press("Enter")
                    except Exception: pass

                page.wait_for_timeout(600)
        except Exception:
            pass

        # Scroll profundo hasta que no crezca más el body
        prev_h = 0
        for _ in range(20):
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(500)
            h = page.evaluate("document.body.scrollHeight")
            if h == prev_h: break
            prev_h = h

        page.wait_for_timeout(900)
        browser.close()

    # ---------- Parseo de blobs (JSON-first) ----------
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

            if isinstance(std, dict):
                items = std.get("catalogItems") or std.get("items") or []
                if isinstance(items, dict):
                    items = list(items.values())

                for it in items:
                    if not isinstance(it, dict): continue
                    nombre = _text(it.get("title") or (it.get("titleBadge") or {}).get("text"))
                    if not nombre or nombre.strip().lower() in IGNORAR:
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
                    categoria = ctx_cat or "Sin categoría"
                    if su:
                        # muchas veces la sección ya describe bien la categoría
                        categoria = categoria

                    is_sold_out = bool(it.get("isSoldOut", False))
                    is_available = it.get("isAvailable")
                    availability = (is_available is not False) and (not is_sold_out)

                    prod_uuid = (it.get("productInfo") or {}).get("productUuid") \
                                or it.get("productUuid") or it.get("uuid")

                    pres, qty_base, unit_meas = _infer_presentation(nombre, precio)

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
    for blob, _ctx in captured:
        productos.extend(walk(blob, ctx_cat=_ctx))

    # de-dup
    vistos, salida = set(), []
    for it in productos:
        key = (it["nombre"], it["precio"], it.get("image_url"))
        if key not in vistos:
            vistos.add(key)
            salida.append(it)

    # anexar store info
    store_slug = _store_slug_from_url(URL) or "supermercados-sirena-winston-churchill"
    # (store_uuid no siempre viene en estos blobs; podemos dejarlo None)
    for it in salida:
        it["store_slug"] = store_slug
        it["store_uuid"] = None

    return jsonify(salida)

'''
# scraping/realtime_sirena_scraper.py
from flask import jsonify
from playwright.sync_api import sync_playwright
import os, re, json
from datetime import datetime, timezone
from urllib.parse import urlparse

# —— Forzar conexión directa: evita errores tipo ERR_PROXY_CONNECTION_FAILED
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
    os.environ.pop(_k, None)

URL = "https://www.ubereats.com/store/supermercados-sirena-winston-churchill/0b7e4af8-6019-4a2d-94cf-914602771a53"
COOKIES = "cookies_ubereats.json"

IGNORAR = {"sign in", "sign up", "log in", "quick view", "ver rápido", "ver rapido", "all"}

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
    Prioridad (siempre en CENTAVOS):
      1) it['price'] (entero crudo Uber)
      2) productDetailsItems[].payload.pricingPayload.pricingRichText.accessibilityText
      3) priceTagline.{accessibilityText|text|richTextElements[].text.text}
    Devuelve (cents:int, pretty:str|None)
    """
    p = it.get("price")
    if isinstance(p, int):
        return p, None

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
def obtener_productos_sirena():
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

        # Clic en navegación para hidratar más secciones (dentro de main)
        try:
            cont = page.query_selector("[data-testid='store-desktop-loaded-coi']") or page.query_selector("main")
            nav = None
            for sel in ["aside nav", "[data-testid='store-section-list'] nav", "nav[role='navigation']"]:
                nav = cont.query_selector(sel) if cont else None
                if nav:
                    break

            buttons = nav.query_selector_all("button, a[href], [role='tab'], [role='button']") if nav else []
            if not buttons:
                buttons = page.query_selector_all("button")

            def _valid(btn):
                try:
                    t = (btn.inner_text() or "").strip()
                    if not t or len(t) > 60: return False
                    if t.lower() in IGNORAR: return False
                    if not re.search(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]", t): return False
                    return True
                except Exception:
                    return False

            seen_names = set()
            for btn in buttons:
                if not _valid(btn): 
                    continue
                name = (btn.inner_text() or "").strip()
                if name in seen_names: 
                    continue
                seen_names.add(name)
                current_cat_ctx["value"] = name
                try:
                    if btn.is_visible() and btn.is_enabled():
                        btn.click(force=True)
                    else:
                        btn.press("Enter")
                except Exception:
                    try:
                        btn.press("Enter")
                    except Exception:
                        pass
                page.wait_for_timeout(700)
        except Exception:
            pass

        # Scroll profundo + “See all”
        def _click_all_see_all_once():
            labels = ["See all","Ver todo","Ver más","Ver mas","View all","Show all","Cargar más","Mostrar más","Load more"]
            selectors = []
            for t in labels:
                selectors += [f"button:has-text('{t}')", f"a:has-text('{t}')", f"[role='button']:has-text('{t}')", f"span:has-text('{t}')"]
            elems = []
            for sel in selectors:
                try:
                    elems += page.query_selector_all(sel)
                except Exception:
                    pass
            clicked = 0
            for el in elems:
                try:
                    if el.is_visible() and el.is_enabled():
                        el.scroll_into_view_if_needed()
                        page.wait_for_timeout(120)
                        el.click(force=True)
                        clicked += 1
                        page.wait_for_timeout(300)
                except Exception:
                    continue
            return clicked

        prev_h = 0
        for _ in range(16):
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(500)
            _click_all_see_all_once()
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
                    if not nombre or nombre.strip().lower() in IGNORAR:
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
    store_slug = _store_slug_from_url(URL) or "supermercados-sirena-winston-churchill"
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
        print("Probando Sirena…")
        r = obtener_productos_sirena()
        data = r.get_json(force=True)
        print("Productos:", len(data))
        if data:
            print(json.dumps(data[:5], indent=2, ensure_ascii=False))
