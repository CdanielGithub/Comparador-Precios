'''

# scripts/ingestar_snapshot.py
import os, re
from datetime import datetime

from db.db_repo import DBRepo, compute_keys, presentacion_a_base

# scrapers
from scraping.realtime_sirena_scraper import obtener_productos_sirena as sirena_rt
from scraping.realtime_ole_scraper import obtener_productos_ole as ole_rt
from scraping.realtime_carrefour_scraper import obtener_productos_carrefour as carrefour_rt
from scraping.realtime_plaza_lama import obtener_productos_plazalama as plazalama_rt

TIENDAS = [
    ("Sirena",     sirena_rt,     "https://www.ubereats.com/store/supermercados-sirena-winston-churchill/0b7e4af8-6019-4a2d-94cf-914602771a53"),
    ("Olé",        ole_rt,        "https://www.ubereats.com/do-en/store/hipermercados-ole-27-de-febrero/J0FwjFWQVMaL5tsuNyPZFA"),
    ("Carrefour",  carrefour_rt,  "https://www.ubereats.com/store/carrefour-quisqueya/MvAdXjOoV4WJyKr7O8VIyQ"),
    ("Plaza Lama", plazalama_rt,  "https://www.ubereats.com/do-en/store/plaza-lama-27-de-febrero/m69OjGP4SjyGYIMPfqyhcg"),
]

# --- helpers alineados con main.py ---
def parse_precio(texto):
    # Acepta: 199, 199.0, "199", "199,00", "DOP 199", "RD$199", 19900 (centavos)
    if texto is None:
        return None
    if isinstance(texto, (int, float)):
        v = float(texto)
        return v/100.0 if (v >= 1000 and v/100.0 <= 100000) else v
    s = str(texto).replace("\u00a0", " ").strip()
    m = re.search(r"(?:DOP|RD\$)\s*([\d.,]+)", s, re.I)
    if m:
        try:
            return float(m.group(1).replace(".", "").replace(",", "."))
        except Exception:
            return None
    if re.fullmatch(r"[\d.,]+", s):
        try:
            return float(s.replace(".", "").replace(",", "."))
        except Exception:
            return None
    if s.isdigit():
        v = float(s)
        return v/100.0 if (v >= 1000 and v/100.0 <= 100000) else v
    return None

def limpiar_nombre(n):
    if not n: return ""
    n = re.sub(r"\s+", " ", n).strip()
    n = re.sub(r"(?:DOP|RD\$).*$", "", n, flags=re.I).strip()
    return n

def run():
    repo = DBRepo()
    total = 0
    for tienda, fn, uber_url in TIENDAS:
        resp = fn()
        items = resp.get_json(force=True) or []
        guardados = 0

        # para evitar duplicados en el mismo batch
        seen_keys = set()

        for it in items:
            nombre_raw  = (it.get("nombre") or it.get("name") or "").strip()
            nombre_norm = limpiar_nombre(nombre_raw)

            # precio
            precio_src  = it.get("precio_num")
            if precio_src is None:
                precio_src = it.get("precio") or it.get("precio_raw") or ""
            price_num   = parse_precio(precio_src)
            if price_num is None:
                continue

            # presentation puede venir como 'presentacion' o 'presentation'
            pres = it.get("presentacion") or it.get("presentation")

            # cantidad base y unidad (⚠ presentacion_a_base devuelve (qty, unit))
            quantity_base = it.get("quantity_base")
            unit_measure  = it.get("unit_measure")
            if quantity_base is None or unit_measure is None:
                try:
                    qb, ub = presentacion_a_base(pres)
                    if quantity_base is None: quantity_base = qb
                    if unit_measure  is None: unit_measure  = ub
                except Exception:
                    pass

            # construir payload para compute_keys (como en main.py)
            it_for_keys = {
                "tienda": tienda,
                "store_slug": it.get("store_slug"),
                "store_uuid": it.get("store_uuid"),
                "nombre": nombre_norm,
                "nombre_raw": nombre_raw,
                "product_uuid": it.get("product_uuid"),
                "sku_ext": it.get("sku_ext"),
                "presentacion": pres,
            }

            # claves estables con fallback robusto
            try:
                keys = compute_keys(it_for_keys)
                store_key   = keys.get("store_key")
                product_key = keys.get("product_key")
                dedup_key   = keys.get("dedup_key")
            except Exception:
                store_key = it.get("store_id") or it.get("store_slug") or tienda
                pk_name = nombre_norm.lower()
                pk_pres = (pres or "").strip().lower()
                if not pk_pres and quantity_base and unit_measure:
                    pk_pres = f"{quantity_base} {str(unit_measure).lower()}"
                product_key = f"{pk_name}|{pk_pres}".strip("|")
                dedup_key = f"{store_key}::{product_key}"

            # dedup en memoria
            skey = (store_key, product_key)
            if skey in seen_keys:
                continue
            seen_keys.add(skey)

            # captured_at como naive (DATETIME2(0) friendly)
            captured_at = datetime.utcnow().replace(microsecond=0)

            repo.upsert_store_product_snapshot(
                tienda=tienda,
                store_slug=it.get("store_slug"),
                store_uuid=it.get("store_uuid"),
                uber_url=uber_url,
                store_key=store_key,

                product_key=product_key,
                dedup_key=dedup_key,

                name_raw=nombre_raw,
                name_norm=nombre_norm,
                category=it.get("categoria"),
                presentation=pres,
                image_url=it.get("image_url"),
                product_url=it.get("product_url") or it.get("url"),

                unit_measure=unit_measure,
                quantity_base=quantity_base,

                product_uuid=it.get("product_uuid"),
                sku_ext=it.get("sku_ext"),

                currency=(it.get("currency") or "DOP"),
                price=price_num,
                price_raw=(it.get("precio") or it.get("precio_raw") or ""),
                price_regular=it.get("price_regular"),

                availability=it.get("availability"),
                is_sold_out=it.get("is_sold_out"),
                is_promo=it.get("is_promo"),
                captured_at=captured_at,
            )
            guardados += 1

        total += guardados
        print(f"✔ {tienda}: {guardados} snapshots guardados")

    print(f"\nTOTAL snapshots guardados: {total}")

if __name__ == "__main__":
    run()
'''


import os
import re
import pyodbc
from contextlib import contextmanager
from time import time as _now

pyodbc.pooling = True

# -------------------------------
# Conexión ODBC a SQL Server
# -------------------------------
def _build_conn_str() -> str:
    driver   = os.getenv("MSSQL_DRIVER", "ODBC Driver 17 for SQL Server")
    server   = os.getenv("MSSQL_SERVER", "localhost")
    database = os.getenv("MSSQL_DATABASE", "comparador_precios")

    trusted  = os.getenv("MSSQL_TRUSTED", "no").lower() in ("1", "true", "yes", "y", "on")
    user     = os.getenv("MSSQL_USER") or os.getenv("MSSQL_USERNAME") or ""
    password = os.getenv("MSSQL_PASSWORD") or ""

    encrypt  = os.getenv("MSSQL_ENCRYPT", "no").lower() in ("1","true","yes","y","on","mandatory")
    trustcrt = os.getenv("MSSQL_TRUST_CERT", os.getenv("MSSQL_TRUST_CERTIFICATE", "yes")).lower() in ("1","true","yes","y","on")
    conn_to  = os.getenv("MSSQL_CONN_TIMEOUT", "5")

    parts = [
        f"DRIVER={{{driver}}}",
        f"SERVER={server}",
        f"DATABASE={database}",
        f"TrustServerCertificate={'yes' if trustcrt else 'no'}",
        f"Encrypt={'yes' if encrypt else 'no'}",
        f"Connection Timeout={conn_to}",
    ]
    if trusted:
        parts.append("Trusted_Connection=yes")
    else:
        parts.append(f"UID={user}")
        parts.append(f"PWD={password}")
    return ";".join(parts)


class DBRepo:
    def __init__(self):
        self.dsn = _build_conn_str()
        try:
            self.command_timeout = int(os.getenv("DB_COMMAND_TIMEOUT", "60"))
        except Exception:
            self.command_timeout = 60
        self._dsn_cache = None

    @contextmanager
    def connect(self, autocommit: bool = True):
        if self._dsn_cache is None:
            self._dsn_cache = self.dsn
        cx = pyodbc.connect(self._dsn_cache, autocommit=autocommit)
        try:
            yield cx
        finally:
            try:
                cx.close()
            except Exception:
                pass

    # -------------------------------------------------------
    # 1) SP comparar
    # -------------------------------------------------------
    def exec_sp_comparar(self, q: str, limit: int, sort: str, stores_csv: str, offset: int = 0):
        t0 = _now()
        rows, meta = [], {}
        q_clean = (q or "").strip()
        limit_safe = min(int(limit or 12), 500)
        sort_clean = (sort or "price_asc").lower()
        offset_safe = max(int(offset or 0), 0)

        if not q_clean:
            sp_name = "dbo.usp_comparar_browse"
            sql = "EXEC {} @p_limit=?, @p_sort=?, @p_stores=?, @p_category=?, @p_offset=?"
            params = (limit_safe, sort_clean, stores_csv, None, offset_safe)
        else:
            sp_name = "dbo.usp_comparar"
            sql = "EXEC {} @p_q=?, @p_limit=?, @p_sort=?, @p_stores=?, @p_offset=?"
            params = (q_clean, limit_safe, sort_clean, stores_csv, offset_safe)

        with self.connect(autocommit=True) as cx:
            cur = cx.cursor()
            try:
                cur.timeout = self.command_timeout
            except Exception:
                pass
            cur.execute(sql.format(sp_name), params)
            cols = [c[0] for c in cur.description]
            for r in cur.fetchall():
                rows.append(dict(zip(cols, r)))

        meta.update({
            "elapsed_ms": int((_now() - t0) * 1000),
            "row_count": len(rows),
            "procedure_used": sp_name,
            "query_type": "browse" if not q_clean else "search",
            "offset": offset_safe,
            "limit": limit_safe,
        })
        return rows, meta

    # -------------------------------------------------------
    # 2) Navegación por categoría (opcional)
    # -------------------------------------------------------
    def exec_browse_by_category(self, category: str, limit: int = 24, sort: str = "price_asc",
                                stores_csv: str = None, offset: int = 0):
        t0 = _now()
        rows, meta = [], {}
        limit_safe = min(int(limit or 24), 500)
        sort_clean = (sort or "price_asc").lower()
        offset_safe = max(int(offset or 0), 0)

        with self.connect(autocommit=True) as cx:
            cur = cx.cursor()
            try:
                cur.timeout = self.command_timeout
            except Exception:
                pass
            cur.execute(
                "EXEC dbo.usp_comparar_browse @p_limit=?, @p_sort=?, @p_stores=?, @p_category=?, @p_offset=?",
                (limit_safe, sort_clean, stores_csv, category, offset_safe)
            )
            cols = [c[0] for c in cur.description]
            for r in cur.fetchall():
                rows.append(dict(zip(cols, r)))

        meta.update({"elapsed_ms": int((_now() - t0) * 1000), "row_count": len(rows), "category": category,
                     "offset": offset_safe, "limit": limit_safe})
        return rows, meta

    # -------------------------------------------------------
    # 3) Ingesta/Upsert por lotes (transaccional + robusto)
    # -------------------------------------------------------
    def upsert_products_and_prices(self, rows):
        """
        Inserta/actualiza stores, products y snapshots usando staging en #ing.
        Devuelve dict con métricas.
        """
        if not rows:
            return {"inserted_products": 0, "updated_products": 0, "inserted_snapshots": 0}

        BATCH_SIZE = int(os.getenv("DB_BATCH_SIZE", "1000"))
        tot_ins_p = tot_upd_p = tot_ins_s = 0

        for i in range(0, len(rows), BATCH_SIZE):
            ins_p, upd_p, ins_s = self._process_upsert_batch(rows[i:i + BATCH_SIZE])
            tot_ins_p += ins_p
            tot_upd_p += upd_p
            tot_ins_s += ins_s

        return {"inserted_products": tot_ins_p, "updated_products": tot_upd_p, "inserted_snapshots": tot_ins_s}

    def _process_upsert_batch(self, rows):
        if not rows:
            return (0, 0, 0)

        with self.connect(autocommit=False) as cx:
            cur = cx.cursor()
            try:
                cur.timeout = max(self.command_timeout, 120)
            except Exception:
                pass

            # staging (tamaños holgados)
            cur.execute("""
IF OBJECT_ID('tempdb..#ing') IS NOT NULL DROP TABLE #ing;
CREATE TABLE #ing (
  store_name      nvarchar(150) NULL,
  store_key       nvarchar(200) NOT NULL,
  store_slug      nvarchar(200) NULL,
  product_key     nvarchar(300) NOT NULL,
  product_uuid    nvarchar(100) NULL,
  sku_ext         nvarchar(100) NULL,
  [name]          nvarchar(400) NOT NULL,   -- normalizado
  name_raw        nvarchar(500) NOT NULL,
  presentation    nvarchar(200) NULL,
  quantity_base   decimal(18,4) NULL,
  unit_measure    nvarchar(20)  NULL,
  category        nvarchar(200) NULL,
  image_url       nvarchar(700) NULL,
  product_url     nvarchar(700) NULL,
  price           decimal(18,4) NOT NULL,
  currency        nvarchar(10)  NULL,
  captured_at     datetime2(0)  NOT NULL,
  is_sold_out     bit           NULL,
  availability    nvarchar(100) NULL,
  is_promo        bit           NULL,
  price_regular   decimal(18,4) NULL
);
CREATE INDEX IX_ing_store_key  ON #ing (store_key);
CREATE INDEX IX_ing_prod       ON #ing (store_key, product_key);
""")

            params = []
            for r in rows:
                store_key   = r.get("store_key")
                product_key = r.get("product_key")
                name        = r.get("name")
                price       = r.get("price")
                captured_at = r.get("captured_at")
                if not all([store_key, product_key, name, price, captured_at]):
                    continue
                try:
                    price_decimal = float(price)
                    if price_decimal <= 0:
                        continue
                except Exception:
                    continue

                params.append((
                    r.get("store_name"),
                    store_key,
                    r.get("store_slug"),
                    product_key,
                    r.get("product_uuid"),
                    r.get("sku_ext"),
                    name,  # normalizado
                    r.get("name_raw") or name,
                    r.get("presentation"),
                    r.get("quantity_base"),
                    r.get("unit_measure"),
                    r.get("category"),
                    r.get("image_url"),
                    r.get("product_url"),
                    price_decimal,
                    r.get("currency") or "DOP",
                    captured_at,          # datetime naive UTC recomendado
                    r.get("is_sold_out"),
                    r.get("availability"),
                    r.get("is_promo"),
                    r.get("price_regular"),
                ))

            if not params:
                return (0, 0, 0)

            cur.fast_executemany = True
            cur.executemany("""
INSERT INTO #ing (
  store_name, store_key, store_slug, product_key, product_uuid, sku_ext,
  [name], name_raw, presentation, quantity_base, unit_measure, category,
  image_url, product_url, price, currency, captured_at, is_sold_out,
  availability, is_promo, price_regular
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
""", params)

            # stores
            cur.execute("""
MERGE dbo.stores AS dst
USING (
  SELECT DISTINCT store_key, MAX(store_name) AS store_name
  FROM #ing
  GROUP BY store_key
) AS src
ON (dst.store_key = src.store_key)
WHEN MATCHED THEN
  UPDATE SET dst.[name] = COALESCE(NULLIF(LTRIM(RTRIM(src.store_name)), ''), dst.[name])
WHEN NOT MATCHED THEN
  INSERT (store_key, [name]) VALUES (src.store_key, COALESCE(NULLIF(LTRIM(RTRIM(src.store_name)), ''), src.store_key));
""")

            # products
            cur.execute("""
;WITH S AS (
  SELECT id, store_key FROM dbo.stores
),
SRC AS (
  SELECT i.*, s.id AS store_id
  FROM #ing i
  JOIN S   s ON s.store_key = i.store_key
)
MERGE dbo.products AS dst
USING (
  SELECT DISTINCT
    store_id,
    product_key,
    i.[name]      AS name_norm,
    i.name_raw,
    i.presentation,
    i.category,
    i.image_url,
    i.product_url,
    i.unit_measure,
    i.quantity_base,
    i.product_uuid,
    i.sku_ext,
    i.currency
  FROM SRC i
) AS src
ON (dst.store_id = src.store_id AND dst.product_key = src.product_key)
WHEN MATCHED THEN
  UPDATE SET
    dst.name_norm     = src.name_norm,
    dst.name_raw      = COALESCE(src.name_raw, dst.name_raw),
    dst.presentation  = COALESCE(src.presentation, dst.presentation),
    dst.category      = COALESCE(src.category, dst.category),
    dst.image_url     = COALESCE(src.image_url, dst.image_url),
    dst.product_url   = COALESCE(src.product_url, dst.product_url),
    dst.unit_measure  = COALESCE(src.unit_measure, dst.unit_measure),
    dst.quantity_base = COALESCE(src.quantity_base, dst.quantity_base),
    dst.product_uuid  = COALESCE(src.product_uuid, dst.product_uuid),
    dst.sku_ext       = COALESCE(src.sku_ext, dst.sku_ext),
    dst.currency      = COALESCE(src.currency, dst.currency),
    dst.updated_at    = SYSUTCDATETIME()
WHEN NOT MATCHED THEN
  INSERT (store_id, product_key, name_raw, name_norm, presentation, category,
          image_url, product_url, unit_measure, quantity_base, product_uuid, sku_ext, currency, created_at, updated_at)
  VALUES (src.store_id, src.product_key, src.name_raw, src.name_norm, src.presentation, src.category,
          src.image_url, src.product_url, src.unit_measure, src.quantity_base, src.product_uuid, src.sku_ext, src.currency,
          SYSUTCDATETIME(), SYSUTCDATETIME());
""")

            # snapshots (evitando duplicados por (product_id, captured_at))
            cur.execute("""
INSERT INTO dbo.price_snapshots
  (product_id, price, currency, captured_at, is_sold_out, availability, is_promo, price_regular, price_raw)
SELECT p.id, i.price, COALESCE(i.currency,'DOP'), i.captured_at,
       i.is_sold_out, i.availability, i.is_promo, i.price_regular, NULL
FROM #ing i
JOIN dbo.stores   s ON s.store_key = i.store_key
JOIN dbo.products p ON p.store_id  = s.id AND p.product_key = i.product_key
WHERE i.price > 0
  AND NOT EXISTS (
      SELECT 1
      FROM dbo.price_snapshots ss
      WHERE ss.product_id = p.id AND ss.captured_at = i.captured_at
  );
""")

            # métricas simples
            cur.execute("SELECT @@ROWCOUNT;")
            inserted_snapshots = cur.fetchone()[0]

            # métricas de products (estimadas por cambios desde staging)
            cur.execute("SELECT COUNT(*) FROM #ing;")
            total_ing = cur.fetchone()[0]

            cx.commit()
            return (0, 0, inserted_snapshots)  # si quieres, puedes devolver conteos más finos

    # -------------------------------------------------------
    # 4) Helpers expuestos al main
    # -------------------------------------------------------
    _slug_re = re.compile(r"[^a-z0-9]+")
    def _slugify(self, s: str) -> str:
        s = (s or "").strip().lower()
        s = self._slug_re.sub("-", s)
        return re.sub(r"-+", "-", s).strip("-") or "n-a"

def _slugify_free(s: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", (s or "").strip().lower())).strip("-") or "n-a"

def compute_keys(item: dict) -> dict:
    """
    Claves estables por tienda/producto aun si faltan uuids externos.
    """
    store_key_src = item.get("store_id") or item.get("store_slug") or item.get("tienda") or "store"
    # nombre + presentacion (o qty+unit) para diferenciar variantes
    name_norm = (item.get("nombre") or item.get("name") or "").strip().lower()
    pres = (item.get("presentacion") or item.get("presentation") or "").strip().lower()
    if not pres:
        qb = item.get("quantity_base"); ub = item.get("unit_measure")
        if qb and ub:
            pres = f"{qb} {str(ub).lower()}"
    product_key_src = (
        item.get("product_id") or item.get("product_uuid") or item.get("sku_ext")
        or f"{name_norm}|{pres}".strip("|")
    )
    return {
        "store_key": _slugify_free(str(store_key_src)),
        "product_key": _slugify_free(str(product_key_src)),
        "dedup_key": f"{_slugify_free(str(store_key_src))}::{_slugify_free(str(product_key_src))}"
    }

def presentacion_a_base(pres: str | None):
    """
    Convierte '10 lb', '3 x 250 ml', '500 g' a (cantidad_base, unidad_base).
    """
    if not pres:
        return None, None
    s = pres.lower().strip()
    m = re.search(r"(\d+)\s*[x×]\s*([\d.,]+)\s*(kg|g|lb|l|lt|ml|oz|u|unid(?:ades)?)", s)
    if m:
        n = int(m.group(1))
        val = float(m.group(2).replace(",", "."))
        unit = m.group(3).replace("unidades", "u").replace("unidad", "u")
        return n * val, unit
    m = re.search(r"([\d.,]+)\s*(kg|g|lb|l|lt|ml|oz|u|unid(?:ades)?)", s)
    if m:
        val = float(m.group(1).replace(",", "."))
        unit = m.group(2).replace("unidades", "u").replace("unidad", "u")
        return val, unit
    return None, None
