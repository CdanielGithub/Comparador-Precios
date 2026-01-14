'''

from playwright.sync_api import sync_playwright
import json
import os

def scrapear_carrefour_browser():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)

        # ✅ Usa las cookies guardadas para mantener sesión y dirección activa
        context = browser.new_context(storage_state="cookies_ubereats.json")
        page = context.new_page()

        print("Abriendo la tienda Carrefour en Uber Eats...")
        page.goto("https://www.ubereats.com/store/carrefour-market-villa-mella/101e8f32-b470-5126-a76a-c7f4c4dbcbcb", timeout=60000)

        input("👉 Presiona Enter cuando veas los productos cargados en pantalla...")

        print("\n📦 Buscando productos en Carrefour...\n")

        resultados = page.evaluate("""
        () => {
            const productos = [];
            const items = document.querySelectorAll('div');

            items.forEach(item => {
                const text = item.innerText;
                if (text && text.includes("DOP")) {
                    const partes = text.split('\\n');
                    const precio = partes.find(p => p.startsWith("DOP"));
                    const nombre = partes.find(p => !p.startsWith("DOP") && p.length > 2);
                    if (precio && nombre) {
                        productos.push({
                            nombre: nombre.trim(),
                            precio: precio.trim()
                        });
                    }
                }
            });

            return productos;
        }
        """)

        os.makedirs("resultados", exist_ok=True)
        with open("resultados/carrefour.json", "w", encoding="utf-8") as f:
            json.dump(resultados, f, indent=2, ensure_ascii=False)

        print(f"\n✅ Guardado exitosamente en resultados/carrefour.json ({len(resultados)} productos)\n")
        input("Presiona Enter para cerrar el navegador...")
        browser.close()

if __name__ == "__main__":
    scrapear_carrefour_browser()
'''
# scraping/realtime_carrefour_scraper.py
from flask import jsonify
from playwright.sync_api import sync_playwright
import os, re, json
from datetime import datetime, timezone
from urllib.parse import urlparse

# Usa la misma tienda que el main/STORE_URLS
URL = "https://www.ubereats.com/store/carrefour-quisqueya/MvAdXjOoV4WJyKr7O8VIyQ"
COOKIES = "cookies_ubereats.json"

# ---------- helpers compartidos ----------
def _now_iso():
    return datetime.now(timezone.utc).isoformat()

def _sp(s):
    return re.sub(r"\s+", " ", (s or "").replace("\u00a0", " ")).strip()

# --- normalización de números con miles/decimales mixtos (., , y espacios)
_NUM_CHUNK_RE = re.compile(
    r"(\d{1,3}(?:[.\s,]\d{3})+(?:[.,]\d{2})?|\d+(?:[.,]\d{2})?|\d+)"
)

def _to_float_mixed(s: str):
    if not s:
        return None
    s = str(s).strip()
    s = re.sub(r"(?:RD\$|DOP|\$|USD|US\$)\s*", "", s, flags=re.I)
    m = _NUM_CHUNK_RE.search(s)
    if not m:
        return None
    ns = m.group(1)

    has_dot = "." in ns
    has_com = "," in ns
    if has_dot and has_com:
        last = max(ns.rfind("."), ns.rfind(","))
        dec = ns[last]
        thou = "," if dec == "." else "."
        ns = ns.replace(thou, "")
        ns = ns.replace(dec, ".")
    elif has_com and not has_dot:
        if re.search(r",\d{1,2}$", ns):
            ns = ns.replace(",", ".")
        else:
            ns = ns.replace(",", "")
    elif has_dot and not has_com:
        if re.search(r"\.\d{1,2}$", ns):
            pass
        else:
            ns = ns.replace(".", "")
    try:
        return float(ns)
    except Exception:
        return None

def _price_str(v):
    """Normaliza a string con prefijo DOP."""
    if v is None:
        return None
    if isinstance(v, dict):
        t = v.get("text") or v.get("accessibilityText")
        if isinstance(t, str):
            t = _sp(t)
            if re.fullmatch(r"[\d\.,]+", t):
                return f"DOP {t}"
            return t if re.search(r"\bDOP\b|\bRD\$", t, re.I) else f"DOP {t}"
        return None
    if isinstance(v, (int, float)):
        if isinstance(v, int) and v >= 1000:  # centavos
            return f"DOP {v/100:.2f}"
        return f"DOP {float(v):.2f}"
    s = _sp(str(v))
    if re.fullmatch(r"[\d\.,]+", s):
        return f"DOP {s}"
    return s if re.search(r"\bDOP\b|\bRD\$", s, re.I) else f"DOP {s}"

def _price_num(v):
    """Devuelve precio como float (maneja ints en centavos y textos complejos)."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return round(v/100.0, 2) if isinstance(v, int) and v >= 1000 else float(v)
    if isinstance(v, dict):
        v = v.get("text") or v.get("accessibilityText")
    if not isinstance(v, str):
        return None
    return _to_float_mixed(v)

def _title_text(t):
    """Extrae texto de title/richTextElements comunes en UberEats."""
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
                tx = (el.get("text") or {}).get("text")
                if isinstance(tx, dict):
                    s = tx.get("text")
                    if isinstance(s, str) and s.strip():
                        return s.strip()
    return ""

def _maybe_json(resp):
    """Parsea body como JSON aunque el content-type no lo diga."""
    try:
        ct = (resp.headers.get("content-type") or "").lower()
        if any(k in ct for k in ("json","javascript","text/plain")):
            txt = resp.text()
            if not txt:
                return None
            i = txt.find("{")
            if i == -1:
                return None
            return json.loads(txt[i:])
    except Exception:
        pass
    return None

def _cat_from_meta(d):
    """Intenta inferir categoría de alto nivel desde breadcrumbs/segmentedControl."""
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
        idx = parts.index("store")
        return parts[idx+1] if len(parts) > idx+1 else None
    except Exception:
        return None

def _safe_uuid_like(s):
    return isinstance(s, str) and len(s) >= 32 and "-" in s

def _extract_store_meta(blobs):
    """Obtiene store_uuid, store_slug y currency desde blobs."""
    store_uuid = None
    store_slug = None
    currency = None
    for b in blobs:
        data = b.get("data")
        if not isinstance(data, dict):
            continue
        if any(k in data for k in ("location","currencyCode","sections","breadcrumbs","storeInfoMetadata")):
            if _safe_uuid_like(data.get("uuid")):
                store_uuid = data.get("uuid")
            if isinstance(data.get("slug"), str) and data.get("slug"):
                store_slug = data.get("slug")
            if isinstance(data.get("currencyCode"), str) and data.get("currencyCode"):
                currency = data.get("currencyCode")
    return store_uuid, store_slug, currency

# --- Parse presentación / cantidades (como en Olé) ---
_FLUID_HINTS = re.compile(
    r"\b(jugo|yogurt|yoka|yop|bebida|refresco|agua|mineral|leche|aceite|vinagre|salsa|jarabe|sirop|caldo|cerveza|vino|licor|ron)\b",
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
    if unit == "ml": return num, "ml"
    if unit == "l":  return num * 1000.0, "ml"
    if unit == "gal":return num * 3785.41, "ml"
    if unit == "g":  return num, "g"
    if unit == "kg": return num * 1000.0, "g"
    if unit == "lb": return num * 453.592, "g"
    if unit == "oz":
        return (num * 29.5735, "ml") if is_fluid else (num * 28.3495, "g")
    return 1.0, "unit"

_PACK_RE  = re.compile(r"(\d+)\s*[xX]\s*(\d+(?:[.,]\d+)?)\s*(ml|l|lt|oz|g|grs?|kg|lb|gal|gl)\b", re.I)
_UNITS_RE = re.compile(r"(\d+)\s*(?:u|ud|uds|unidad(?:es)?)\b", re.I)
_SINGLE_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(ml|l|lt|oz|g|grs?|kg|lb|gal|gl)\b", re.I)
_SINGLE_TIGHT_RE = re.compile(r"(\d+(?:[.,]\d+)?)(ml|l|lt|oz|g|grs?|kg|lb|gal|gl)\b", re.I)

def _parse_presentation(name, section=None):
    if not isinstance(name, str):
        return None, 1.0, "unit"
    sl = name.lower()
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
        pres = f"{m3.group(1)} {unit}"
        qty, um = _to_base_qty(num, unit, is_fluid)
        return pres, qty, um

    return None, 1.0, "unit"

# --------- UI/Selección de categorías ----------
IGNORAR_CAT = {
    "sign in","sign up","log in",
    "quick view","ver rápido","ver rapido",
    "all","see all","ver todo","ver más","ver mas",
    "create a business account","add your restaurant","sign up to deliver",
    "get a ride","iphone","android","google play","app store"
}

def _is_valid_category_el(el):
    try:
        txt = (el.inner_text() or "").strip()
        if not txt or len(txt) > 60:
            return False
        low = txt.lower()
        if low in IGNORAR_CAT:
            return False
        if not re.search(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]", txt):
            return False
        href = (el.get_attribute("href") or "").lower()
        if any(s in href for s in ("play.google", "apps.apple", "appstore", "/mobile/", "uber.com/g/")):
            return False
        return True
    except Exception:
        return False

# ---------- recolector desde blobs ----------
def _extract_price_from_item(it):
    """Busca el precio en múltiples rutas conocidas del schema de UberEats."""
    # price directo o tagline
    price_raw = it.get("price")
    if price_raw is None and isinstance(it.get("priceTagline"), dict):
        price_raw = it["priceTagline"].get("text") or it["priceTagline"].get("accessibilityText")

    # productDetailsItems -> pricingPayload -> pricingRichText
    if price_raw is None and isinstance(it.get("productDetailsItems"), list):
        for ent in it["productDetailsItems"]:
            try:
                rt = (((ent or {}).get("payload") or {}).get("pricingPayload") or {}).get("pricingRichText") or {}
                price_raw = rt.get("accessibilityText") or rt.get("text")
                if price_raw:
                    break
            except Exception:
                pass
    return price_raw

def _get_image(it):
    img = it.get("imageUrl") or it.get("image")
    if isinstance(img, dict):
        img = img.get("url") or img.get("imageUrl")
    if not img and isinstance(it.get("images"), list) and it["images"]:
        img = it["images"][0].get("imageUrl")
    return img

def _collect_items(obj, out, current_section=None):
    """Recolector genérico (igual filosofía que Olé)."""
    if isinstance(obj, dict):
        # standardItemsPayload
        sip = (obj.get("payload") or {}).get("standardItemsPayload")
        if isinstance(sip, dict):
            section = _title_text(sip.get("title")) or current_section
            items = sip.get("catalogItems") or sip.get("items") or []
            if isinstance(items, dict):
                items = list(items.values())
            for it in items:
                if not isinstance(it, dict):
                    continue
                name = _title_text(it.get("title") or it.get("name"))
                price_raw = _extract_price_from_item(it)
                img = _get_image(it)

                is_sold_out = bool(it.get("isSoldOut", False))
                is_available = it.get("isAvailable")
                availability = (is_available is not False) and (not is_sold_out)

                prod_uuid = None
                pi = it.get("productInfo")
                if isinstance(pi, dict):
                    prod_uuid = pi.get("productUuid")
                if not prod_uuid:
                    prod_uuid = it.get("productUuid") or it.get("uuid")

                if name and (price_raw is not None):
                    pres, qty_base, unit_m = _parse_presentation(name, section)
                    price_num = _price_num(price_raw)
                    precio_str = _price_str(price_raw) or ""

                    out.append({
                        "nombre": name,
                        "precio": precio_str,
                        "precio_num": price_num,
                        "image_url": img,
                        "categoria": section or None,

                        "availability": bool(availability),
                        "captured_at": _now_iso(),
                        "category_raw": section or None,
                        "currency": "DOP",
                        "is_promo": False,
                        "is_sold_out": bool(is_sold_out),
                        "price": price_num,
                        "price_regular": None,

                        "presentation": pres,
                        "quantity_base": float(qty_base),
                        "unit_measure": unit_m,

                        "product_uuid": prod_uuid,
                        "sku_ext": prod_uuid,
                    })

        # getMenuItemV1 - item suelto
        d = obj.get("data")
        if isinstance(d, dict):
            name = _title_text(d.get("title") or d.get("name"))
            price_raw = d.get("price")
            if price_raw is None and isinstance(d.get("priceTagline"), dict):
                price_raw = d["priceTagline"].get("text") or d["priceTagline"].get("accessibilityText")
            # también desde productDetailsItems si aplica
            if price_raw is None and isinstance(d.get("productDetailsItems"), list):
                for ent in d["productDetailsItems"]:
                    try:
                        rt = (((ent or {}).get("payload") or {}).get("pricingPayload") or {}).get("pricingRichText") or {}
                        price_raw = rt.get("accessibilityText") or rt.get("text")
                        if price_raw:
                            break
                    except Exception:
                        pass

            img = _get_image(d)

            is_sold_out = bool(d.get("isSoldOut", False))
            is_available = d.get("isAvailable")
            availability = (is_available is not False) and (not is_sold_out)

            prod_uuid = d.get("productUuid") or d.get("uuid")

            if name and (price_raw is not None):
                pres, qty_base, unit_m = _parse_presentation(name, current_section)
                price_num = _price_num(price_raw)
                precio_str = _price_str(price_raw) or ""

                out.append({
                    "nombre": name,
                    "precio": precio_str,
                    "precio_num": price_num,
                    "image_url": img,
                    "categoria": current_section,

                    "availability": bool(availability),
                    "captured_at": _now_iso(),
                    "category_raw": current_section,
                    "currency": "DOP",
                    "is_promo": False,
                    "is_sold_out": bool(is_sold_out),
                    "price": price_num,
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
def obtener_productos_carrefour():
    print("🚀 Carrefour: inicio scraping completo")
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=['--no-sandbox', '--disable-dev-shm-usage', '--disable-blink-features=AutomationControlled']
        )
        ctx = browser.new_context(
            storage_state=COOKIES if os.path.exists(COOKIES) else None,
            viewport={'width': 1280, 'height': 900},
            user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36'
        )
        page = ctx.new_page()
        page.set_default_timeout(90000)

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

        # ---- helpers UI ----
        def _wait_idle(timeout=6000):
            try:
                page.wait_for_load_state("networkidle", timeout=timeout)
            except Exception:
                page.wait_for_timeout(500)

        def _wait_api_response(timeout=8000):
            try:
                page.wait_for_response(
                    lambda r: any(k in r.url for k in interesting)
                    and any(t in (r.headers.get("content-type") or "").lower()
                            for t in ("application/json","text/plain","javascript")),
                    timeout=timeout,
                )
                page.wait_for_timeout(300)
            except Exception:
                page.wait_for_timeout(500)

        clicked_see_all = set()
        def _click_all_see_all_once():
            labels = ["See all","Ver todo","Ver más","Ver mas","View all","Show all","Cargar más","Mostrar más","Load more"]
            selectors = []
            for t in labels:
                selectors += [
                    f"button:has-text('{t}')", f"a:has-text('{t}')",
                    f"[role='button']:has-text('{t}')", f"span:has-text('{t}')"
                ]
            elems = []
            for sel in selectors:
                try:
                    elems += page.query_selector_all(sel)
                except Exception:
                    pass

            total_clicked = 0
            for el in elems:
                try:
                    txt = _sp(el.inner_text() or "") or el.get_attribute("aria-label") or "see-all"
                    key = f"{txt}@{el.bounding_box() or ''}"
                    if key in clicked_see_all:
                        continue
                    if el.is_visible() and el.is_enabled():
                        el.scroll_into_view_if_needed()
                        page.wait_for_timeout(120)
                        el.click(force=True)
                        clicked_see_all.add(key)
                        total_clicked += 1
                        _wait_api_response()
                except Exception:
                    continue
            if total_clicked:
                print(f"🔎 Clicks 'See all' nuevos: {total_clicked}")

        def _deep_scroll(max_stable=10, max_total=200):
            prev_h = -1
            stable = 0
            steps = 0
            while stable < max_stable and steps < max_total:
                steps += 1
                page.evaluate("window.scrollBy(0, Math.floor(window.innerHeight*0.9))")
                page.wait_for_timeout(320)
                _click_all_see_all_once()
                h = page.evaluate("document.body.scrollHeight")
                if h == prev_h:
                    stable += 1
                else:
                    stable = 0
                    prev_h = h
            print("✅ Scroll terminado")

        # ---- abrir página ----
        page.goto(URL, timeout=120000, wait_until="domcontentloaded")
        page.wait_for_timeout(1200)
        _wait_idle()

        # -------- localizar menú lateral real (dentro de main) --------
        print("🗂️ Buscando navegación lateral…")

        def _gather_categories(cand):
            tmp, seen = [], set()
            btns = []
            for q in ("button","a[href]","[role='tab']","[role='button']"):
                try:
                    btns.extend(cand.query_selector_all(q))
                except Exception:
                    pass
            for b in btns:
                if _is_valid_category_el(b):
                    name = (b.inner_text() or "").strip()
                    if name not in seen:
                        seen.add(name)
                        tmp.append((b, name))
            return tmp

        nav = None
        categories = []
        container_selectors = [
            "[data-testid='store-desktop-loaded-coi']",
            "main [data-testid*='store-']",
            "main"
        ]
        nav_selectors = [
            "aside nav",
            "[data-testid='store-section-list'] nav",
            "nav[role='navigation']"
        ]

        found = False
        for cont_sel in container_selectors:
            try:
                cont = page.query_selector(cont_sel)
                if not cont:
                    continue
                for nav_sel in nav_selectors:
                    try:
                        cand = cont.query_selector(nav_sel)
                        if not cand:
                            continue
                        tmp = _gather_categories(cand)
                        if len(tmp) >= 5:
                            nav = cand
                            categories = tmp
                            found = True
                            break
                    except Exception:
                        continue
                if found:
                    break
            except Exception:
                continue

        # fallback suave
        if not categories:
            try:
                aside = page.query_selector("main aside") or page.query_selector("[data-testid='store-desktop-loaded-coi'] aside")
                if aside:
                    categories = _gather_categories(aside)
            except Exception:
                pass

        # dedupe final
        seen_names = set()
        categories = [(b, t) for (b, t) in categories if not (t in seen_names or seen_names.add(t))]

        if categories:
            print(f"✅ Categorías del lateral: {len(categories)}")
            print("   " + " · ".join(t for _, t in categories[:20]) + (" …" if len(categories) > 20 else ""))
        else:
            print("⚠️ No se detectaron categorías válidas; se hará scroll global.")

        # ---- recorrer categorías ----
        for i, (btn, title) in enumerate(categories, 1):
            try:
                btn.scroll_into_view_if_needed()
                page.wait_for_timeout(120)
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
                _wait_api_response()
                _wait_idle()
                _click_all_see_all_once()
                _deep_scroll()
                page.evaluate("window.scrollTo(0, 0)")
                page.wait_for_timeout(200)
                print(f"   · OK {i}/{len(categories)}: {title}")
            except Exception as e:
                print(f"   · ⚠️ {title}: {e}")

        # Scroll global final
        _click_all_see_all_once()
        _deep_scroll()

        # Metadatos de store
        store_uuid, store_slug_meta, currency = _extract_store_meta(blobs)
        store_slug = store_slug_meta or _store_slug_from_url(URL)

        tmp = []
        for b in blobs:
            hint = _cat_from_meta(b)
            _collect_items(b, tmp, current_section=hint)

        print(f"📊 Respuestas API capturadas: {len(blobs)}")
        browser.close()

    # dedup por (nombre, precio, image_url, categoria)
    vistos, out = set(), []
    for it in tmp:
        key = (it["nombre"].lower().strip(), it["precio"], it.get("image_url"), it.get("categoria"))
        if key in vistos:
            continue
        vistos.add(key)

        it["store_slug"] = store_slug
        it["store_uuid"] = store_uuid if isinstance(store_uuid, str) else None
        if currency:
            it["currency"] = currency
        out.append(it)

    print(f"✅ Carrefour: productos finales {len(out)}")
    return jsonify(out)

# Runner opcional
if __name__ == "__main__":
    from flask import Flask
    app = Flask(__name__)
    with app.app_context():
        resp = obtener_productos_carrefour()
        data = resp.get_json(force=True)
        print(f"✅ Carrefour XHR: {len(data)} productos")
        os.makedirs("resultados", exist_ok=True)
        with open("resultados/carrefour_realtime.json", "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        print("💾 Guardado en resultados/carrefour_realtime.json")
