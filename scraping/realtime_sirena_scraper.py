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
