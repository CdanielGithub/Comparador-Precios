from flask import jsonify
from playwright.sync_api import sync_playwright
import os, re, json
from datetime import datetime, timezone
from urllib.parse import urlparse

URL = "https://www.ubereats.com/store/carrefour-quisqueya/MvAdXjOoV4WJyKr7O8VIyQ"
COOKIES = "cookies_ubereats.json"

# ---------- helpers (existentes, NO tocar) ----------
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

def _title_text(t):
    if isinstance(t, dict):
        t = t.get("text") or t.get("title")
    return (t or "").strip()

def _maybe_json(resp):
    """Intenta parsear el body como JSON, aunque el content-type no lo diga."""
    try:
        ct = (resp.headers.get("content-type") or "").lower()
        if any(k in ct for k in ("json", "javascript", "text/plain")):
            txt = resp.text()
            if not txt:
                return None
            # limpia prefijos tipo )]}',
            i = txt.find("{")
            if i == -1:
                return None
            txt = txt[i:]
            return json.loads(txt)
    except Exception:
        pass
    return None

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
                price = it.get("price")
                if price is None and isinstance(it.get("priceTagline"), dict):
                    price = it["priceTagline"].get("text")
                img = it.get("imageUrl")
                if isinstance(img, dict):
                    img = img.get("url") or img.get("imageUrl")
                if not img and isinstance(it.get("images"), list) and it["images"]:
                    img = it["images"][0].get("imageUrl")
                if name and (price is not None):
                    out.append({
                        "nombre": name,
                        "precio": _price_str(price) or "",
                        "image_url": img,
                        "categoria": section or None
                    })

        # --- Variante productCatalogSectionPayload -> catalogSection ---
        pcs = ((obj.get("payload") or {}).get("productCatalogSectionPayload") or {}).get("catalogSection")
        if isinstance(pcs, dict):
            # puede traer un title propio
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
            price = d.get("price")
            if price is None and isinstance(d.get("priceTagline"), dict):
                price = d["priceTagline"].get("text")
            img = d.get("imageUrl")
            if not img and isinstance(d.get("images"), list) and d["images"]:
                img = d["images"][0].get("imageUrl")
            if name and (price is not None):
                out.append({
                    "nombre": name,
                    "precio": _price_str(price) or "",
                    "image_url": img,
                    "categoria": current_section
                })

        # Recurse
        for v in obj.values():
            _collect_items(v, out, current_section)

    elif isinstance(obj, list):
        for v in obj:
            _collect_items(v, out, current_section)

# ---------- NUEVOS helpers (post-proceso, no afectan captura) ----------
_DEC_SEP = re.compile(r"[.,]")

_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)

def _norm_name(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s

def _price_to_float(s: str | None) -> float | None:
    if not s:
        return None
    txt = s.replace("\u00a0", " ").strip()
    m = re.search(r"([0-9]+(?:[.,][0-9]{1,3})*)", txt)
    if not m:
        return None
    num = m.group(1)
    # si hay ambos separadores, asume '.' como decimal y ',' como miles
    if "." in num and "," in num:
        num = num.replace(",", "")
    else:
        # si solo hay coma, trátala como decimal
        num = num.replace(",", ".")
    try:
        return float(num)
    except Exception:
        return None

def _slug_from_url(url: str) -> str | None:
    try:
        p = urlparse(url)
        parts = [x for x in p.path.split("/") if x]
        # /store/<slug>/<storeUUIDorId>
        if len(parts) >= 2 and parts[0] == "store":
            return parts[1]
    except Exception:
        pass
    return None

def _extract_store_uuid(blobs) -> str | None:
    """Intenta encontrar el storeUUID en cualquier string del JSON (ctaUri, etc.)."""
    found = set()
    def walk(o):
        if isinstance(o, dict):
            for k,v in o.items():
                if isinstance(v, str):
                    for m in re.finditer(r"storeUUID=([0-9a-fA-F-]{36})", v):
                        found.add(m.group(1))
                elif isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    for b in blobs:
        walk(b)
    return next(iter(found), None)

def _build_meta_index(blobs):
    """
    Crea índices auxiliares para poder asociar (por nombre o uuid) flags como:
    productUuid, disponibilidad, sold out, y detectar posibles precios "compareAt".
    No modifica la extracción original.
    """
    meta_by_uuid = {}
    uuids_by_name = {}
    def walk(o):
        if isinstance(o, dict):
            sip = (o.get("payload") or {}).get("standardItemsPayload")
            if isinstance(sip, dict):
                for it in (sip.get("catalogItems") or []):
                    if not isinstance(it, dict):
                        continue
                    title = _title_text(it.get("title") or it.get("name"))
                    puuid = ((it.get("productInfo") or {}).get("productUuid")
                             or it.get("uuid") or it.get("id"))
                    is_av = it.get("isAvailable")
                    is_out = it.get("isSoldOut")
                    price_i = it.get("price")
                    # Optional: detect compareAtPriceV2 si existe
                    price_regular = None
                    cap = it.get("compareAtPriceV2")
                    if isinstance(cap, dict):
                        base = cap.get("base") or {}
                        low = base.get("low")
                        exp = cap.get("exponent", 0)
                        try:
                            if isinstance(low, (int, float)) and isinstance(exp, int):
                                price_regular = float(low) * (10 ** exp)
                        except Exception:
                            price_regular = None
                    meta_by_uuid[puuid] = {
                        "name": title,
                        "isAvailable": is_av,
                        "isSoldOut": is_out,
                        "price_cents": price_i,
                        "price_regular": price_regular,
                    }
                    if title:
                        key = _norm_name(title)
                        uuids_by_name.setdefault(key, []).append(puuid)
            # getMenuItemV1 data suelto
            d = o.get("data")
            if isinstance(d, dict):
                title = _title_text(d.get("title") or d.get("name"))
                puuid = ((d.get("productInfo") or {}).get("productUuid")
                         or d.get("uuid") or d.get("id"))
                is_av = d.get("isAvailable")
                is_out = d.get("isSoldOut")
                meta_by_uuid[puuid] = {
                    "name": title,
                    "isAvailable": is_av,
                    "isSoldOut": is_out,
                    "price_cents": d.get("price"),
                    "price_regular": None,
                }
                if title:
                    uuids_by_name.setdefault(_norm_name(title), []).append(puuid)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    for b in blobs:
        walk(b)
    return meta_by_uuid, uuids_by_name

# --- Normalizador de presentación / unidades ---
LB_TO_G = 453.59237
OZ_TO_G = 28.3495
KG_TO_G = 1000.0
L_TO_ML = 1000.0

def _to_float(num_str: str) -> float:
    num_str = num_str.strip().replace(",", ".")
    return float(num_str)

def _parse_presentation_from_name(name: str):
    """
    Devuelve (presentation:str|None, unit_measure:'g'|'ml'|'unit', quantity_base:float)
    Reglas cubiertas:
    - LB/LBS/LIBRA(S) SIN número => asume 1 lb
    - Unidades pegadas: 26.3OZ, 2L, 200G
    - Fracciones: 1/2 lb, 1.0/2.0 lb
    - Packs: X 12, 12/1, 6x330 ml (suma total)
    - Palabras: 'rollos', 'unidades', 'paquete' (cuando hay número)
    """
    if not name:
        return (None, "unit", 1.0)
    text = name.lower()
    text = re.sub(r"\s+", " ", text)

    # 1) Packs tipo 6x330 ml / 6 x 330ml
    m = re.search(r"(\d+)\s*[x×]\s*(\d+(?:[.,]\d+)?)\s*(ml|l|lt|lts|g|kg)\b", text, re.I)
    if m:
        cnt = int(m.group(1))
        per = _to_float(m.group(2))
        unit = m.group(3).lower()
        if unit in ("l", "lt", "lts"):
            total = cnt * per * L_TO_ML
            return (f"{cnt}x{per} l", "ml", float(total))
        if unit in ("ml",):
            total = cnt * per
            return (f"{cnt}x{per} ml", "ml", float(total))
        if unit in ("kg",):
            total = cnt * per * KG_TO_G
            return (f"{cnt}x{per} kg", "g", float(total))
        if unit in ("g",):
            total = cnt * per
            return (f"{cnt}x{per} g", "g", float(total))

    # 2) Fracciones con unidad: 1/2 lb, 1.0/2.0 lb, 3/4 kg, 1/2 l
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*/\s*(\d+(?:[.,]\d+)?)[ ]*(lb|lbs|libra(?:s)?|kg|l|lt)\.?\b", text, re.I)
    if m:
        a = _to_float(m.group(1))
        b = _to_float(m.group(2))
        unit = m.group(3).lower()
        frac = a / b if b != 0 else a
        if unit in ("lb", "lbs", "libra", "libras"):
            return (f"{a}/{b} lb", "g", float(frac * LB_TO_G))
        if unit in ("kg",):
            return (f"{a}/{b} kg", "g", float(frac * KG_TO_G))
        if unit in ("l", "lt"):
            return (f"{a}/{b} l", "ml", float(frac * L_TO_ML))

    # 3) Simple cantidad + unidad (peso/volumen)
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(oz|onzas?)\b\.?", text, re.I)
    if m:
        qty = _to_float(m.group(1))
        return (f"{qty} oz", "g", float(qty * OZ_TO_G))

    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(lb|lbs|libra(?:s)?)\.?\b", text, re.I)
    if m:
        qty = _to_float(m.group(1))
        return (f"{qty} lb", "g", float(qty * LB_TO_G))

    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(kg)\b\.?", text, re.I)
    if m:
        qty = _to_float(m.group(1))
        return (f"{qty} kg", "g", float(qty * KG_TO_G))

    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(g|gr|gramos?)\b\.?", text, re.I)
    if m:
        qty = _to_float(m.group(1))
        return (f"{qty} g", "g", float(qty))

    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(l|lt|lts)\b\.?", text, re.I)
    if m:
        qty = _to_float(m.group(1))
        return (f"{qty} l", "ml", float(qty * L_TO_ML))

    m = re.search(r"(\d+(?:[.,]\d+)?)\s*ml\b\.?", text, re.I)
    if m:
        qty = _to_float(m.group(1))
        return (f"{qty} ml", "ml", float(qty))

    # 4) Pack sin unidad: "X 12", "12/1", "12 uds"
    m = re.search(r"[x×]\s*(\d+)\b", text, re.I)
    if m:
        qty = int(m.group(1))
        return (f"{qty} unidades", "unit", float(qty))

    m = re.search(r"\b(\d+)\s*/\s*1\b", text, re.I)
    if m:
        qty = int(m.group(1))
        return (f"{qty} unidades", "unit", float(qty))

    m = re.search(r"\b(\d+)\s*(?:uds?|ud|unidades?)\b", text, re.I)
    if m:
        qty = int(m.group(1))
        return (f"{qty} unidades", "unit", float(qty))

    m = re.search(r"\b(\d+)\s*rollos?\b", text, re.I)
    if m:
        qty = int(m.group(1))
        return (f"{qty} rollos", "unit", float(qty))

    # 5) Unidad sin número: LB/LBS/LIBRA(S) → asumir 1 lb
    if re.search(r"\b(lb|lbs|libra(?:s)?)\.?\b", text, re.I):
        return ("1 lb", "g", float(LB_TO_G))

    # 6) Si no hay nada, default 1 unidad
    return (None, "unit", 1.0)

# ---------- main ----------
def obtener_productos_carrefour():
    productos = []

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

        # Bucle de scroll hasta que no lleguen XHR nuevas (estabiliza)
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
            if stable_ticks >= 6:  # 6*400ms ≈ 2.4s sin XHR nuevas
                break

        # Construye productos (captura original)
        tmp = []
        for b in blobs:
            _collect_items(b, tmp)

        browser.close()

    # dedup (nombre, precio, image_url)
    vistos, out = set(), []
    for it in tmp:
        key = (it["nombre"], it["precio"], it.get("image_url"))
        if key not in vistos:
            vistos.add(key)
            out.append(it)

    # ---------- Post-proceso (normalización) ----------
    store_slug = _slug_from_url(URL)
    store_uuid = _extract_store_uuid(blobs) or None
    meta_by_uuid, uuids_by_name = _build_meta_index(blobs)
    now_iso = datetime.now(timezone.utc).isoformat()

    enriched = []
    for it in out:
        name = it["nombre"]
        price_str = it["precio"]
        img = it.get("image_url")
        cat = it.get("categoria")
        price = _price_to_float(price_str)

        # presentation / unit_measure / quantity_base desde el nombre
        presentation, unit_measure, quantity_base = _parse_presentation_from_name(name)

        # Intento de enlazar con productUuid por nombre (no cambiamos la captura)
        puuid = None
        candidates = uuids_by_name.get(_norm_name(name)) or []
        if len(candidates) == 1:
            puuid = candidates[0]

        meta = meta_by_uuid.get(puuid, {}) if puuid else {}
        is_av = meta.get("isAvailable")
        is_out = meta.get("isSoldOut")
        price_regular = meta.get("price_regular")
        is_promo = False
        if price is not None and isinstance(price_regular, (int, float)) and price_regular > 0:
            is_promo = price_regular > price

        enriched.append({
            "availability": True if is_av is True else (False if is_av is False else True),
            "captured_at": now_iso,
            "categoria": cat or "Sin categoría",
            "category_raw": cat or "Sin categoría",
            "currency": "DOP",
            "image_url": img,
            "is_promo": bool(is_promo),
            "is_sold_out": bool(is_out) if isinstance(is_out, bool) else False,
            "nombre": name,
            "precio": price_str,
            "presentation": presentation,
            "price": price,
            "price_regular": price_regular if isinstance(price_regular, (int, float)) else None,
            "product_uuid": puuid,
            "quantity_base": float(quantity_base) if quantity_base is not None else None,
            "sku_ext": puuid,  # espejo de product_uuid por compatibilidad
            "store_slug": store_slug,
            "store_uuid": store_uuid,
            "unit_measure": unit_measure
        })

    return jsonify(enriched)

# Runner opcional
if __name__ == "__main__":
    from flask import Flask
    app = Flask(__name__)
    with app.app_context():
        resp = obtener_productos_carrefour()
        data = resp.get_json(force=True)
        print(f"✅ Carrefour XHR: {len(data)} productos")
        import json
        os.makedirs("resultados", exist_ok=True)
        with open("resultados/carrefour_realtime.json", "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        print("💾 Guardado en resultados/carrefour_realtime.json")
