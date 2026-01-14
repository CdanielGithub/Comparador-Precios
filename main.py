# main.py - Versión Optimizada y Depurada
'''
from flask import Flask, jsonify, request
from flask_cors import CORS
import os, re, pyodbc
from time import time
from collections import defaultdict
from threading import Thread
from datetime import datetime, timezone
from dotenv import load_dotenv
import json
import requests  # <— si no lo tienes
OLLAMA_URL   = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "llama3.2:3b")

# ---- Cargar .env
load_dotenv()

# ---- Compresión HTTP (respuestas /comparar más ligeras)
try:
    from flask_compress import Compress
    HAS_COMPRESS = True
except Exception:
    HAS_COMPRESS = False

# ---- Repo SQL Server
from db.db_repo import DBRepo, compute_keys, presentacion_a_base
repo = DBRepo()

# ---- Scrapers runtime (se mantienen solo para la ingesta)
from scraping.realtime_sirena_scraper import obtener_productos_sirena as sirena_rt
from scraping.realtime_ole_scraper import obtener_productos_ole as ole_rt
from scraping.realtime_carrefour_scraper import obtener_productos_carrefour as carrefour_rt
from scraping.realtime_plaza_lama import obtener_productos_plazalama as plazalama_rt
from playwright.sync_api import sync_playwright

TIENDAS = ["Sirena", "Olé", "Carrefour", "Plaza Lama"]
BASE_UE = "https://www.ubereats.com"
STORE_URLS = {
    "Sirena": "https://www.ubereats.com/store/supermercados-sirena-winston-churchill/0b7e4af8-6019-4a2d-94cf-914602771a53",
    "Olé": "https://www.ubereats.com/do-en/store/hipermercados-ole-27-de-febrero/J0FwjFWQVMaL5tsuNyPZFA",
    "Carrefour": "https://www.ubereats.com/store/carrefour-quisqueya/MvAdXjOoV4WJyKr7O8VIyQ",
    "Plaza Lama": "https://www.ubereats.com/do-en/store/plaza-lama-27-de-febrero/m69OjGP4SjyGYIMPfqyhcg",
}

app = Flask(__name__)
CORS(app)
if HAS_COMPRESS:
    Compress(app)

# Fuente por defecto ahora es SIEMPRE 'db'
DEFAULT_SOURCE = "db"

# ============ CACHE EN MEMORIA OPTIMIZADO ============
_CACHE = {}   # { key: {ts, ttl, data, type} }

def _cache_get_smart(key):
    """Cache inteligente con TTL diferenciado y stale serving"""
    it = _CACHE.get(key)
    if not it:
        return None
    
    elapsed = time() - it["ts"]
    if elapsed > it["ttl"]:
        if elapsed < it["ttl"] + 60 and len(_CACHE) > 100:
            return it["data"]
        _CACHE.pop(key, None)
        return None
    return it["data"]

def _cache_set_smart(key, data, query_type="default"):
    """TTL dinámico según el tipo de consulta"""
    ttl_map = {
        "search_empty": 60,
        "search_common": 300,
        "search_specific": 180,
        "comparison": 240,
        "canasta": 120,
        "productos": 300,
        "exact": 300,
        "default": 300
    }
    ttl = ttl_map.get(query_type, 300)
    _CACHE[key] = {"ts": time(), "ttl": ttl, "data": data, "type": query_type}

def _cache_get(key):
    return _cache_get_smart(key)

def _cache_set(key, data, ttl=300):
    _cache_set_smart(key, data, "default")

def _cleanup_cache():
    """Limpia cache periódicamente para evitar memory leaks"""
    if len(_CACHE) > 1000:
        sorted_items = sorted(_CACHE.items(), key=lambda x: x[1]["ts"])
        to_remove = len(sorted_items) // 5
        for key, _ in sorted_items[:to_remove]:
            _CACHE.pop(key, None)
        print(f"🧹 Cache limpiado: {to_remove} entries removidos")

# ===== Helpers de precio/nombre/presentación =====
def parse_precio(texto):
    if not texto: return None
    texto = texto.replace("\u00a0", " ")
    m = re.search(r"(?:DOP|RD\$)\s*([\d.,]+)", texto, re.I)
    if not m: return None
    return float(m.group(1).replace(",", ""))

def limpiar_nombre(n):
    if not n: return ""
    n = re.sub(r"\s+", " ", n).strip()
    n = re.sub(r"DOP.*$", "", n, flags=re.I).strip()
    n = re.sub(r"RD\$.*$", "", n, flags=re.I).strip()
    return n

_UNIT_MAP = {
    "kg":"kg","kgs":"kg","kilo":"kg","kilos":"kg","kilogramo":"kg","kilogramos":"kg",
    "g":"g","gr":"g","gramo":"g","gramos":"g",
    "lb":"lb","lbs":"lb","libra":"lb","libras":"lb",
    "l":"l","lt":"l","litro":"l","litros":"l","lts":"l",
    "ml":"ml","oz":"oz","onza":"oz","onzas":"oz",
    "u":"u","ud":"u","uds":"u","unid":"u","unids":"u","unidad":"u","unidades":"u",
}
def _norm_unit(u): return _UNIT_MAP.get((u or "").lower())
def parse_presentacion(n):
    if not n: return None
    s = n.lower()
    m = re.search(r"\b(\d+)\s*[x×]\s*([\d.,]+)\s*(kg|kgs|kilo?s?|kilogramos?|g|gr|gramos?|lb|lbs|libras?|l|lt|litros?|ml|oz|onzas?|u|ud|uds|unid(?:ades)?|unidad(?:es)?)\b", s, re.I)
    if m:
        cant, val, unit = m.group(1), m.group(2).replace(",", "."), _norm_unit(m.group(3))
        if unit: return f"{cant} x {val} {unit}"
    m = re.search(r"\b([\d.,]+)\s*(kg|kgs|kilo?s?|kilogramos?|g|gr|gramos?|lb|lbs|libras?|l|lt|litros?|ml|oz|onzas?|u|ud|uds|unid(?:ades)?|unidad(?:es)?)\b", s, re.I)
    if m:
        val, unit = m.group(1).replace(",", "."), _norm_unit(m.group(2))
        if unit: return f"{val} {unit}"
    return None

# ===== (Utilidades UberEats usadas por scrapers) =====
def _abs(u):
    if not u: return None
    if u.startswith("//"): return "https:" + u
    if u.startswith("/"):  return BASE_UE + u
    return u

def _price_str(v):
    if v is None: return None
    if isinstance(v,(int,float)):
        if isinstance(v,int) and v>=1000: return f"DOP {v/100:.2f}"
        return f"DOP {float(v):.2f}"
    s = str(v).replace("\u00a0"," ").strip()
    if re.fullmatch(r"[\d\.,]+", s): return f"DOP {s}"
    return s if re.search(r"\bDOP\b|\bRD\$", s, re.I) else f"DOP {s}"

def _walk_sections(obj, section_title=None):
    out=[]
    if isinstance(obj, dict):
        std = obj.get("standardItemsPayload") or obj.get("standardItems") or {}
        title_obj = std.get("title") or obj.get("title")
        title = (title_obj.get("text") if isinstance(title_obj, dict) else (title_obj or "")) or section_title
        items = std.get("catalogItems") or std.get("items") or obj.get("items") or []
        if isinstance(items, dict): items = list(items.values())
        for it in items:
            if not isinstance(it, dict): continue
            name  = (it.get("title") or it.get("name") or it.get("itemName") or "").strip()
            price = _price_str(it.get("price") or it.get("priceTagline") or it.get("displayPrice"))
            img   = _abs(it.get("imageUrl") or it.get("imageUrlPrimary") or it.get("image"))
            uid   = it.get("uuid") or it.get("itemUuid") or it.get("id")
            if name and price:
                out.append({"nombre":name,"precio":price,"image_url":img,"categoria":title,"product_url":None if not uid else None})
        for v in obj.values(): out += _walk_sections(v, section_title=title or section_title)
    elif isinstance(obj, list):
        for v in obj: out += _walk_sections(v, section_title=section_title)
    return out

def get_exact_from_store(tienda):
    key=f"exact::{tienda}"; cached=_cache_get_smart(key)
    if cached is not None: return cached
    url = STORE_URLS.get(tienda);  exact=[]
    if not url: return exact
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = (browser.new_context(storage_state="cookies_ubereats.json")
               if os.path.exists("cookies_ubereats.json") else browser.new_context())
        page = ctx.new_page()
        captured=[]
        def on_resp(resp):
            u=resp.url
            if any(k in u for k in ("getCatalogPresentation","getCatalogPresentationV2","/getStore","/getStoreV1","/menu")):
                try:
                    if "application/json" in (resp.headers.get("content-type") or ""):
                        captured.append(resp.json())
                except Exception: pass
        page.on("response", on_resp)
        page.goto(url, timeout=120000, wait_until="domcontentloaded")
        page.wait_for_load_state("networkidle"); page.wait_for_timeout(1200)
        for blob in captured: exact.extend(_walk_sections(blob))
        browser.close()
    for it in exact:
        if not it.get("product_url"): it["product_url"]=None
    seen=set(); out=[]
    for it in exact:
        k=(it["nombre"], it["precio"], it.get("product_url"))
        if k not in seen: seen.add(k); out.append(it)
    _cache_set_smart(key,out,"exact"); return out

def enriquecer_por_tienda(tienda, items):
    try:
        exact = get_exact_from_store(tienda)
        idx={}
        for e in exact:
            k=(limpiar_nombre(e["nombre"]).lower(), parse_precio(e["precio"]))
            if k not in idx: idx[k]=e
        enriched=[]
        for it in items:
            nombre=(it.get("nombre") or it.get("nombre_raw") or "")
            precio_src=(it.get("precio") or it.get("precio_raw") or "")
            key=(limpiar_nombre(nombre).lower(), parse_precio(precio_src))
            extra=idx.get(key)
            if extra:
                it.setdefault("product_url", extra.get("product_url"))
                it.setdefault("url", extra.get("product_url"))
                it.setdefault("image_url", extra.get("image_url"))
                it.setdefault("categoria", extra.get("categoria"))
            enriched.append(it)
        return enriched
    except Exception:
        return items

def _stable_store_id(item):  return item.get("store_uuid") or item.get("store_slug") or item.get("tienda")
def _stable_product_id(item):return item.get("product_uuid") or item.get("sku_ext") or item.get("nombre") or item.get("nombre_raw")
def _dedup_por_id(items):
    best={}
    for x in items:
        sid=_stable_store_id(x); pid=_stable_product_id(x)
        key=("id",sid,pid) if (sid and pid) else ("fallback",x.get("tienda"),x.get("nombre"),x.get("precio_num"))
        prev=best.get(key)
        prevp = prev["precio_num"] if prev and prev.get("precio_num") is not None else float("inf")
        curp  = x["precio_num"] if x.get("precio_num") is not None else float("inf")
        if (prev is None) or (curp < prevp): best[key]=x
    return list(best.values())

def normalizar_item(tienda, item):
    nombre_raw=(item.get("nombre") or "").strip()
    precio_raw=(item.get("precio") or "").strip()
    product_url=item.get("product_url") or item.get("url") or None
    image_url=item.get("image_url") or None
    categoria=item.get("categoria") or None
    store_id=_stable_store_id(item)
    product_id=_stable_product_id(item)
    nombre_norm=limpiar_nombre(nombre_raw)
    out={
        "tienda":tienda,"nombre_raw":nombre_raw,"precio_raw":precio_raw,
        "nombre":nombre_norm,"presentacion":parse_presentacion(nombre_norm),
        "precio_num":parse_precio(precio_raw),"moneda":"DOP","url":product_url,
        "image_url":image_url,"categoria":categoria,"store_id":store_id,"product_id":product_id,
        "dedup_key": f"{store_id}::{product_id}" if store_id and product_id else None,
    }
    for k in ("store_slug","store_uuid","product_uuid","sku_ext","presentation","quantity_base","unit_measure","availability","is_sold_out","is_promo","price_regular","currency"):
        if k in item: out[k]=item.get(k)
    return out

def _fetch_tienda(fn, tienda):
    try:
        resp=fn(); data=resp.get_json(force=True)
        data=enriquecer_por_tienda(tienda,data)
        data=[normalizar_item(tienda,x) for x in data if x]
        data=_dedup_por_id(data)
        return data, None
    except Exception as e:
        return [], str(e)

def fetch_todas():
    todos, errores=[], {}
    for nombre, fn in [("Sirena",sirena_rt),("Olé",ole_rt),("Carrefour",carrefour_rt),("Plaza Lama",plazalama_rt)]:
        key=f"productos::{nombre}"
        data=_cache_get_smart(key)
        if data is None:
            try:
                resp=fn(); items=resp.get_json(force=True)
                items=enriquecer_por_tienda(nombre, items)
                data=[normalizar_item(nombre,x) for x in items if x]
                data=_dedup_por_id(data); _cache_set_smart(key,data,"productos")
            except Exception as e:
                data, errores[nombre]=[], str(e)
        todos += data
    return todos, errores

# ====================== OLLAMA / CHAT (solo esta sección cambia) ======================
def _call_ollama_chat(messages, model=None, timeout=60):
    """Llama al endpoint local de Ollama (/api/chat) y devuelve el texto."""
    model = model or OLLAMA_MODEL
    payload = {"model": model, "messages": messages, "stream": False}
    r = requests.post(f"{OLLAMA_URL}/api/chat", json=payload, timeout=timeout)
    r.raise_for_status()
    data = r.json()
    return (data.get("message") or {}).get("content", "")

def _search_db_snippets(q, n=6):
    """Snippets breves de precios para dar contexto al chat."""
    # usamos una query limpia para los snippets también
    q_clean, _, _ = _extract_query_bits(q)
    base = q_clean or q
    grupos, _, _ = comparar_db_fast_optimized(base, n, "price_asc", "Olé,Carrefour,Plaza Lama,Sirena")
    lines=[]
    for g in grupos:
        m = g.get("mejor") or {}
        p = m.get("precio_num")
        if p is not None:
            lines.append(f"- {g.get('producto')} ({g.get('presentacion') or '-'}) • {m.get('tienda')}: DOP {p:.2f}")
    return "\n".join(lines)

# Palabras que no aportan a la búsqueda en BD
_CHAT_STOPWORDS = set((
    # interrogativos / conectores
    "hola","buenos","buenas","dias","días","tardes","noches","por","favor","porfa","gracias","de","del","la","el","los","las","un","una","en","para","con","al",
    "que","qué","cual","cuál","cuales","cuáles","quien","quién","donde","dónde","como","cómo","cuando","cuándo","porque","porqué","o","y","si","es","esta","está","esta","este","este","estos","estas",
    # intención de precio/comparación
    "precio","precios","coste","costo","cuesta","vale","barato","barata","baratos","baratas","mejor","mejores","oferta","ofertas","comparar","comparación","comparacion",
    "presentacion","presentación","supermercado","supermercados","tienda","tiendas",
    # verbos genéricos
    "quiero","necesito","busco","buscar","podrias","podrías","ayuda","ayudar","dame","indica","muéstrame","muestrame"
))

_SIZE_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(libras?|lbs?|lb|kilos?|kilogramos?|kg|gramos?|gr|g|litros?|lts?|lt|l|mililitros?|ml|onzas?|oz|fl\s*oz|unidades?|unidad|ud|u)\b",
    re.IGNORECASE
)

def _extract_query_bits(text: str):
    """
    Del mensaje extrae:
      - query limpia para la BD (sin ruido, sin tamaño)
      - (valor, unidad) si el tamaño está presente
    """
    if not text:
        return "", None, None
    s = re.sub(r"\s+", " ", str(text).lower()).strip()

    # capturar tamaño y removerlo del string para no contaminar la query
    size_val, size_unit = None, None
    def _norm_unit(u):
        u = u.lower().replace(" ", "")
        return _UNIT_MAP.get(u, u)
    m = _SIZE_RE.search(s)
    if m:
        raw_val = m.group(1).replace(",", ".")
        try:
            size_val = int(float(raw_val))
        except Exception:
            size_val = None
        size_unit = _norm_unit(m.group(2) or "")
        s = (s[:m.start()] + " " + s[m.end():]).strip()

    # tokenizar y filtrar stopwords / ruido
    toks = [t for t in re.split(r"[^a-záéíóúüñ0-9]+", s) if t]
    toks = [t for t in toks if t not in _CHAT_STOPWORDS]

    # si quedaron tokens, esa es la query; si no, devolvemos original sin tamaño
    query = " ".join(toks).strip()
    return query, size_val, size_unit

def _filter_by_size(grupos, size_val, size_unit):
    if not (size_val and size_unit):
        return grupos
    want_num = str(size_val)
    want_unit = size_unit.lower()
    def ok(g):
        pres = (g.get("presentacion") or g.get("producto") or "").lower()
        return (want_num in pres) and (want_unit in pres)
    filtered = [g for g in grupos if ok(g)]
    return filtered or grupos  # si vacío, mantén original para no perder resultados

def _format_money(v):
    try:
        return f"DOP {float(v):.2f}"
    except Exception:
        return f"DOP {v}"

def _best_items_from_grupos(grupos, topn=3):
    items = []
    for g in grupos:
        mj = g.get("mejor")
        if not mj or mj.get("precio_num") is None:
            continue
        items.append({
            "tienda": mj.get("tienda"),
            "precio_num": float(mj["precio_num"]),
            "precio": _format_money(mj["precio_num"]),
            "presentacion": g.get("presentacion"),
            "producto": g.get("producto"),
        })
    items.sort(key=lambda x: x["precio_num"])
    return items[:topn]

def _first_db_hit(queries, stores_csv):
    """Prueba múltiples queries contra la BD y devuelve el primer set con datos."""
    for q_try in [q for q in queries if q]:
        grupos, errores, meta = comparar_db_fast_optimized(q_try, limit=40, sort="price_asc", stores_csv=stores_csv)
        if any(g.get("mejor") and g["mejor"].get("precio_num") is not None for g in grupos):
            return grupos, errores, meta, q_try
    return [], {}, {}, None

@app.route("/chat", methods=["POST"])
def chat():
    body = request.get_json(silent=True) or {}
    user_msg = (body.get("message") or "").strip()
    if not user_msg:
        return jsonify({"ok": False, "error": "mensaje vacío"}), 400

    history = body.get("history") or []   # [{"role":"user|assistant","content":"..."}]
    model   = (body.get("model") or OLLAMA_MODEL)
    stores_csv = body.get("stores") or "Olé,Carrefour,Plaza Lama,Sirena"

    # Detectar intención de precio/comparación
    is_pricey = bool(re.search(r"(precio|barat|compar|tienda|supermercad|canasta|cu[aá]nt|d[oó]nde)", user_msg, re.I))

    if is_pricey:
        # 1) Limpiar mensaje → query de BD + (tamaño)
        q_clean, size_val, size_unit = _extract_query_bits(user_msg)
        toks = q_clean.split()

        # 2) Construir intentos ordenados (de más específico a más general)
        tries = []
        if q_clean:
            tries.append(q_clean)                      # p.ej. "arroz campo"
        if len(toks) >= 2:
            tries.append(" ".join(toks[:2]))          # primeras 2 palabras
            tries.append(" ".join(toks[-2:]))         # últimas 2 palabras
        tries += toks                                 # palabras sueltas (marca o categoría)

        # eliminar duplicados preservando orden
        seen=set(); queries=[x for x in tries if not (x in seen or seen.add(x))]

        # 3) Primer hit en BD
        grupos, errores, meta, used_q = _first_db_hit(queries, stores_csv)

        # 4) Filtrar por tamaño si aplica
        grupos = _filter_by_size(grupos, size_val, size_unit)

        # 5) Preparar respuesta determinística
        top = _best_items_from_grupos(grupos, topn=3)
        if top:
            mejor = top[0]
            size_txt = f" ({size_val} {size_unit})" if size_val and size_unit else ""
            alt_txt = ""
            if len(top) > 1:
                otros = [f"{it['tienda']} {it['precio']} ({it.get('presentacion') or '—'})" for it in top[1:]]
                alt_txt = "\n• Otras opciones: " + " | ".join(otros)

            reply = (
                f"Mejor precio para **{(mejor.get('producto') or used_q or '').title()}**{size_txt}:\n"
                f"• {mejor['tienda']}: {mejor['precio']} ({mejor.get('presentacion') or '—'})\n"
                f"{alt_txt}\n"
                f"_Moneda: peso dominicano (DOP)._"
            )
            return jsonify({"ok": True, "reply": reply, "from": "db", "meta": {"elapsed_ms": (meta or {}).get("elapsed_ms"), "query": used_q}})

        # Sin coincidencias: guía concreta
        tips = []
        if size_val and size_unit:
            tips.append(f"prueba sin el tamaño ({size_val} {size_unit}) o con otra unidad equivalente")
        tips.append("escribe el nombre exacto del producto o marca (ej: 'arroz campo')")
        return jsonify({"ok": True, "reply": "No encontré coincidencias en la base de datos. " + " · ".join(tips) + ".", "from": "db", "errores": errores})

    # Charla general → Ollama (inyectando contexto de BD como ayuda, no determinista)
    messages = [{
        "role": "system",
        "content": (
            "Eres el asistente del Comparador de Precios. Responde breve y útil. "
            "Moneda: peso dominicano (DOP). Si ves datos de contexto, apóyate en ellos."
        ),
    }]
    for m in history[-10:]:
        if isinstance(m, dict) and "role" in m and "content" in m:
            messages.append({"role": m["role"], "content": str(m["content"])})
    try:
        ctx = _search_db_snippets(user_msg, n=6)
        if ctx:
            messages.append({"role": "system", "content": f"Contexto (precios recientes):\n{ctx}"})
    except Exception:
        pass
    messages.append({"role": "user", "content": user_msg})

    try:
        answer = _call_ollama_chat(messages, model=model)
        return jsonify({"ok": True, "reply": answer, "model": model, "from": "ollama"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
# ==================== FIN OLLAMA / CHAT ====================

# ---------- DB FAST PATH OPTIMIZADO (SP) + micro-cache ----------
def comparar_db_fast_optimized(q: str, limit: int, sort: str, stores_csv: str):
    """
    Versión optimizada con mejor cache y timeout handling
    """
    q_normalized = (q or "").strip().lower()
    
    cache_key = f"sp::{hash(q_normalized)}|{limit}|{sort}|{hash(stores_csv)}"
    
    cached = _cache_get_smart(cache_key)
    if cached is not None:
        return cached["grupos"], cached["errores"], cached["meta"]

    grupos, errores = [], {}
    
    try:
        rows, meta = repo.exec_sp_comparar(
            q_normalized or "", 
            int(limit or 0), 
            (sort or "price_asc").lower(), 
            stores_csv
        )
        
        grupos = []
        for d in rows:
            grupos.append({
                "producto": d.get("producto"),
                "presentacion": d.get("presentacion"),
                "mejor": {
                    "tienda": d.get("mejor_tienda"),
                    "precio_num": float(d["mejor_precio_num"]) if d.get("mejor_precio_num") is not None else None,
                    "precio_raw": d.get("mejor_precio_raw"),
                    "nombre": d.get("producto"),
                    "categoria": d.get("mejor_categoria"),
                    "image_url": d.get("mejor_image_url"),
                },
                "opciones": {}
            })
        
        if not q_normalized:
            query_type = "search_empty"
        elif len(q_normalized) < 5:
            query_type = "search_common"
        else:
            query_type = "search_specific"
        
        payload = {"grupos": grupos, "errores": errores, "meta": meta}
        _cache_set_smart(cache_key, payload, query_type)
        
        return grupos, errores, meta
        
    except Exception as e:
        for key in _CACHE:
            if key.startswith(f"sp::{hash(q_normalized)}"):
                stale_data = _CACHE[key]["data"]
                print(f"⚠️ DB error, usando cache stale: {e}")
                return stale_data["grupos"], {"db_error": str(e)}, stale_data.get("meta", {})
        
        print(f"❌ Error en consulta DB: {e}")
        return [], {"db_error": str(e)}, {"error": True, "message": "Base de datos no disponible"}

def comparar_db_fast(q: str, limit: int, sort: str, stores_csv: str):
    return comparar_db_fast_optimized(q, limit, sort, stores_csv)

# ============ ENDPOINTS ============
@app.route("/")
def index():
    return jsonify({
        "mensaje":"🛒 API Comparador Optimizada (DB Only)",
        "endpoints":{
            "buscar":"/buscar?q=leche",
            "comparar":"/comparar?q=arroz",
            "canasta(POST)":"POST /canasta  body=[{q,cantidad}]",
            "health":"/health",
            "metrics":"/metrics"
        },
        "version": "2.0-db-only"
    })

@app.route("/health")
def health(): 
    return jsonify({
        "ok": True, 
        "cache_entries": len(_CACHE),
        "source": "database"
    })

@app.route("/metrics")
def metrics():
    """Endpoint para monitorear rendimiento"""
    cache_stats = {
        "total_entries": len(_CACHE),
        "cache_types": {},
        "oldest_entry": None,
        "memory_usage_mb": len(str(_CACHE)) / (1024 * 1024)
    }
    
    if _CACHE:
        for entry in _CACHE.values():
            cache_type = entry.get("type", "unknown")
            cache_stats["cache_types"][cache_type] = cache_stats["cache_types"].get(cache_type, 0) + 1
        
        oldest = min(_CACHE.values(), key=lambda x: x["ts"])
        cache_stats["oldest_entry"] = time() - oldest["ts"]
    
    return jsonify({
        "status": "healthy",
        "cache": cache_stats,
        "uptime_seconds": time() - app.start_time if hasattr(app, 'start_time') else 0,
        "default_source": "database"
    })

@app.route("/buscar")
def buscar():
    q = request.args.get("q") or ""
    limit = min(int(request.args.get("limit", "20") or 20), 100)
    sort = (request.args.get("sort") or "price_asc").lower()
    stores_csv = request.args.get("stores", "Olé,Carrefour,Plaza Lama,Sirena")
    
    grupos, errores, meta = comparar_db_fast_optimized(q, limit, sort, stores_csv)
    
    resultados = []
    for grupo in grupos:
        if grupo["mejor"]:
            mejor = grupo["mejor"]
            resultados.append({
                "tienda": mejor["tienda"],
                "nombre": mejor["nombre"],
                "precio_raw": mejor["precio_raw"],
                "precio_num": mejor["precio_num"],
                "presentacion": grupo["presentacion"],
                "moneda": "DOP",
                "url": mejor.get("url"),
                "image_url": mejor.get("image_url"),
                "categoria": mejor.get("categoria"),
            })
    
    return jsonify({
        "query": q or None,
        "limit": limit,
        "sort": sort,
        "resultados": resultados,
        "errores": errores,
        "total_found": len(resultados),
        "meta": meta
    })

@app.route("/comparar")
def comparar():
    q = (request.args.get("q") or "").strip().lower()
    limit = min(int(request.args.get("limit", "20") or 20), 100)
    offset = int(request.args.get("offset", "0") or 0)
    sort = (request.args.get("sort") or "price_asc").lower()
    stores_csv = request.args.get("stores", "Olé,Carrefour,Plaza Lama,Sirena")

    grupos, errores, meta = comparar_db_fast_optimized(q, limit + offset, sort, stores_csv)
    
    if offset > 0:
        grupos = grupos[offset:offset + limit]
    else:
        grupos = grupos[:limit]
    
    meta.update({
        "limit": limit,
        "offset": offset,
        "has_more": len(grupos) == limit,
        "source": "database"
    })
    
    return jsonify({
        "query": q or None,
        "limit": limit,
        "offset": offset,
        "sort": sort,
        "grupos": grupos,
        "errores": errores,
        "meta": meta
    })

#De aquí-------------------------------------------------------------------------
@app.route("/canasta", methods=["POST"])
def canasta():
    body = request.get_json(silent=True) or []
    # Soportar {q} o {nombre}; cantidad por default = 1
    pedidos = [{
        "q": (x.get("q") or x.get("nombre") or "").strip(),
        "cantidad": max(int(x.get("cantidad") or 1), 1)
    } for x in body if x]

    tiendas = TIENDAS  # ["Sirena", "Olé", "Carrefour", "Plaza Lama"]
    totales = {t: {"total": 0.0, "faltantes": 0, "detalle": []} for t in tiendas}
    errores = {}

    def _fallback_token(q: str) -> str:
        toks = [w for w in re.split(r"\s+", (q or "").lower()) if w]
        return toks[0] if toks else q

    for ped in pedidos:
        q_raw = ped["q"]
        q_norm = (q_raw or "").lower()
        qty = ped["cantidad"]

        for tienda in tiendas:
            # 1) intento con el texto completo
            grupos, _, _ = comparar_db_fast_optimized(q_norm, 3, "price_asc", tienda)

            # 2) fallback con primer token si no hubo match
            if not grupos:
                anchor = _fallback_token(q_norm)
                if anchor and anchor != q_norm:
                    grupos, _, _ = comparar_db_fast_optimized(anchor, 3, "price_asc", tienda)

            if grupos and grupos[0].get("mejor") and grupos[0]["mejor"].get("precio_num") is not None:
                g = grupos[0]
                m = g["mejor"]
                unit = float(m["precio_num"])
                sub = unit * qty
                totales[tienda]["total"] += sub
                totales[tienda]["detalle"].append({
                    "q": q_raw,
                    "cantidad": qty,
                    "precio_unit": unit,
                    "subtotal": sub,
                    "match": g.get("producto"),
                    "url": m.get("url"),
                    "image_url": m.get("image_url"),
                    "categoria": m.get("categoria")
                })
            else:
                totales[tienda]["faltantes"] += 1
                totales[tienda]["detalle"].append({
                    "q": q_raw, "cantidad": qty, "precio_unit": None, "subtotal": None
                })

    # Recomendación: menos faltantes primero; si empata, menor total
    rec_store = min(tiendas, key=lambda t: (totales[t]["faltantes"], totales[t]["total"]))
    recomendacion = {"tienda": rec_store, **totales[rec_store]}

    return jsonify({
        "pedidos": pedidos,
        "tiendas": totales,
        "recomendacion": recomendacion,
        "errores": errores
    })
#Hasta aquí-------------------------------------------------------------------------

# ---- Ingesta inicial (opcional) ----
def _ingesta_inicial_bg():
    with app.app_context():
        try:
            print("🚚 Ingestando snapshot inicial...")
            items, _ = fetch_todas()
            rows = []
            now_utc = datetime.now(timezone.utc).isoformat()
            for it in items:
                if it.get("precio_num") is None: continue
                qty = it.get("quantity_base")
                unit = it.get("unit_measure")
                if qty is None or unit is None:
                    try:
                        qb, ub = presentacion_a_base(it.get("presentacion"))
                        qty = qty or qb
                        unit = unit or ub
                    except Exception:
                        pass
                try:
                    keys = compute_keys(it)
                    store_key = keys.get("store_key")
                    product_key = keys.get("product_key")
                except Exception:
                    store_key = it.get("store_id") or it.get("store_slug") or it["tienda"]
                    product_key = it.get("product_id") or it.get("product_uuid") or it.get("sku_ext") or it["nombre"]
                rows.append({
                    "store_name": it["tienda"], "store_key": store_key, "store_slug": it.get("store_slug"),
                    "product_key": product_key, "product_uuid": it.get("product_uuid"), "sku_ext": it.get("sku_ext"),
                    "name": it["nombre"], "name_raw": it["nombre_raw"], "presentation": it.get("presentacion"),
                    "quantity_base": qty, "unit_measure": unit, "category": it.get("categoria"),
                    "image_url": it.get("image_url"), "product_url": it.get("url"),
                    "price": it["precio_num"], "currency": it.get("moneda") or "DOP", "captured_at": now_utc,
                    "is_sold_out": it.get("is_sold_out"), "availability": it.get("availability"),
                    "is_promo": it.get("is_promo"), "price_regular": it.get("price_regular"),
                })
            try:
                repo.upsert_products_and_prices(rows)
                print(f"✅ Snapshot inicial guardado ({len(rows)} filas)")
            except pyodbc.Error as e:
                if "2627" in str(e) or "2601" in str(e):
                    print("ℹ️ Duplicados detectados: snapshot ya cargado anteriormente.")
                else:
                    raise
        except Exception as e:
            print(f"⚠️ Ingesta inicial fallida: {e}")

# ---- Limpieza periódica de cache ----
def _periodic_cleanup():
    """Thread para limpieza periódica del cache"""
    import threading
    while True:
        import time
        time.sleep(600)
        try:
            _cleanup_cache()
        except Exception as e:
            print(f"⚠️ Error en limpieza de cache: {e}")

if __name__ == "__main__":
    app.start_time = time()
    
    print("✅ API EN EJECUCIÓN CON OPTIMIZACIONES")
    print(f"📊 Fuente por defecto: {DEFAULT_SOURCE}")
    print(f"🗂️ Cache inteligente activado")
    print(f"⚡ Compresión HTTP: {'✅' if HAS_COMPRESS else '❌'}")
    
    import threading
    cleanup_thread = threading.Thread(target=_periodic_cleanup, daemon=True)
    cleanup_thread.start()
    print("🧹 Thread de limpieza de cache iniciado")
    
    if os.getenv("DISABLE_BG_INGEST") not in {"1", "true", "yes", "y", "si", "sí"}:
        if os.environ.get("WERKZEUG_RUN_MAIN") == "true" or not app.debug:
            Thread(target=_ingesta_inicial_bg, daemon=True).start()
            print("🚚 Ingesta inicial programada")
    else:
        print("🚫 Ingesta inicial desactivada")
    
    app.run(host="127.0.0.1", port=5000, debug=True)

    '''



'''
# main.py - Versión Optimizada y Corregida
# main.py - Versión Optimizada y Corregida

from flask import Flask, jsonify, request
from flask_cors import CORS
import os, re, json, pyodbc
from time import time
from threading import Thread
from datetime import datetime, timezone
from dotenv import load_dotenv
import requests

# ---- Modelos locales (Ollama)
OLLAMA_URL   = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "llama3.2:3b")

# ---- Cargar .env
load_dotenv()

# ---- Compresión HTTP
try:
    from flask_compress import Compress
    HAS_COMPRESS = True
except Exception:
    HAS_COMPRESS = False

# ---- Repo SQL Server
from db.db_repo import DBRepo, compute_keys, presentacion_a_base
repo = DBRepo()

# ---- Scrapers runtime (se mantienen para la ingesta)
from scraping.realtime_sirena_scraper import obtener_productos_sirena as sirena_rt
from scraping.realtime_ole_scraper import obtener_productos_ole as ole_rt
from scraping.realtime_carrefour_scraper import obtener_productos_carrefour as carrefour_rt
from scraping.realtime_plaza_lama import obtener_productos_plazalama as plazalama_rt
from playwright.sync_api import sync_playwright

TIENDAS = ["Sirena", "Olé", "Carrefour", "Plaza Lama"]
BASE_UE = "https://www.ubereats.com"
STORE_URLS = {
    "Sirena": "https://www.ubereats.com/store/supermercados-sirena-winston-churchill/0b7e4af8-6019-4a2d-94cf-914602771a53",
    "Olé": "https://www.ubereats.com/do-en/store/hipermercados-ole-27-de-febrero/J0FwjFWQVMaL5tsuNyPZFA",
    "Carrefour": "https://www.ubereats.com/store/carrefour-quisqueya/MvAdXjOoV4WJyKr7O8VIyQ",
    "Plaza Lama": "https://www.ubereats.com/do-en/store/plaza-lama-27-de-febrero/m69OjGP4SjyGYIMPfqyhcg",
}

app = Flask(__name__)
CORS(app)
if HAS_COMPRESS:
    Compress(app)

# Pretty JSON siempre (aunque debug=False)
app.config["JSONIFY_PRETTYPRINT_REGULAR"] = True
app.config["JSON_SORT_KEYS"] = False

# Fuente por defecto
DEFAULT_SOURCE = "db"

# ============ CACHE EN MEMORIA ============
_CACHE = {}   # { key: {ts, ttl, data, type} }

def _cache_get_smart(key):
    it = _CACHE.get(key)
    if not it:
        return None
    elapsed = time() - it["ts"]
    if elapsed > it["ttl"]:
        if elapsed < it["ttl"] + 60 and len(_CACHE) > 100:
            return it["data"]  # servir stale corto si está muy lleno
        _CACHE.pop(key, None)
        return None
    return it["data"]

def _cache_set_smart(key, data, query_type="default"):
    ttl_map = {
        "search_empty": 60,
        "search_common": 300,
        "search_specific": 180,
        "comparison": 240,
        "canasta": 120,
        "productos": 300,
        "exact": 300,
        "default": 300
    }
    ttl = ttl_map.get(query_type, 300)
    _CACHE[key] = {"ts": time(), "ttl": ttl, "data": data, "type": query_type}

def _cleanup_cache():
    if len(_CACHE) > 1000:
        keys = sorted(_CACHE, key=lambda k: _CACHE[k]["ts"])[: len(_CACHE)//5]
        for k in keys:
            _CACHE.pop(k, None)
        print(f"🧹 Cache limpiado: {len(keys)} entries removidos")

# ===== Helpers de precio/nombre/presentación =====
def parse_precio(texto):
    """
    Convierte variedad de formatos a float en DOP.
    Soporta: 199, 199.0, "199", "199,00", "DOP 199", "RD$ 6,595.00",
    "DOP 4900.00" (centavos), 19900 (centavos), etc.
    """
    if texto is None:
        return None

    # Si ya viene numérico
    if isinstance(texto, (int, float)):
        v = float(texto)
        # Heurística "centavos": valores grandes enteros que lucen correctos /100
        if float(int(v)) == v and v >= 1000 and (v / 100.0) < 20000:
            return v / 100.0
        return v

    s = str(texto).replace("\u00a0", " ").strip()

    # Quitar prefijos de moneda y capturar el primer bloque numérico
    s = re.sub(r"(?:RD\$|DOP|\$|USD|US\$)\s*", "", s, flags=re.I)
    m = re.search(r"([\d][\d\.,]*)", s)
    if not m:
        return None
    ns = m.group(1)

    # Determinar separadores y normalizar a punto decimal
    has_dot = "." in ns
    has_com = "," in ns
    if has_dot and has_com:
        # El último separador es el decimal
        if ns.rfind(",") > ns.rfind("."):
            # 1.234,56  ->  1234.56
            ns = ns.replace(".", "").replace(",", ".")
        else:
            # 1,234.56  ->  1234.56
            ns = ns.replace(",", "")
    elif has_com and not has_dot:
        # 1234,56 -> 1234.56
        ns = ns.replace(",", ".")

    try:
        v = float(ns)
    except Exception:
        return None

    # ¿Parece estar en centavos? (≥1000 y sin decimales significativos)
    dec_part = ns.split(".")[1] if "." in ns else ""
    cents_like = (dec_part == "" or set(dec_part) <= {"0"})
    if v >= 1000 and (v / 100.0) < 20000 and cents_like:
        return v / 100.0

    return v

def limpiar_nombre(n):
    if not n:
        return ""
    n = re.sub(r"\s+", " ", n).strip()
    n = re.sub(r"DOP.*$", "", n, flags=re.I).strip()
    n = re.sub(r"RD\$.*$", "", n, flags=re.I).strip()
    return n

_UNIT_MAP = {
    "kg":"kg","kgs":"kg","kilo":"kg","kilos":"kg","kilogramo":"kg","kilogramos":"kg",
    "g":"g","gr":"g","gramo":"g","gramos":"g",
    "lb":"lb","lbs":"lb","libra":"lb","libras":"lb",
    "l":"l","lt":"l","litro":"l","litros":"l","lts":"l",
    "ml":"ml","oz":"oz","onza":"oz","onzas":"oz",
    "u":"u","ud":"u","uds":"u","unid":"u","unids":"u","unidad":"u","unidades":"u",
}
def _norm_unit(u): return _UNIT_MAP.get((u or "").lower())

def parse_presentacion(n):
    if not n: return None
    s = n.lower()
    m = re.search(r"\b(\d+)\s*[x×]\s*([\d.,]+)\s*(kg|kgs|kilo?s?|kilogramos?|g|gr|gramos?|lb|lbs|libras?|l|lt|litros?|ml|oz|onzas?|u|ud|uds|unid(?:ades)?|unidad(?:es)?)\b", s, re.I)
    if m:
        cant, val, unit = m.group(1), m.group(2).replace(",", "."), _norm_unit(m.group(3))
        if unit: return f"{cant} x {val} {unit}"
    m = re.search(r"\b([\d.,]+)\s*(kg|kgs|kilo?s?|kilogramos?|g|gr|gramos?|lb|lbs|libras?|l|lt|litros?|ml|oz|onzas?|u|ud|uds|unid(?:ades)?|unidad(?:es)?)\b", s, re.I)
    if m:
        val, unit = m.group(1).replace(",", "."), _norm_unit(m.group(2))
        if unit: return f"{val} {unit}"
    return None

# ===== Utilidades UberEats (para enriquecer) =====
def _abs(u):
    if not u: return None
    if u.startswith("//"): return "https:" + u
    if u.startswith("/"):  return BASE_UE + u
    return u

def _price_str(v):
    if v is None: return None
    if isinstance(v,(int,float)):
        if isinstance(v,int) and v>=1000: return f"DOP {v/100:.2f}"
        return f"DOP {float(v):.2f}"
    s = str(v).replace("\u00a0"," ").strip()
    if re.fullmatch(r"[\d\.,]+", s): return f"DOP {s}"
    return s if re.search(r"\bDOP\b|\bRD\$", s, re.I) else f"DOP {s}"

def _walk_sections(obj, section_title=None):
    out=[]
    if isinstance(obj, dict):
        std = obj.get("standardItemsPayload") or obj.get("standardItems") or {}
        title_obj = std.get("title") or obj.get("title")
        title = (title_obj.get("text") if isinstance(title_obj, dict) else (title_obj or "")) or section_title
        items = std.get("catalogItems") or std.get("items") or obj.get("items") or []
        if isinstance(items, dict): items = list(items.values())
        for it in items:
            if not isinstance(it, dict): continue
            name  = (it.get("title") or it.get("name") or it.get("itemName") or "").strip()
            price = _price_str(it.get("price") or it.get("priceTagline") or it.get("displayPrice"))
            img   = _abs(it.get("imageUrl") or it.get("imageUrlPrimary") or it.get("image"))
            uid   = it.get("uuid") or it.get("itemUuid") or it.get("id")
            if name and price:
                out.append({"nombre":name,"precio":price,"image_url":img,"categoria":title,"product_url":None if not uid else None})
        for v in obj.values(): out += _walk_sections(v, section_title=title or section_title)
    elif isinstance(obj, list):
        for v in obj: out += _walk_sections(v, section_title=section_title)
    return out

def get_exact_from_store(tienda):
    key=f"exact::{tienda}"; cached=_cache_get_smart(key)
    if cached is not None: return cached
    url = STORE_URLS.get(tienda);  exact=[]
    if not url: return exact
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = (browser.new_context(storage_state="cookies_ubereats.json")
               if os.path.exists("cookies_ubereats.json") else browser.new_context())
        page = ctx.new_page()
        captured=[]
        def on_resp(resp):
            u=resp.url
            if any(k in u for k in ("getCatalogPresentation","getCatalogPresentationV2","/getStore","/getStoreV1","/menu")):
                try:
                    if "application/json" in (resp.headers.get("content-type") or ""):
                        captured.append(resp.json())
                except Exception: pass
        page.on("response", on_resp)
        page.goto(url, timeout=120000, wait_until="domcontentloaded")
        page.wait_for_load_state("networkidle"); page.wait_for_timeout(1200)
        for blob in captured: exact.extend(_walk_sections(blob))
        browser.close()
    for it in exact:
        if not it.get("product_url"): it["product_url"]=None
    seen=set(); out=[]
    for it in exact:
        k=(it["nombre"], it["precio"], it.get("product_url"))
        if k not in seen: seen.add(k); out.append(it)
    _cache_set_smart(key,out,"exact"); return out

def enriquecer_por_tienda(tienda, items):
    try:
        exact = get_exact_from_store(tienda)
        idx={}
        for e in exact:
            k=(limpiar_nombre(e["nombre"]).lower(), parse_precio(e["precio"]))
            if k not in idx: idx[k]=e
        enriched=[]
        for it in items:
            nombre=(it.get("nombre") or it.get("nombre_raw") or "")
            precio_src=(it.get("precio_num") if it.get("precio_num") not in (None, "") else
                        (it.get("precio") or it.get("precio_raw") or it.get("price") or ""))
            key=(limpiar_nombre(nombre).lower(), parse_precio(precio_src))
            extra=idx.get(key)
            if extra:
                it.setdefault("product_url", extra.get("product_url"))
                it.setdefault("url", extra.get("product_url"))
                it.setdefault("image_url", extra.get("image_url"))
                it.setdefault("categoria", extra.get("categoria"))
            enriched.append(it)
        return enriched
    except Exception:
        return items

def _stable_store_id(item):  return item.get("store_uuid") or item.get("store_slug") or item.get("tienda")
def _stable_product_id(item):return item.get("product_uuid") or item.get("sku_ext") or item.get("nombre") or item.get("nombre_raw")

def _dedup_por_id(items):
    best={}
    for x in items:
        sid=_stable_store_id(x); pid=_stable_product_id(x)
        key=("id",sid,pid) if (sid and pid) else ("fallback",x.get("tienda"),x.get("nombre"),x.get("precio_num"))
        prev=best.get(key)
        prevp = prev["precio_num"] if prev and prev.get("precio_num") is not None else float("inf")
        curp  = x["precio_num"] if x.get("precio_num") is not None else float("inf")
        if (prev is None) or (curp < prevp): best[key]=x
    return list(best.values())

def normalizar_item(tienda, item):
    nombre_raw=(item.get("nombre") or "").strip()

    if item.get("precio_num") not in (None, ""):
        precio_src = item.get("precio_num")
    elif item.get("precio") not in (None, ""):
        precio_src = item.get("precio")
    elif item.get("precio_raw") not in (None, ""):
        precio_src = item.get("precio_raw")
    elif item.get("price") not in (None, ""):
        precio_src = item.get("price")
    else:
        precio_src = ""

    product_url=item.get("product_url") or item.get("url") or None
    image_url=item.get("image_url") or None
    categoria=item.get("categoria") or None
    store_id=_stable_store_id(item)
    product_id=_stable_product_id(item)
    nombre_norm=limpiar_nombre(nombre_raw)

    out={
        "tienda":tienda,
        "nombre_raw":nombre_raw,
        "precio_raw":precio_src,
        "nombre":nombre_norm,
        "presentacion":parse_presentacion(nombre_norm),
        "precio_num":parse_precio(precio_src),
        "moneda":"DOP",
        "url":product_url,
        "image_url":image_url,
        "categoria":categoria,
        "store_id":store_id,
        "product_id":product_id,
        "dedup_key": f"{store_id}::{product_id}" if store_id and product_id else None,
    }
    for k in ("store_slug","store_uuid","product_uuid","sku_ext","presentation","quantity_base","unit_measure",
              "availability","is_sold_out","is_promo","price_regular","currency"):
        if k in item: out[k]=item.get(k)
    return out

def _format_money(v):
    try:
        return f"DOP {float(v):.2f}"
    except Exception:
        return f"DOP {v}"

# ---- Formateo "bonito" para vista tipo catálogo ----
def _to_basic_view(item):
    """
    Vista básica: ahora incluye SIEMPRE el número puro `precio_num`
    además del string formateado `precio` para no romper nada.
    """
    num = item.get("precio_num")
    if num is None:
        num = parse_precio(item.get("precio") or item.get("price") or item.get("precio_raw"))

    return {
        "categoria": item.get("categoria"),
        "image_url": item.get("image_url"),
        "nombre": item.get("nombre") or item.get("nombre_raw"),
        "precio_num": num,
        "precio": (_format_money(num) if num is not None else None),
        "url": item.get("url") or item.get("product_url")
    }

def _limit_list(lst, n):
    try:
        n = int(n)
        if n > 0:
            return lst[:n]
    except Exception:
        pass
    return lst

def _fetch_tienda(fn, tienda):
    try:
        resp=fn(); data=resp.get_json(force=True)
        data=enriquecer_por_tienda(tienda,data)
        data=[normalizar_item(tienda,x) for x in data if x]
        data=_dedup_por_id(data)
        return data, None
    except Exception as e:
        return [], str(e)

def fetch_todas():
    todos, errores=[], {}
    for nombre, fn in [("Sirena",sirena_rt),("Olé",ole_rt),("Carrefour",carrefour_rt),("Plaza Lama",plazalama_rt)]:
        key=f"productos::{nombre}"
        data=_cache_get_smart(key)
        if data is None:
            try:
                resp=fn(); items=resp.get_json(force=True)
                items=enriquecer_por_tienda(nombre, items)
                data=[normalizar_item(nombre,x) for x in items if x]
                data=_dedup_por_id(data); _cache_set_smart(key,data,"productos")
            except Exception as e:
                data, errores[nombre]=[], str(e)
        todos += data
    return todos, errores

# ====================== OLLAMA / CHAT ======================
def _call_ollama_chat(messages, model=None, timeout=60):
    model = model or OLLAMA_MODEL
    payload = {"model": model, "messages": messages, "stream": False}
    r = requests.post(f"{OLLAMA_URL}/api/chat", json=payload, timeout=timeout)
    r.raise_for_status()
    data = r.json()
    return (data.get("message") or {}).get("content", "")

_CHAT_STOPWORDS = set((
    "hola","buenos","buenas","dias","días","tardes","noches","por","favor","porfa","gracias","de","del","la","el","los","las","un","una","en","para","con","al",
    "que","qué","cual","cuál","cuales","cuáles","quien","quién","donde","dónde","como","cómo","cuando","cuándo","porque","porqué","o","y","si","es","esta","está","este","estos","estas",
    "precio","precios","coste","costo","cuesta","vale","barato","barata","baratos","baratas","mejor","mejores","oferta","ofertas","comparar","comparación","comparacion",
    "presentacion","presentación","supermercado","supermercados","tienda","tiendas",
    "quiero","necesito","busco","buscar","podrias","podrías","ayuda","ayudar","dame","indica","muéstrame","muestrame"
))

_SIZE_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(libras?|lbs?|lb|kilos?|kilogramos?|kg|gramos?|gr|g|litros?|lts?|lt|l|mililitros?|ml|onzas?|oz|fl\s*oz|unidades?|unidad|ud|u)\b",
    re.IGNORECASE
)

def _extract_query_bits(text: str):
    if not text:
        return "", None, None
    s = re.sub(r"\s+", " ", str(text).lower()).strip()
    size_val, size_unit = None, None
    def _norm_unit2(u):
        u = u.lower().replace(" ", "")
        return _UNIT_MAP.get(u, u)
    m = _SIZE_RE.search(s)
    if m:
        raw_val = m.group(1).replace(",", ".")
        try:
            size_val = int(float(raw_val))
        except Exception:
            size_val = None
        size_unit = _norm_unit2(m.group(2) or "")
        s = (s[:m.start()] + " " + s[m.end():]).strip()
    toks = [t for t in re.split(r"[^a-záéíóúüñ0-9]+", s) if t]
    toks = [t for t in toks if t not in _CHAT_STOPWORDS]
    query = " ".join(toks).strip()
    return query, size_val, size_unit

def _filter_by_size(grupos, size_val, size_unit):
    if not (size_val and size_unit):
        return grupos
    want_num = str(size_val)
    want_unit = size_unit.lower()
    def ok(g):
        pres = (g.get("presentacion") or g.get("producto") or "").lower()
        return (want_num in pres) and (want_unit in pres)
    filtered = [g for g in grupos if ok(g)]
    return filtered or grupos

def _best_items_from_grupos(grupos, topn=3):
    items = []
    for g in grupos:
        mj = g.get("mejor")
        if not mj or mj.get("precio_num") is None:
            continue
        items.append({
            "tienda": mj.get("tienda"),
            "precio_num": float(mj["precio_num"]),
            "precio": _format_money(mj["precio_num"]),
            "presentacion": g.get("presentacion"),
            "producto": g.get("producto"),
        })
    items.sort(key=lambda x: x["precio_num"])
    return items[:topn]

def _first_db_hit(queries, stores_csv):
    for q_try in [q for q in queries if q]:
        grupos, errores, meta = comparar_db_fast_optimized(q_try, limit=40, sort="price_asc", stores_csv=stores_csv)
        if any(g.get("mejor") and g["mejor"].get("precio_num") is not None for g in grupos):
            return grupos, errores, meta, q_try
    return [], {}, {}, None

@app.route("/chat", methods=["POST"])
def chat():
    body = request.get_json(silent=True) or {}
    user_msg = (body.get("message") or "").strip()
    if not user_msg:
        return jsonify({"ok": False, "error": "mensaje vacío"}), 400

    history = body.get("history") or []
    model   = (body.get("model") or OLLAMA_MODEL)
    stores_csv = body.get("stores") or "Olé,Carrefour,Plaza Lama,Sirena"

    is_pricey = bool(re.search(r"(precio|barat|compar|tienda|supermercad|canasta|cu[aá]nt|d[oó]nde)", user_msg, re.I))

    if is_pricey:
        q_clean, size_val, size_unit = _extract_query_bits(user_msg)
        toks = q_clean.split()
        tries = []
        if q_clean:
            tries.append(q_clean)
        if len(toks) >= 2:
            tries.append(" ".join(toks[:2]))
            tries.append(" ".join(toks[-2:]))
        tries += toks
        seen=set(); queries=[x for x in tries if not (x in seen or seen.add(x))]
        grupos, errores, meta, used_q = _first_db_hit(queries, stores_csv)
        grupos = _filter_by_size(grupos, size_val, size_unit)
        top = _best_items_from_grupos(grupos, topn=3)
        if top:
            mejor = top[0]
            size_txt = f" ({size_val} {size_unit})" if size_val and size_unit else ""
            alt_txt = ""
            if len(top) > 1:
                otros = [f"{it['tienda']} {it['precio']} ({it.get('presentacion') or '—'})" for it in top[1:]]
                alt_txt = "\n• Otras opciones: " + " | ".join(otros)
            reply = (
                f"Mejor precio para **{(mejor.get('producto') or used_q or '').title()}**{size_txt}:\n"
                f"• {mejor['tienda']}: {mejor['precio']} ({mejor.get('presentacion') or '—'})\n"
                f"{alt_txt}\n"
                f"_Moneda: DOP._"
            )
            return jsonify({"ok": True, "reply": reply, "from": "db", "meta": {"elapsed_ms": (meta or {}).get("elapsed_ms"), "query": used_q}})
        tips = []
        if size_val and size_unit:
            tips.append(f"prueba sin el tamaño ({size_val} {size_unit}) o con otra unidad equivalente")
        tips.append("escribe el nombre exacto del producto o marca (ej: 'arroz campo')")
        return jsonify({"ok": True, "reply": "No encontré coincidencias en la base de datos. " + " · ".join(tips) + ".", "from": "db", "errores": errores})

    messages = [{
        "role": "system",
        "content": ("Eres el asistente del Comparador de Precios. Responde breve y útil. Moneda: DOP.")
    }]
    for m in history[-10:]:
        if isinstance(m, dict) and "role" in m and "content" in m:
            messages.append({"role": m["role"], "content": str(m["content"])})
    messages.append({"role": "user", "content": user_msg})
    try:
        answer = _call_ollama_chat(messages, model=model)
        return jsonify({"ok": True, "reply": answer, "model": model, "from": "ollama"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

# ---------- DB FAST PATH (SP) + micro-cache ----------
def comparar_db_fast_optimized(q: str, limit: int, sort: str, stores_csv: str):
    q_normalized = (q or "").strip().lower()
    cache_key = f"sp::{hash(q_normalized)}|{limit}|{sort}|{hash(stores_csv)}"
    cached = _cache_get_smart(cache_key)
    if cached is not None:
        return cached["grupos"], cached["errores"], cached["meta"]
    grupos, errores = [], {}
    try:
        rows, meta = repo.exec_sp_comparar(q_normalized or "", int(limit or 0), (sort or "price_asc").lower(), stores_csv)
        grupos = []
        for d in rows:
            grupos.append({
                "producto": d.get("producto"),
                "presentacion": d.get("presentacion"),
                "mejor": {
                    "tienda": d.get("mejor_tienda"),
                    "precio_num": float(d["mejor_precio_num"]) if d.get("mejor_precio_num") is not None else None,
                    "precio_raw": d.get("mejor_precio_raw"),
                    "nombre": d.get("producto"),
                    "categoria": d.get("mejor_categoria"),
                    "image_url": d.get("mejor_image_url"),
                },
                "opciones": {}
            })
        qt = "search_empty" if not q_normalized else ("search_common" if len(q_normalized) < 5 else "search_specific")
        payload = {"grupos": grupos, "errores": errores, "meta": meta}
        _cache_set_smart(cache_key, payload, qt)
        return grupos, errores, meta
    except Exception as e:
        for key in list(_CACHE.keys()):
            if key.startswith(f"sp::{hash(q_normalized)}"):
                stale_data = _CACHE[key]["data"]
                print(f"⚠️ DB error, usando cache stale: {e}")
                return stale_data["grupos"], {"db_error": str(e)}, stale_data.get("meta", {})
        print(f"❌ Error en consulta DB: {e}")
        return [], {"db_error": str(e)}, {"error": True, "message": "Base de datos no disponible"}

def comparar_db_fast(q: str, limit: int, sort: str, stores_csv: str):
    return comparar_db_fast_optimized(q, limit, sort, stores_csv)

# ============ ENDPOINTS ============
@app.route("/")
def index():
    return jsonify({
        "mensaje":"🛒 API Comparador Optimizada (DB Only)",
        "endpoints":{
            "GET /productos/sirena": "/productos/sirena",
            "GET /productos/ole": "/productos/ole",
            "GET /productos/carrefour": "/productos/carrefour",
            "GET /productos/plazalama": "/productos/plazalama",
            "GET /buscar?q=arroz": "/buscar?q=arroz",
            "GET /comparar?q=arroz": "/comparar?q=arroz",
            "POST /canasta": "/canasta  body=[{q,cantidad}]",
            "health":"/health",
            "metrics":"/metrics",
            "ingestar":"/ingestar",
            "diag por tienda":"/diag/store/<store>"
        },
        "version": "2.3-db-only"
    })

@app.route("/health")
def health():
    return jsonify({"ok": True, "cache_entries": len(_CACHE), "source": "database"})

@app.route("/metrics")
def metrics():
    cache_stats = {
        "total_entries": len(_CACHE),
        "cache_types": {},
        "oldest_entry": None,
        "memory_usage_mb": len(str(_CACHE)) / (1024 * 1024)
    }
    if _CACHE:
        for entry in _CACHE.values():
            cache_type = entry.get("type", "unknown")
            cache_stats["cache_types"][cache_type] = cache_stats["cache_types"].get(cache_type, 0) + 1
        oldest = min(_CACHE.values(), key=lambda x: x["ts"])
        cache_stats["oldest_entry"] = time() - oldest["ts"]
    return jsonify({
        "status": "healthy",
        "cache": cache_stats,
        "uptime_seconds": time() - app.start_time if hasattr(app, 'start_time') else 0,
        "default_source": "database"
    })

@app.route("/buscar")
def buscar():
    q = request.args.get("q") or ""
    limit = min(int(request.args.get("limit", "20") or 20), 100)
    sort = (request.args.get("sort") or "price_asc").lower()
    stores_csv = request.args.get("stores", "Olé,Carrefour,Plaza Lama,Sirena")
    grupos, errores, meta = comparar_db_fast_optimized(q, limit, sort, stores_csv)
    resultados = []
    for grupo in grupos:
        if grupo["mejor"]:
            mejor = grupo["mejor"]
            resultados.append({
                "tienda": mejor["tienda"],
                "nombre": mejor["nombre"],
                "precio_raw": mejor["precio_raw"],
                "precio_num": mejor["precio_num"],
                "presentacion": grupo["presentacion"],
                "moneda": "DOP",
                "url": mejor.get("url"),
                "image_url": mejor.get("image_url"),
                "categoria": mejor.get("categoria"),
            })
    return jsonify({
        "query": q or None,
        "limit": limit,
        "sort": sort,
        "resultados": resultados,
        "errores": errores,
        "total_found": len(resultados),
        "meta": meta
    })

@app.route("/comparar")
def comparar():
    q = (request.args.get("q") or "").strip().lower()
    limit = min(int(request.args.get("limit", "20") or 20), 100)
    offset = int(request.args.get("offset", "0") or 0)
    sort = (request.args.get("sort") or "price_asc").lower()
    stores_csv = request.args.get("stores", "Olé,Carrefour,Plaza Lama,Sirena")
    grupos, errores, meta = comparar_db_fast_optimized(q, limit + offset, sort, stores_csv)
    if offset > 0:
        grupos = grupos[offset:offset + limit]
    else:
        grupos = grupos[:limit]
    meta.update({"limit": limit, "offset": offset, "has_more": len(grupos) == limit, "source": "database"})
    return jsonify({"query": q or None, "limit": limit, "offset": offset, "sort": sort, "grupos": grupos, "errores": errores, "meta": meta})

# --------- RUTA /productos/<store> ----------
@app.route("/productos/<store>")
def productos_store(store):
    store_lc = (store or "").strip().lower()
    scrapers = {
        "sirena": sirena_rt,
        "ole": ole_rt, "olé": ole_rt,
        "carrefour": carrefour_rt,
        "plazalama": plazalama_rt, "plaza-lama": plazalama_rt
    }
    fn = scrapers.get(store_lc)
    if not fn:
        return jsonify({"ok": False, "error": "store_not_supported"}), 404

    # flags opcionales
    norm   = (request.args.get("norm", "1").lower() in ("1","true","yes","y","on"))
    pretty = (request.args.get("pretty", "0").lower() in ("1","true","yes","y","on"))
    view   = (request.args.get("view", "basic").lower())
    limit  = request.args.get("limit")

    tienda_nom = "Olé" if store_lc in ("ole","olé") else ("Plaza Lama" if "plaza" in store_lc else store.capitalize())
    raw = fn().get_json(force=True)
    data = enriquecer_por_tienda(tienda_nom, raw)

    if norm:
        data = [normalizar_item(tienda_nom, x) for x in data if x]
        data = _dedup_por_id(data)

    if view == "basic":
        data = [_to_basic_view(x) for x in data]
    data = _limit_list(data, limit)

    if pretty or view == "basic":
        return app.response_class(json.dumps(data, ensure_ascii=False, indent=2), mimetype="application/json")
    return jsonify(data)

# ----------------- CANASTA -----------------
@app.route("/canasta", methods=["POST"])
def canasta():
    body = request.get_json(silent=True) or []
    pedidos = [{
        "q": (x.get("q") or x.get("nombre") or "").strip(),
        "cantidad": max(int(x.get("cantidad") or 1), 1)
    } for x in body if x]
    tiendas = TIENDAS
    totales = {t: {"total": 0.0, "faltantes": 0, "detalle": []} for t in tiendas}

    def _fallback_token(q: str) -> str:
        toks = [w for w in re.split(r"\s+", (q or "").lower()) if w]
        return toks[0] if toks else q

    for ped in pedidos:
        q_raw = ped["q"]
        q_norm = (q_raw or "").lower()
        qty = ped["cantidad"]
        for tienda in tiendas:
            grupos, _, _ = comparar_db_fast_optimized(q_norm, 3, "price_asc", tienda)
            if not grupos:
                anchor = _fallback_token(q_norm)
                if anchor and anchor != q_norm:
                    grupos, _, _ = comparar_db_fast_optimized(anchor, 3, "price_asc", tienda)
            if grupos and grupos[0].get("mejor") and grupos[0]["mejor"].get("precio_num") is not None:
                g = grupos[0]; m = g["mejor"]
                unit = float(m["precio_num"]); sub = unit * qty
                totales[tienda]["total"] += sub
                totales[tienda]["detalle"].append({
                    "q": q_raw, "cantidad": qty, "precio_unit": unit, "subtotal": sub,
                    "match": g.get("producto"), "url": m.get("url"),
                    "image_url": m.get("image_url"), "categoria": m.get("categoria")
                })
            else:
                totales[tienda]["faltantes"] += 1
                totales[tienda]["detalle"].append({"q": q_raw, "cantidad": qty, "precio_unit": None, "subtotal": None})

    rec_store = min(tiendas, key=lambda t: (totales[t]["faltantes"], totales[t]["total"]))
    recomendacion = {"tienda": rec_store, **totales[rec_store]}
    return jsonify({"pedidos": pedidos, "tiendas": totales, "recomendacion": recomendacion, "errores": {}})

# ---- Ingesta snapshot reutilizable (sin hilos) ----
def do_ingesta_snapshot():
    items, errs = fetch_todas()

    por_tienda = {"Sirena": 0, "Olé": 0, "Carrefour": 0, "Plaza Lama": 0}
    rows = []
    # UTC naive (compatible con datetime2(0))
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    for it in items:
        if it.get("precio_num") is None:
            continue
        por_tienda[it.get("tienda", "???")] = por_tienda.get(it.get("tienda", "???"), 0) + 1

        qty = it.get("quantity_base"); unit = it.get("unit_measure")
        if qty is None or unit is None:
            try:
                qb, ub = presentacion_a_base(it.get("presentacion")); qty = qty or qb; unit = unit or ub
            except Exception:
                pass

        try:
            keys = compute_keys(it)
            store_key = keys.get("store_key"); product_key = keys.get("product_key")
        except Exception:
            store_key = it.get("store_id") or it.get("store_slug") or it["tienda"]
            pk_name = (it.get("nombre") or "").strip().lower()
            pk_pres = ((it.get("presentacion") or "")).strip().lower()
            if not pk_pres and it.get("quantity_base") and it.get("unit_measure"):
                pk_pres = f"{it['quantity_base']} {str(it['unit_measure']).lower()}"
            product_key = f"{pk_name}|{pk_pres}".strip("|")

        rows.append({
            "store_name": it["tienda"], "store_key": store_key, "store_slug": it.get("store_slug"),
            "product_key": product_key, "product_uuid": it.get("product_uuid"), "sku_ext": it.get("sku_ext"),
            "name": it["nombre"], "name_raw": it["nombre_raw"], "presentation": it.get("presentacion"),
            "quantity_base": qty, "unit_measure": unit, "category": it.get("categoria"),
            "image_url": it.get("image_url"), "product_url": it.get("url"),
            "price": it["precio_num"], "currency": it.get("moneda") or "DOP", "captured_at": now_utc,
            "is_sold_out": it.get("is_sold_out"), "availability": it.get("availability"),
            "is_promo": it.get("is_promo"), "price_regular": it.get("price_regular"),
        })

    before = len(rows)
    dedup = {}
    for r in rows:
        key = (r["store_key"], r["product_key"])
        prev = dedup.get(key)
        if prev is None or (r.get("price") is not None and (prev.get("price") is None or r["price"] < prev["price"])):
            dedup[key] = r
    rows = list(dedup.values())

    stats = {
        "normalizados_total": len(rows),
        "normalizados_por_tienda": por_tienda,
        "dedup_desde": before,
        "dedup_final": len(rows),
        "errores_scraping": errs,
        "inserted_products": None,
        "updated_products": None,
        "inserted_snapshots": None,
    }

    try:
        result = repo.upsert_products_and_prices(rows)
        if isinstance(result, dict):
            stats["inserted_products"] = result.get("inserted_products")
            stats["updated_products"] = result.get("updated_products")
            stats["inserted_snapshots"] = result.get("inserted_snapshots")
    except pyodbc.Error as e:
        msg = str(e)
        if "2627" in msg or "2601" in msg:
            stats["db_warning"] = msg
        else:
            raise

    _CACHE.clear()
    return stats

# ---- Ingesta en background ----
def _ingesta_inicial_bg():
    with app.app_context():
        try:
            print("🚚 Ingestando snapshot inicial...")
            stats = do_ingesta_snapshot()
            print(
                "✅ Snapshot: "
                f"total={stats['normalizados_total']} "
                f"(Sirena={stats['normalizados_por_tienda'].get('Sirena',0)} | "
                f"Olé={stats['normalizados_por_tienda'].get('Olé',0)} | "
                f"Carrefour={stats['normalizados_por_tienda'].get('Carrefour',0)} | "
                f"PlazaLama={stats['normalizados_por_tienda'].get('Plaza Lama',0)}) "
                f"| ins_prods={stats['inserted_products']} upd_prods={stats['updated_products']} "
                f"| ins_snaps={stats['inserted_snapshots']}"
            )
            if stats["errores_scraping"]:
                print(f"⚠️ Errores scraping: {stats['errores_scraping']}")
        except Exception as e:
            print(f"⚠️ Ingesta inicial fallida: {e}")

# ---- Endpoint manual para disparar ingesta ----
@app.route("/ingestar", methods=["POST", "GET"])
def trigger_ingesta():
    try:
        stats = do_ingesta_snapshot()
        return jsonify({"ok": True, "stats": stats})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

# ---- Diagnóstico rápido de scraper ----
@app.route("/diag/store/<store>")
def diag_store(store):
    store_lc = (store or "").strip().lower()
    scrapers = {
        "sirena": sirena_rt,
        "ole": ole_rt, "olé": ole_rt,
        "carrefour": carrefour_rt,
        "plazalama": plazalama_rt, "plaza-lama": plazalama_rt
    }
    fn = scrapers.get(store_lc)
    if not fn:
        return jsonify({"ok": False, "error": "store_not_supported"}), 404
    tienda_nom = "Olé" if store_lc in ("ole","olé") else ("Plaza Lama" if "plaza" in store_lc else store.capitalize())
    raw = fn().get_json(force=True)

    def _p(v):
        if v is None: return None
        n = parse_precio(v)
        if n is None and isinstance(v, (int, float)): n = float(v)
        return n

    total = len(raw)
    con_precio_campo = sum(1 for x in raw if (x.get("precio") not in (None, "")) or (x.get("precio_num") not in (None, "")) or (x.get("price") not in (None, "")))
    parseables = sum(1 for x in raw if _p(x.get("precio") or x.get("precio_num") or x.get("price")) is not None)

    norm = [normalizar_item(tienda_nom, x) for x in raw if x]
    norm_ok = sum(1 for y in norm if y.get("precio_num") is not None)
    norm_sample = [y for y in norm[:3]]

    return jsonify({
        "ok": True,
        "store": tienda_nom,
        "raw_total": total,
        "raw_con_precio_campo": con_precio_campo,
        "raw_parseables": parseables,
        "normalizados_total": len(norm),
        "normalizados_con_precio": norm_ok,
        "sample": norm_sample
    })

# ---- Limpieza periódica de cache ----
def _periodic_cleanup():
    import time as _t
    while True:
        _t.sleep(600)
        try:
            _cleanup_cache()
        except Exception as e:
            print(f"⚠️ Error en limpieza de cache: {e}")

# ---- Arranque ----
if __name__ == "__main__":
    app.start_time = time()
    print("✅ API EN EJECUCIÓN CON OPTIMIZACIONES")
    print(f"📊 Fuente por defecto: {DEFAULT_SOURCE}")
    print(f"🗂️ Cache inteligente activado")
    print(f"⚡ Compresión HTTP: {'✅' if HAS_COMPRESS else '❌'}")

    import threading
    threading.Thread(target=_periodic_cleanup, daemon=True).start()
    print("🧹 Thread de limpieza de cache iniciado")

    if os.getenv("DISABLE_BG_INGEST") not in {"1", "true", "yes", "y", "si", "sí"}:
        Thread(target=_ingesta_inicial_bg, daemon=True).start()
        print("🚚 Ingesta inicial programada")
    else:
        print("🚫 Ingesta inicial desactivada por variable de entorno")

    # Evitar issues de Werkzeug en Windows
    os.environ.pop("WERKZEUG_SERVER_FD", None)
    os.environ.pop("WERKZEUG_RUN_MAIN", None)

    app.run(host="127.0.0.1", port=5000, debug=False, use_reloader=False)
'''
# main.py - Versión Optimizada y Corregida
# main.py - Versión Optimizada y Corregida

from flask import Flask, jsonify, request
from flask_cors import CORS
import os, re, json, pyodbc
from time import time
from threading import Thread
from datetime import datetime, timezone
from dotenv import load_dotenv
import requests

# ---- Modelos locales (Ollama)
OLLAMA_URL   = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "llama3.2:3b")

# ---- Cargar .env
load_dotenv()

# ---- Compresión HTTP
try:
    from flask_compress import Compress
    HAS_COMPRESS = True
except Exception:
    HAS_COMPRESS = False

# ---- Repo SQL Server
from db.db_repo import DBRepo, compute_keys, presentacion_a_base
repo = DBRepo()

# ---- Scrapers runtime (se mantienen para la ingesta)
from scraping.realtime_sirena_scraper import obtener_productos_sirena as sirena_rt
from scraping.realtime_ole_scraper import obtener_productos_ole as ole_rt
from scraping.realtime_carrefour_scraper import obtener_productos_carrefour as carrefour_rt
from scraping.realtime_plaza_lama import obtener_productos_plazalama as plazalama_rt
from playwright.sync_api import sync_playwright

TIENDAS = ["Sirena", "Olé", "Carrefour", "Plaza Lama"]
BASE_UE = "https://www.ubereats.com"
STORE_URLS = {
    "Sirena": "https://www.ubereats.com/store/supermercados-sirena-winston-churchill/0b7e4af8-6019-4a2d-94cf-914602771a53",
    "Olé": "https://www.ubereats.com/do-en/store/hipermercados-ole-27-de-febrero/J0FwjFWQVMaL5tsuNyPZFA",
    "Carrefour": "https://www.ubereats.com/store/carrefour-quisqueya/MvAdXjOoV4WJyKr7O8VIyQ",
    "Plaza Lama": "https://www.ubereats.com/do-en/store/plaza-lama-27-de-febrero/m69OjGP4SjyGYIMPfqyhcg",
}

app = Flask(__name__)
CORS(app)
if HAS_COMPRESS:
    Compress(app)

# Pretty JSON siempre (aunque debug=False)
app.config["JSONIFY_PRETTYPRINT_REGULAR"] = True
app.config["JSON_SORT_KEYS"] = False

# Fuente por defecto
DEFAULT_SOURCE = "db"

# ============ CACHE EN MEMORIA ============
_CACHE = {}   # { key: {ts, ttl, data, type} }

def _cache_get_smart(key):
    it = _CACHE.get(key)
    if not it:
        return None
    elapsed = time() - it["ts"]
    if elapsed > it["ttl"]:
        if elapsed < it["ttl"] + 60 and len(_CACHE) > 100:
            return it["data"]  # servir stale corto si está muy lleno
        _CACHE.pop(key, None)
        return None
    return it["data"]

def _cache_set_smart(key, data, query_type="default"):
    ttl_map = {
        "search_empty": 60,
        "search_common": 300,
        "search_specific": 180,
        "comparison": 240,
        "canasta": 120,
        "productos": 300,
        "exact": 300,
        "default": 300
    }
    ttl = ttl_map.get(query_type, 300)
    _CACHE[key] = {"ts": time(), "ttl": ttl, "data": data, "type": query_type}

def _cleanup_cache():
    if len(_CACHE) > 1000:
        keys = sorted(_CACHE, key=lambda k: _CACHE[k]["ts"])[: len(_CACHE)//5]
        for k in keys:
            _CACHE.pop(k, None)
        print(f"🧹 Cache limpiado: {len(keys)} entries removidos")

# ===== Helpers de precio/nombre/presentación =====
def parse_precio(texto):
    """
    Convierte variedad de formatos a float en DOP.
    Soporta: 199, 199.0, "199", "199,00", "DOP 199", "RD$ 6,595.00",
    "DOP 4900.00" (centavos), 19900 (centavos), etc.
    """
    if texto is None:
        return None

    # Si ya viene numérico
    if isinstance(texto, (int, float)):
        v = float(texto)
        # Heurística "centavos": valores grandes enteros que lucen correctos /100
        if float(int(v)) == v and v >= 1000 and (v / 100.0) < 20000:
            return v / 100.0
        return v

    s = str(texto).replace("\u00a0", " ").strip()

    # Quitar prefijos de moneda y capturar el primer bloque numérico
    s = re.sub(r"(?:RD\$|DOP|\$|USD|US\$)\s*", "", s, flags=re.I)
    m = re.search(r"([\d][\d\.,]*)", s)
    if not m:
        return None
    ns = m.group(1)

    # Determinar separadores y normalizar a punto decimal
    has_dot = "." in ns
    has_com = "," in ns
    if has_dot and has_com:
        # El último separador es el decimal
        if ns.rfind(",") > ns.rfind("."):
            # 1.234,56  ->  1234.56
            ns = ns.replace(".", "").replace(",", ".")
        else:
            # 1,234.56  ->  1234.56
            ns = ns.replace(",", "")
    elif has_com and not has_dot:
        # 1234,56 -> 1234.56
        ns = ns.replace(",", ".")

    try:
        v = float(ns)
    except Exception:
        return None

    # ¿Parece estar en centavos? (≥1000 y sin decimales significativos)
    dec_part = ns.split(".")[1] if "." in ns else ""
    cents_like = (dec_part == "" or set(dec_part) <= {"0"})
    if v >= 1000 and (v / 100.0) < 20000 and cents_like:
        return v / 100.0

    return v

def limpiar_nombre(n):
    if not n:
        return ""
    n = re.sub(r"\s+", " ", n).strip()
    n = re.sub(r"DOP.*$", "", n, flags=re.I).strip()
    n = re.sub(r"RD\$.*$", "", n, flags=re.I).strip()
    return n

_UNIT_MAP = {
    "kg":"kg","kgs":"kg","kilo":"kg","kilos":"kg","kilogramo":"kg","kilogramos":"kg",
    "g":"g","gr":"g","gramo":"g","gramos":"g",
    "lb":"lb","lbs":"lb","libra":"lb","libras":"lb",
    "l":"l","lt":"l","litro":"l","litros":"l","lts":"l",
    "ml":"ml","oz":"oz","onza":"oz","onzas":"oz",
    "u":"u","ud":"u","uds":"u","unid":"u","unids":"u","unidad":"u","unidades":"u",
}
def _norm_unit(u): return _UNIT_MAP.get((u or "").lower())

def parse_presentacion(n):
    if not n: return None
    s = n.lower()
    m = re.search(r"\b(\d+)\s*[x×]\s*([\d.,]+)\s*(kg|kgs|kilo?s?|kilogramos?|g|gr|gramos?|lb|lbs|libras?|l|lt|litros?|ml|oz|onzas?|u|ud|uds|unid(?:ades)?|unidad(?:es)?)\b", s, re.I)
    if m:
        cant, val, unit = m.group(1), m.group(2).replace(",", "."), _norm_unit(m.group(3))
        if unit: return f"{cant} x {val} {unit}"""
    m = re.search(r"\b([\d.,]+)\s*(kg|kgs|kilo?s?|kilogramos?|g|gr|gramos?|lb|lbs|libras?|l|lt|litros?|ml|oz|onzas?|u|ud|uds|unid(?:ades)?|unidad(?:es)?)\b", s, re.I)
    if m:
        val, unit = m.group(1).replace(",", "."), _norm_unit(m.group(2))
        if unit: return f"{val} {unit}"
    return None

# ===== Utilidades UberEats (para enriquecer) =====
def _abs(u):
    if not u: return None
    if u.startswith("//"): return "https:" + u
    if u.startswith("/"):  return BASE_UE + u
    return u

def _price_str(v):
    if v is None: return None
    if isinstance(v,(int,float)):
        if isinstance(v,int) and v>=1000: return f"DOP {v/100:.2f}"
        return f"DOP {float(v):.2f}"
    s = str(v).replace("\u00a0"," ").strip()
    if re.fullmatch(r"[\d\.,]+", s): return f"DOP {s}"
    return s if re.search(r"\bDOP\b|\bRD\$", s, re.I) else f"DOP {s}"

def _walk_sections(obj, section_title=None):
    out=[]
    if isinstance(obj, dict):
        std = obj.get("standardItemsPayload") or obj.get("standardItems") or {}
        title_obj = std.get("title") or obj.get("title")
        title = (title_obj.get("text") if isinstance(title_obj, dict) else (title_obj or "")) or section_title
        items = std.get("catalogItems") or std.get("items") or obj.get("items") or []
        if isinstance(items, dict): items = list(items.values())
        for it in items:
            if not isinstance(it, dict): continue
            name  = (it.get("title") or it.get("name") or it.get("itemName") or "").strip()
            price = _price_str(it.get("price") or it.get("priceTagline") or it.get("displayPrice"))
            img   = _abs(it.get("imageUrl") or it.get("imageUrlPrimary") or it.get("image"))
            uid   = it.get("uuid") or it.get("itemUuid") or it.get("id")
            if name and price:
                out.append({"nombre":name,"precio":price,"image_url":img,"categoria":title,"product_url":None if not uid else None})
        for v in obj.values(): out += _walk_sections(v, section_title=title or section_title)
    elif isinstance(obj, list):
        for v in obj: out += _walk_sections(v, section_title=section_title)
    return out

def get_exact_from_store(tienda):
    key=f"exact::{tienda}"; cached=_cache_get_smart(key)
    if cached is not None: return cached
    url = STORE_URLS.get(tienda);  exact=[]
    if not url: return exact
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = (browser.new_context(storage_state="cookies_ubereats.json")
               if os.path.exists("cookies_ubereats.json") else browser.new_context())
        page = ctx.new_page()
        captured=[]
        def on_resp(resp):
            u=resp.url
            if any(k in u for k in ("getCatalogPresentation","getCatalogPresentationV2","/getStore","/getStoreV1","/menu")):
                try:
                    if "application/json" in (resp.headers.get("content-type") or ""):
                        captured.append(resp.json())
                except Exception: pass
        page.on("response", on_resp)
        page.goto(url, timeout=120000, wait_until="domcontentloaded")
        page.wait_for_load_state("networkidle"); page.wait_for_timeout(1200)
        for blob in captured: exact.extend(_walk_sections(blob))
        browser.close()
    for it in exact:
        if not it.get("product_url"): it["product_url"]=None
    seen=set(); out=[]
    for it in exact:
        k=(it["nombre"], it["precio"], it.get("product_url"))
        if k not in seen: seen.add(k); out.append(it)
    _cache_set_smart(key,out,"exact"); return out

def enriquecer_por_tienda(tienda, items):
    try:
        exact = get_exact_from_store(tienda)
        idx={}
        for e in exact:
            k=(limpiar_nombre(e["nombre"]).lower(), parse_precio(e["precio"]))
            if k not in idx: idx[k]=e
        enriched=[]
        for it in items:
            nombre=(it.get("nombre") or it.get("nombre_raw") or "")
            precio_src=(it.get("precio_num") if it.get("precio_num") not in (None, "") else
                        (it.get("precio") or it.get("precio_raw") or it.get("price") or ""))
            key=(limpiar_nombre(nombre).lower(), parse_precio(precio_src))
            extra=idx.get(key)
            if extra:
                it.setdefault("product_url", extra.get("product_url"))
                it.setdefault("url", extra.get("product_url"))
                it.setdefault("image_url", extra.get("image_url"))
                it.setdefault("categoria", extra.get("categoria"))
            enriched.append(it)
        return enriched
    except Exception:
        return items

def _stable_store_id(item):  return item.get("store_uuid") or item.get("store_slug") or item.get("tienda")
def _stable_product_id(item):return item.get("product_uuid") or item.get("sku_ext") or item.get("nombre") or item.get("nombre_raw")

def _dedup_por_id(items):
    best={}
    for x in items:
        sid=_stable_store_id(x); pid=_stable_product_id(x)
        key=("id",sid,pid) if (sid and pid) else ("fallback",x.get("tienda"),x.get("nombre"),x.get("precio_num"))
        prev=best.get(key)
        prevp = prev["precio_num"] if prev and prev.get("precio_num") is not None else float("inf")
        curp  = x["precio_num"] if x.get("precio_num") is not None else float("inf")
        if (prev is None) or (curp < prevp): best[key]=x
    return list(best.values())

def normalizar_item(tienda, item):
    nombre_raw=(item.get("nombre") or "").strip()

    if item.get("precio_num") not in (None, ""):
        precio_src = item.get("precio_num")
    elif item.get("precio") not in (None, ""):
        precio_src = item.get("precio")
    elif item.get("precio_raw") not in (None, ""):
        precio_src = item.get("precio_raw")
    elif item.get("price") not in (None, ""):
        precio_src = item.get("price")
    else:
        precio_src = ""

    product_url=item.get("product_url") or item.get("url") or None
    image_url=item.get("image_url") or None
    categoria=item.get("categoria") or None
    store_id=_stable_store_id(item)
    product_id=_stable_product_id(item)
    nombre_norm=limpiar_nombre(nombre_raw)

    out={
        "tienda":tienda,
        "nombre_raw":nombre_raw,
        "precio_raw":precio_src,
        "nombre":nombre_norm,
        "presentacion":parse_presentacion(nombre_norm),
        "precio_num":parse_precio(precio_src),
        "moneda":"DOP",
        "url":product_url,
        "image_url":image_url,
        "categoria":categoria,
        "store_id":store_id,
        "product_id":product_id,
        "dedup_key": f"{store_id}::{product_id}" if store_id and product_id else None,
    }
    for k in ("store_slug","store_uuid","product_uuid","sku_ext","presentation","quantity_base","unit_measure",
              "availability","is_sold_out","is_promo","price_regular","currency"):
        if k in item: out[k]=item.get(k)
    return out

def _format_money(v):
    try:
        return f"DOP {float(v):.2f}"
    except Exception:
        return f"DOP {v}"

# ---- Formateo "bonito" para vista tipo catálogo ----
def _to_basic_view(item):
    """
    Vista básica: ahora incluye SIEMPRE el número puro `precio_num`
    además del string formateado `precio` para no romper nada.
    """
    num = item.get("precio_num")
    if num is None:
        num = parse_precio(item.get("precio") or item.get("price") or item.get("precio_raw"))

    return {
        "categoria": item.get("categoria"),
        "image_url": item.get("image_url"),
        "nombre": item.get("nombre") or item.get("nombre_raw"),
        "precio_num": num,
        "precio": (_format_money(num) if num is not None else None),
        "url": item.get("url") or item.get("product_url")
    }

def _limit_list(lst, n):
    try:
        n = int(n)
        if n > 0:
            return lst[:n]
    except Exception:
        pass
    return lst

def _fetch_tienda(fn, tienda):
    try:
        resp=fn(); data=resp.get_json(force=True)
        data=enriquecer_por_tienda(tienda,data)
        data=[normalizar_item(tienda,x) for x in data if x]
        data=_dedup_por_id(data)
        return data, None
    except Exception as e:
        return [], str(e)

def fetch_todas():
    todos, errores=[], {}
    for nombre, fn in [("Sirena",sirena_rt),("Olé",ole_rt),("Carrefour",carrefour_rt),("Plaza Lama",plazalama_rt)]:
        key=f"productos::{nombre}"
        data=_cache_get_smart(key)
        if data is None:
            try:
                resp=fn(); items=resp.get_json(force=True)
                items=enriquecer_por_tienda(nombre, items)
                data=[normalizar_item(nombre,x) for x in items if x]
                data=_dedup_por_id(data); _cache_set_smart(key,data,"productos")
            except Exception as e:
                data, errores[nombre]=[], str(e)
        todos += data
    return todos, errores

# ====================== OLLAMA / CHAT ======================
def _call_ollama_chat(messages, model=None, timeout=60):
    model = model or OLLAMA_MODEL
    payload = {"model": model, "messages": messages, "stream": False}
    r = requests.post(f"{OLLAMA_URL}/api/chat", json=payload, timeout=timeout)
    r.raise_for_status()
    data = r.json()
    return (data.get("message") or {}).get("content", "")

_CHAT_STOPWORDS = set((
    "hola","buenos","buenas","dias","días","tardes","noches","por","favor","porfa","gracias","de","del","la","el","los","las","un","una","en","para","con","al",
    "que","qué","cual","cuál","cuales","cuáles","quien","quién","donde","dónde","como","cómo","cuando","cuándo","porque","porqué","o","y","si","es","esta","está","este","estos","estas",
    "precio","precios","coste","costo","cuesta","vale","barato","barata","baratos","baratas","mejor","mejores","oferta","ofertas","comparar","comparación","comparacion",
    "presentacion","presentación","supermercado","supermercados","tienda","tiendas",
    "quiero","necesito","busco","buscar","podrias","podrías","ayuda","ayudar","dame","indica","muéstrame","muestrame"
))

_SIZE_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(libras?|lbs?|lb|kilos?|kilogramos?|kg|gramos?|gr|g|litros?|lts?|lt|l|mililitros?|ml|onzas?|oz|fl\s*oz|unidades?|unidad|ud|u)\b",
    re.IGNORECASE
)

def _extract_query_bits(text: str):
    if not text:
        return "", None, None
    s = re.sub(r"\s+", " ", str(text).lower()).strip()
    size_val, size_unit = None, None
    def _norm_unit2(u):
        u = u.lower().replace(" ", "")
        return _UNIT_MAP.get(u, u)
    m = _SIZE_RE.search(s)
    if m:
        raw_val = m.group(1).replace(",", ".")
        try:
            size_val = int(float(raw_val))
        except Exception:
            size_val = None
        size_unit = _norm_unit2(m.group(2) or "")
        s = (s[:m.start()] + " " + s[m.end():]).strip()
    toks = [t for t in re.split(r"[^a-záéíóúüñ0-9]+", s) if t]
    toks = [t for t in toks if t not in _CHAT_STOPWORDS]
    query = " ".join(toks).strip()
    return query, size_val, size_unit

def _filter_by_size(grupos, size_val, size_unit):
    if not (size_val and size_unit):
        return grupos
    want_num = str(size_val)
    want_unit = size_unit.lower()
    def ok(g):
        pres = (g.get("presentacion") or g.get("producto") or "").lower()
        return (want_num in pres) and (want_unit in pres)
    filtered = [g for g in grupos if ok(g)]
    return filtered or grupos

def _best_items_from_grupos(grupos, topn=3):
    items = []
    for g in grupos:
        mj = g.get("mejor")
        if not mj or mj.get("precio_num") is None:
            continue
        items.append({
            "tienda": mj.get("tienda"),
            "precio_num": float(mj["precio_num"]),
            "precio": _format_money(mj["precio_num"]),
            "presentacion": g.get("presentacion"),
            "producto": g.get("producto"),
        })
    items.sort(key=lambda x: x["precio_num"])
    return items[:topn]

def _first_db_hit(queries, stores_csv):
    for q_try in [q for q in queries if q]:
        grupos, errores, meta = comparar_db_fast_optimized(q_try, limit=40, sort="price_asc", stores_csv=stores_csv)
        if any(g.get("mejor") and g["mejor"].get("precio_num") is not None for g in grupos):
            return grupos, errores, meta, q_try
    return [], {}, {}, None

# ====== Utilidades de fecha/localización (RD) ======
_MESES_ES = ["enero","febrero","marzo","abril","mayo","junio",
             "julio","agosto","septiembre","octubre","noviembre","diciembre"]

def _fecha_hoy_rd():
    now = datetime.now()  # usa hora del sistema
    return f"{now.day:02d} de {_MESES_ES[now.month-1]} de {now.year}"

def _system_prompt_rd(hoy_txt, user_msg):
    # Instrucciones estrictas para el LLM
    return (
        "Eres el asistente del **Comparador de Precios** para República Dominicana.\n"
        f"Hoy es {hoy_txt}. Responde **siempre en DOP** y con **contexto de República Dominicana**.\n"
        "No cites ni compares con otros países (Venezuela, México, Colombia, USA, etc.) "
        "ni uses otras monedas, **a menos que el usuario lo pida explícitamente**.\n"
        "Si no hay datos confiables para RD, dilo claramente sin inventar cifras.\n"
        "Sé breve y útil."
    )

# ====== Endpoint de chat con fecha RD y bloqueo de países/monedas ajenas ======
@app.route("/chat", methods=["POST"])
def chat():
    body = request.get_json(silent=True) or {}
    user_msg = (body.get("message") or "").strip()
    if not user_msg:
        return jsonify({"ok": False, "error": "mensaje vacío"}), 400

    history = body.get("history") or []
    model   = (body.get("model") or OLLAMA_MODEL)
    stores_csv = body.get("stores") or "Olé,Carrefour,Plaza Lama,Sirena"

    # --------- Ruta especializada si la pregunta es de precios ---------
    is_pricey = bool(re.search(r"(precio|barat|compar|tienda|supermercad|canasta|cu[aá]nt|d[oó]nde)", user_msg, re.I))
    if is_pricey:
        q_clean, size_val, size_unit = _extract_query_bits(user_msg)
        toks = q_clean.split()
        tries = []
        if q_clean:
            tries.append(q_clean)
        if len(toks) >= 2:
            tries.append(" ".join(toks[:2])); tries.append(" ".join(toks[-2:]))
        tries += toks
        seen=set(); queries=[x for x in tries if not (x in seen or seen.add(x))]
        grupos, errores, meta, used_q = _first_db_hit(queries, stores_csv)
        grupos = _filter_by_size(grupos, size_val, size_unit)
        top = _best_items_from_grupos(grupos, topn=3)
        if top:
            mejor = top[0]
            size_txt = f" ({size_val} {size_unit})" if size_val and size_unit else ""
            alt_txt = ""
            if len(top) > 1:
                otros = [f"{it['tienda']} {it['precio']} ({it.get('presentacion') or '—'})" for it in top[1:]]
                alt_txt = "\n• Otras opciones: " + " | ".join(otros)
            reply = (
                f"Mejor precio para **{(mejor.get('producto') or used_q or '').title()}**{size_txt}:\n"
                f"• {mejor['tienda']}: {mejor['precio']} ({mejor.get('presentacion') or '—'})\n"
                f"{alt_txt}\n"
                f"_Moneda: DOP._"
            )
            return jsonify({"ok": True, "reply": reply, "from": "db",
                            "meta": {"elapsed_ms": (meta or {}).get("elapsed_ms"), "query": used_q}})
        tips = []
        if size_val and size_unit:
            tips.append(f"prueba sin el tamaño ({size_val} {size_unit}) o con otra unidad equivalente")
        tips.append("escribe el nombre exacto del producto o marca (ej: 'plátano maduro')")
        return jsonify({"ok": True, "reply": "No encontré coincidencias en la base de datos. " + " · ".join(tips) + ".", "from": "db", "errores": errores})

    # --------- Small-talk / general, pero SIEMPRE RD + fecha de hoy ---------
    hoy_txt = _fecha_hoy_rd()
    sys_msg = _system_prompt_rd(hoy_txt, user_msg)

    messages = [{"role": "system", "content": sys_msg}]
    for m in history[-10:]:
        if isinstance(m, dict) and "role" in m and "content" in m:
            messages.append({"role": m["role"], "content": str(m["content"])})
    messages.append({"role": "user", "content": user_msg})

    try:
        answer = _call_ollama_chat(messages, model=model)

        # Guardas mínimas por si el modelo desobedece (usuario NO lo pidió)
        if not re.search(r"\b(venezuela|méxico|mexico|colombia|argentina|chile|per[uú]|españa|usa|usd)\b", user_msg, re.I):
            if re.search(r"\b(venezuela|méxico|mexico|colombia|argentina|chile|per[uú]|españa|usa)\b", answer, re.I):
                answer = "Contexto ajustado a República Dominicana."

        # Enforce moneda visual rápida si el modelo puso '$'
        answer = re.sub(r"(?<![A-Z])\$ ?(?=\d)", "DOP ", answer)

        return jsonify({"ok": True, "reply": answer, "model": model, "from": "ollama",
                        "meta": {"today_rd": hoy_txt}})
    except Exception as e:
        # Mantener tu comportamiento original (500) para este main
        return jsonify({"ok": False, "error": str(e)}), 500

# ---------- DB FAST PATH (SP) + micro-cache ----------
def comparar_db_fast_optimized(q: str, limit: int, sort: str, stores_csv: str):
    q_normalized = (q or "").strip().lower()
    cache_key = f"sp::{hash(q_normalized)}|{limit}|{sort}|{hash(stores_csv)}"
    cached = _cache_get_smart(cache_key)
    if cached is not None:
        return cached["grupos"], cached["errores"], cached["meta"]
    grupos, errores = [], {}
    try:
        rows, meta = repo.exec_sp_comparar(q_normalized or "", int(limit or 0), (sort or "price_asc").lower(), stores_csv)
        grupos = []
        for d in rows:
            grupos.append({
                "producto": d.get("producto"),
                "presentacion": d.get("presentacion"),
                "mejor": {
                    "tienda": d.get("mejor_tienda"),
                    "precio_num": float(d["mejor_precio_num"]) if d.get("mejor_precio_num") is not None else None,
                    "precio_raw": d.get("mejor_precio_raw"),
                    "nombre": d.get("producto"),
                    "categoria": d.get("mejor_categoria"),
                    "image_url": d.get("mejor_image_url"),
                },
                "opciones": {}
            })
        qt = "search_empty" if not q_normalized else ("search_common" if len(q_normalized) < 5 else "search_specific")
        payload = {"grupos": grupos, "errores": errores, "meta": meta}
        _cache_set_smart(cache_key, payload, qt)
        return grupos, errores, meta
    except Exception as e:
        for key in list(_CACHE.keys()):
            if key.startswith(f"sp::{hash(q_normalized)}"):
                stale_data = _CACHE[key]["data"]
                print(f"⚠️ DB error, usando cache stale: {e}")
                return stale_data["grupos"], {"db_error": str(e)}, stale_data.get("meta", {})
        print(f"❌ Error en consulta DB: {e}")
        return [], {"db_error": str(e)}, {"error": True, "message": "Base de datos no disponible"}

def comparar_db_fast(q: str, limit: int, sort: str, stores_csv: str):
    return comparar_db_fast_optimized(q, limit, sort, stores_csv)

# ============ ENDPOINTS ============
@app.route("/")
def index():
    return jsonify({
        "mensaje":"🛒 API Comparador Optimizada (DB Only)",
        "endpoints":{
            "GET /productos/sirena": "/productos/sirena",
            "GET /productos/ole": "/productos/ole",
            "GET /productos/carrefour": "/productos/carrefour",
            "GET /productos/plazalama": "/productos/plazalama",
            "GET /buscar?q=arroz": "/buscar?q=arroz",
            "GET /comparar?q=arroz": "/comparar?q=arroz",
            "POST /canasta": "/canasta  body=[{q,cantidad}]",
            "health":"/health",
            "metrics":"/metrics",
            "ingestar":"/ingestar",
            "diag por tienda":"/diag/store/<store>"
        },
        "version": "2.3-db-only"
    })

@app.route("/health")
def health():
    return jsonify({"ok": True, "cache_entries": len(_CACHE), "source": "database"})

@app.route("/metrics")
def metrics():
    cache_stats = {
        "total_entries": len(_CACHE),
        "cache_types": {},
        "oldest_entry": None,
        "memory_usage_mb": len(str(_CACHE)) / (1024 * 1024)
    }
    if _CACHE:
        for entry in _CACHE.values():
            cache_type = entry.get("type", "unknown")
            cache_stats["cache_types"][cache_type] = cache_stats["cache_types"].get(cache_type, 0) + 1
        oldest = min(_CACHE.values(), key=lambda x: x["ts"])
        cache_stats["oldest_entry"] = time() - oldest["ts"]
    return jsonify({
        "status": "healthy",
        "cache": cache_stats,
        "uptime_seconds": time() - app.start_time if hasattr(app, 'start_time') else 0,
        "default_source": "database"
    })

@app.route("/buscar")
def buscar():
    q = request.args.get("q") or ""
    limit = min(int(request.args.get("limit", "20") or 20), 100)
    sort = (request.args.get("sort") or "price_asc").lower()
    stores_csv = request.args.get("stores", "Olé,Carrefour,Plaza Lama,Sirena")
    grupos, errores, meta = comparar_db_fast_optimized(q, limit, sort, stores_csv)
    resultados = []
    for grupo in grupos:
        if grupo["mejor"]:
            mejor = grupo["mejor"]
            resultados.append({
                "tienda": mejor["tienda"],
                "nombre": mejor["nombre"],
                "precio_raw": mejor["precio_raw"],
                "precio_num": mejor["precio_num"],
                "presentacion": grupo["presentacion"],
                "moneda": "DOP",
                "url": mejor.get("url"),
                "image_url": mejor.get("image_url"),
                "categoria": mejor.get("categoria"),
            })
    return jsonify({
        "query": q or None,
        "limit": limit,
        "sort": sort,
        "resultados": resultados,
        "errores": errores,
        "total_found": len(resultados),
        "meta": meta
    })

@app.route("/comparar")
def comparar():
    q = (request.args.get("q") or "").strip().lower()
    limit = min(int(request.args.get("limit", "20") or 20), 100)
    offset = int(request.args.get("offset", "0") or 0)
    sort = (request.args.get("sort") or "price_asc").lower()
    stores_csv = request.args.get("stores", "Olé,Carrefour,Plaza Lama,Sirena")
    grupos, errores, meta = comparar_db_fast_optimized(q, limit + offset, sort, stores_csv)
    if offset > 0:
        grupos = grupos[offset:offset + limit]
    else:
        grupos = grupos[:limit]
    meta.update({"limit": limit, "offset": offset, "has_more": len(grupos) == limit, "source": "database"})
    return jsonify({"query": q or None, "limit": limit, "offset": offset, "sort": sort, "grupos": grupos, "errores": errores, "meta": meta})

# --------- RUTA /productos/<store> ----------
@app.route("/productos/<store>")
def productos_store(store):
    store_lc = (store or "").strip().lower()
    scrapers = {
        "sirena": sirena_rt,
        "ole": ole_rt, "olé": ole_rt,
        "carrefour": carrefour_rt,
        "plazalama": plazalama_rt, "plaza-lama": plazalama_rt
    }
    fn = scrapers.get(store_lc)
    if not fn:
        return jsonify({"ok": False, "error": "store_not_supported"}), 404

    # flags opcionales
    norm   = (request.args.get("norm", "1").lower() in ("1","true","yes","y","on"))
    pretty = (request.args.get("pretty", "0").lower() in ("1","true","yes","y","on"))
    view   = (request.args.get("view", "basic").lower())
    limit  = request.args.get("limit")

    tienda_nom = "Olé" if store_lc in ("ole","olé") else ("Plaza Lama" if "plaza" in store_lc else store.capitalize())
    raw = fn().get_json(force=True)
    data = enriquecer_por_tienda(tienda_nom, raw)

    if norm:
        data = [normalizar_item(tienda_nom, x) for x in data if x]
        data = _dedup_por_id(data)

    if view == "basic":
        data = [_to_basic_view(x) for x in data]
    data = _limit_list(data, limit)

    if pretty or view == "basic":
        return app.response_class(json.dumps(data, ensure_ascii=False, indent=2), mimetype="application/json")
    return jsonify(data)

# ----------------- CANASTA -----------------
@app.route("/canasta", methods=["POST"])
def canasta():
    body = request.get_json(silent=True) or []
    pedidos = [{
        "q": (x.get("q") or x.get("nombre") or "").strip(),
        "cantidad": max(int(x.get("cantidad") or 1), 1)
    } for x in body if x]
    tiendas = TIENDAS
    totales = {t: {"total": 0.0, "faltantes": 0, "detalle": []} for t in tiendas}

    def _fallback_token(q: str) -> str:
        toks = [w for w in re.split(r"\s+", (q or "").lower()) if w]
        return toks[0] if toks else q

    for ped in pedidos:
        q_raw = ped["q"]
        q_norm = (q_raw or "").lower()
        qty = ped["cantidad"]
        for tienda in tiendas:
            grupos, _, _ = comparar_db_fast_optimized(q_norm, 3, "price_asc", tienda)
            if not grupos:
                anchor = _fallback_token(q_norm)
                if anchor and anchor != q_norm:
                    grupos, _, _ = comparar_db_fast_optimized(anchor, 3, "price_asc", tienda)
            if grupos and grupos[0].get("mejor") and grupos[0]["mejor"].get("precio_num") is not None:
                g = grupos[0]; m = g["mejor"]
                unit = float(m["precio_num"]); sub = unit * qty
                totales[tienda]["total"] += sub
                totales[tienda]["detalle"].append({
                    "q": q_raw, "cantidad": qty, "precio_unit": unit, "subtotal": sub,
                    "match": g.get("producto"), "url": m.get("url"),
                    "image_url": m.get("image_url"), "categoria": m.get("categoria")
                })
            else:
                totales[tienda]["faltantes"] += 1
                totales[tienda]["detalle"].append({"q": q_raw, "cantidad": qty, "precio_unit": None, "subtotal": None})

    rec_store = min(tiendas, key=lambda t: (totales[t]["faltantes"], totales[t]["total"]))
    recomendacion = {"tienda": rec_store, **totales[rec_store]}
    return jsonify({"pedidos": pedidos, "tiendas": totales, "recomendacion": recomendacion, "errores": {}})

# ---- Ingesta snapshot reutilizable (sin hilos) ----
def do_ingesta_snapshot():
    items, errs = fetch_todas()

    por_tienda = {"Sirena": 0, "Olé": 0, "Carrefour": 0, "Plaza Lama": 0}
    rows = []
    # UTC naive (compatible con datetime2(0))
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    for it in items:
        if it.get("precio_num") is None:
            continue
        por_tienda[it.get("tienda", "???")] = por_tienda.get(it.get("tienda", "???"), 0) + 1

        qty = it.get("quantity_base"); unit = it.get("unit_measure")
        if qty is None or unit is None:
            try:
                qb, ub = presentacion_a_base(it.get("presentacion")); qty = qty or qb; unit = unit or ub
            except Exception:
                pass

        try:
            keys = compute_keys(it)
            store_key = keys.get("store_key"); product_key = keys.get("product_key")
        except Exception:
            store_key = it.get("store_id") or it.get("store_slug") or it["tienda"]
            pk_name = (it.get("nombre") or "").strip().lower()
            pk_pres = ((it.get("presentacion") or "")).strip().lower()
            if not pk_pres and it.get("quantity_base") and it.get("unit_measure"):
                pk_pres = f"{it['quantity_base']} {str(it['unit_measure']).lower()}"
            product_key = f"{pk_name}|{pk_pres}".strip("|")

        rows.append({
            "store_name": it["tienda"], "store_key": store_key, "store_slug": it.get("store_slug"),
            "product_key": product_key, "product_uuid": it.get("product_uuid"), "sku_ext": it.get("sku_ext"),
            "name": it["nombre"], "name_raw": it["nombre_raw"], "presentation": it.get("presentacion"),
            "quantity_base": qty, "unit_measure": unit, "category": it.get("categoria"),
            "image_url": it.get("image_url"), "product_url": it.get("url"),
            "price": it["precio_num"], "currency": it.get("moneda") or "DOP", "captured_at": now_utc,
            "is_sold_out": it.get("is_sold_out"), "availability": it.get("availability"),
            "is_promo": it.get("is_promo"), "price_regular": it.get("price_regular"),
        })

    before = len(rows)
    dedup = {}
    for r in rows:
        key = (r["store_key"], r["product_key"])
        prev = dedup.get(key)
        if prev is None or (r.get("price") is not None and (prev.get("price") is None or r["price"] < prev["price"])):
            dedup[key] = r
    rows = list(dedup.values())

    stats = {
        "normalizados_total": len(rows),
        "normalizados_por_tienda": por_tienda,
        "dedup_desde": before,
        "dedup_final": len(rows),
        "errores_scraping": errs,
        "inserted_products": None,
        "updated_products": None,
        "inserted_snapshots": None,
    }

    try:
        result = repo.upsert_products_and_prices(rows)
        if isinstance(result, dict):
            stats["inserted_products"] = result.get("inserted_products")
            stats["updated_products"] = result.get("updated_products")
            stats["inserted_snapshots"] = result.get("inserted_snapshots")
    except pyodbc.Error as e:
        msg = str(e)
        if "2627" in msg or "2601" in msg:
            stats["db_warning"] = msg
        else:
            raise

    _CACHE.clear()
    return stats

# ---- Ingesta en background ----
def _ingesta_inicial_bg():
    with app.app_context():
        try:
            print("🚚 Ingestando snapshot inicial...")
            stats = do_ingesta_snapshot()
            print(
                "✅ Snapshot: "
                f"total={stats['normalizados_total']} "
                f"(Sirena={stats['normalizados_por_tienda'].get('Sirena',0)} | "
                f"Olé={stats['normalizados_por_tienda'].get('Olé',0)} | "
                f"Carrefour={stats['normalizados_por_tienda'].get('Carrefour',0)} | "
                f"PlazaLama={stats['normalizados_por_tienda'].get('Plaza Lama',0)}) "
                f"| ins_prods={stats['inserted_products']} upd_prods={stats['updated_products']} "
                f"| ins_snaps={stats['inserted_snapshots']}"
            )
            if stats["errores_scraping"]:
                print(f"⚠️ Errores scraping: {stats['errores_scraping']}")
        except Exception as e:
            print(f"⚠️ Ingesta inicial fallida: {e}")

# ---- Endpoint manual para disparar ingesta ----
@app.route("/ingestar", methods=["POST", "GET"])
def trigger_ingesta():
    try:
        stats = do_ingesta_snapshot()
        return jsonify({"ok": True, "stats": stats})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

# ---- Diagnóstico rápido de scraper ----
@app.route("/diag/store/<store>")
def diag_store(store):
    store_lc = (store or "").strip().lower()
    scrapers = {
        "sirena": sirena_rt,
        "ole": ole_rt, "olé": ole_rt,
        "carrefour": carrefour_rt,
        "plazalama": plazalama_rt, "plaza-lama": plazalama_rt
    }
    fn = scrapers.get(store_lc)
    if not fn:
        return jsonify({"ok": False, "error": "store_not_supported"}), 404
    tienda_nom = "Olé" if store_lc in ("ole","olé") else ("Plaza Lama" if "plaza" in store_lc else store.capitalize())
    raw = fn().get_json(force=True)

    def _p(v):
        if v is None: return None
        n = parse_precio(v)
        if n is None and isinstance(v, (int, float)): n = float(v)
        return n

    total = len(raw)
    con_precio_campo = sum(1 for x in raw if (x.get("precio") not in (None, "")) or (x.get("precio_num") not in (None, "")) or (x.get("price") not in (None, "")))
    parseables = sum(1 for x in raw if _p(x.get("precio") or x.get("precio_num") or x.get("price")) is not None)

    norm = [normalizar_item(tienda_nom, x) for x in raw if x]
    norm_ok = sum(1 for y in norm if y.get("precio_num") is not None)
    norm_sample = [y for y in norm[:3]]

    return jsonify({
        "ok": True,
        "store": tienda_nom,
        "raw_total": total,
        "raw_con_precio_campo": con_precio_campo,
        "raw_parseables": parseables,
        "normalizados_total": len(norm),
        "normalizados_con_precio": norm_ok,
        "sample": norm_sample
    })

# ---- Limpieza periódica de cache ----
def _periodic_cleanup():
    import time as _t
    while True:
        _t.sleep(600)
        try:
            _cleanup_cache()
        except Exception as e:
            print(f"⚠️ Error en limpieza de cache: {e}")

# ---- Arranque ----
if __name__ == "__main__":
    app.start_time = time()
    print("✅ API EN EJECUCIÓN CON OPTIMIZACIONES")
    print(f"📊 Fuente por defecto: {DEFAULT_SOURCE}")
    print(f"🗂️ Cache inteligente activado")
    print(f"⚡ Compresión HTTP: {'✅' if HAS_COMPRESS else '❌'}")

    import threading
    threading.Thread(target=_periodic_cleanup, daemon=True).start()
    print("🧹 Thread de limpieza de cache iniciado")

    if os.getenv("DISABLE_BG_INGEST") not in {"1", "true", "yes", "y", "si", "sí"}:
        Thread(target=_ingesta_inicial_bg, daemon=True).start()
        print("🚚 Ingesta inicial programada")
    else:
        print("🚫 Ingesta inicial desactivada por variable de entorno")

    # Evitar issues de Werkzeug en Windows
    os.environ.pop("WERKZEUG_SERVER_FD", None)
    os.environ.pop("WERKZEUG_RUN_MAIN", None)

    app.run(host="127.0.0.1", port=5000, debug=False, use_reloader=False)


