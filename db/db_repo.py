'''

import os
import re
import pyodbc
from contextlib import contextmanager
from time import time as _now

# Pooling ODBC activado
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
    # 1) Comparación (usa SPs con @p_offset)
    # -------------------------------------------------------
    def exec_sp_comparar(self, q: str, limit: int, sort: str, stores_csv: str, offset: int = 0):
        """
        Ejecuta:
          - dbo.usp_comparar           (cuando hay q)
          - dbo.usp_comparar_browse    (cuando q vacío)
        Devuelve (rows: list[dict], meta: dict)
        """
        t0 = _now()
        rows = []
        meta = {}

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

        # Lectura: autocommit=True evita transacción innecesaria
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

        elapsed_ms = int((_now() - t0) * 1000)
        meta.update({
            "elapsed_ms": elapsed_ms,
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
        rows = []
        meta = {}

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

        elapsed_ms = int((_now() - t0) * 1000)
        meta.update({"elapsed_ms": elapsed_ms, "row_count": len(rows), "category": category,
                     "offset": offset_safe, "limit": limit_safe})
        return rows, meta

    # -------------------------------------------------------
    # 3) Ingesta/Upsert por lotes (transaccional)
    # -------------------------------------------------------
    def upsert_products_and_prices(self, rows):
        """Inserta/actualiza stores, products y snapshots usando staging en #ing."""
        if not rows:
            return 0
        BATCH_SIZE = int(os.getenv("DB_BATCH_SIZE", "1000"))
        total = 0
        for i in range(0, len(rows), BATCH_SIZE):
            total += self._process_upsert_batch(rows[i:i + BATCH_SIZE])
        return total

    def _process_upsert_batch(self, rows):
        if not rows:
            return 0
        t0 = _now()
        with self.connect(autocommit=False) as cx:
            cur = cx.cursor()
            try:
                cur.timeout = max(self.command_timeout, 120)
            except Exception:
                pass

            cur.execute("""
IF OBJECT_ID('tempdb..#ing') IS NOT NULL DROP TABLE #ing;
CREATE TABLE #ing (
  store_name      nvarchar(100) NULL,
  store_key       nvarchar(100) NOT NULL,
  store_slug      nvarchar(150) NULL,
  product_key     nvarchar(128) NOT NULL,
  product_uuid    nvarchar(64)  NULL,
  sku_ext         nvarchar(64)  NULL,
  [name]          nvarchar(512) NOT NULL,   -- normalizado
  name_raw        nvarchar(512) NOT NULL,
  presentation    nvarchar(64)  NULL,
  quantity_base   decimal(18,3) NULL,
  unit_measure    nvarchar(16)  NULL,
  category        nvarchar(128) NULL,
  image_url       nvarchar(700) NULL,
  product_url     nvarchar(700) NULL,
  price           decimal(18,2) NOT NULL,
  currency        char(3)       NULL,
  captured_at     datetime2(3)  NOT NULL,
  is_sold_out     bit           NULL,
  availability    bit           NULL,
  is_promo        bit           NULL,
  price_regular   decimal(18,2) NULL
);
CREATE NONCLUSTERED INDEX IX_ing_store_key ON #ing (store_key);
CREATE NONCLUSTERED INDEX IX_ing_product   ON #ing (store_key, product_key);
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
                    captured_at,
                    r.get("is_sold_out"),
                    r.get("availability"),
                    r.get("is_promo"),
                    r.get("price_regular"),
                ))

            if not params:
                return 0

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
  WHERE store_key IS NOT NULL AND store_key <> ''
  GROUP BY store_key
) AS src
ON (dst.store_key = src.store_key)
WHEN MATCHED THEN
  UPDATE SET dst.[name] = COALESCE(NULLIF(LTRIM(RTRIM(src.store_name)), ''), dst.[name])
WHEN NOT MATCHED THEN
  INSERT (store_key, [name]) VALUES (src.store_key, COALESCE(NULLIF(LTRIM(RTRIM(src.store_name)), ''), src.store_key));
""")

            # products (name_norm_lc es calculada, no se escribe)
            cur.execute("""
;WITH S AS (
  SELECT id, store_key FROM dbo.stores
),
SRC AS (
  SELECT i.*, s.id AS store_id
  FROM #ing i
  JOIN S   s ON s.store_key = i.store_key
  WHERE i.product_key IS NOT NULL AND i.product_key <> ''
    AND i.[name] IS NOT NULL AND i.[name] <> ''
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
          image_url, product_url, unit_measure, quantity_base, product_uuid, sku_ext, currency)
  VALUES (src.store_id, src.name_raw, src.name_norm, src.name_norm, src.presentation, src.category,
          src.image_url, src.product_url, src.unit_measure, src.quantity_base, src.product_uuid, src.sku_ext, src.currency);
""")

            # price snapshots
            cur.execute("""
INSERT INTO dbo.price_snapshots
  (product_id, captured_at, price, price_raw, price_regular, currency, availability, is_sold_out, is_promo)
SELECT
  p.id,
  TRY_CONVERT(datetime2(3), i.captured_at, 126),
  i.price,
  NULL,                 -- si tienes el texto original del precio, colócalo aquí
  i.price_regular,
  COALESCE(i.currency, 'DOP'),
  i.availability,
  i.is_sold_out,
  i.is_promo
FROM #ing i
JOIN dbo.stores   s ON s.store_key = i.store_key
JOIN dbo.products p ON p.store_id  = s.id AND p.product_key = i.product_key
WHERE i.price > 0 AND i.captured_at IS NOT NULL;
""")

            cx.commit()

        # retorno: cantidad procesada en el lote
        return len(rows)

    # -------------------------------------------------------
    # 4) Helpers opcionales
    # -------------------------------------------------------
    def get_database_stats(self):
        with self.connect(autocommit=True) as cx:
            cur = cx.cursor()
            cur.execute("""
SELECT 'stores' as table_name, COUNT(*) FROM dbo.stores
UNION ALL SELECT 'products', COUNT(*) FROM dbo.products
UNION ALL SELECT 'price_snapshots', COUNT(*) FROM dbo.price_snapshots
""")
            stats = {}
            for row in cur.fetchall():
                stats[row[0]] = row[1]
            return stats


# -------------------------
# Helpers expuestos al main
# -------------------------

_slug_re = re.compile(r"[^a-z0-9]+")

def _slugify(s: str) -> str:
    s = (s or "").strip().lower()
    s = _slug_re.sub("-", s)
    return re.sub(r"-+", "-", s).strip("-") or "n-a"

def compute_keys(item: dict) -> dict:
    """
    Claves estables por tienda/producto aun si faltan uuids externos.
    """
    store_key = item.get("store_id") or item.get("store_slug") or item.get("tienda") or "store"
    product_key = (item.get("product_id") or item.get("product_uuid") or item.get("sku_ext")
                   or f"{item.get('nombre') or item.get('name')}-{item.get('presentacion') or ''}")
    return {
        "store_key": _slugify(str(store_key)),
        "product_key": _slugify(str(product_key)),
    }

def presentacion_a_base(pres: str | None):
    """
    Convierte '10 lb', '3 x 250 ml', '500 g' a (cantidad_base, unidad_base).
    """
    if not pres:
        return None, None
    s = pres.lower().strip()
    m = re.search(r"(\d+)\s*[x×]\s*([\d.,]+)\s*(kg|g|lb|l|lt|ml|oz|u)", s)
    if m:
        n = int(m.group(1))
        val = float(m.group(2).replace(",", "."))
        unit = m.group(3)
        return n * val, unit
    m = re.search(r"([\d.,]+)\s*(kg|g|lb|l|lt|ml|oz|u)", s)
    if m:
        val = float(m.group(1).replace(",", "."))
        unit = m.group(2)
        return val, unit
    return None, None

    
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

    trusted  = os.getenv("MSSQL_TRUSTED", "no").lower() in ("1","true","yes","y","on")
    user     = os.getenv("MSSQL_USER") or os.getenv("MSSQL_USERNAME") or ""
    password = os.getenv("MSSQL_PASSWORD") or ""

    encrypt  = os.getenv("MSSQL_ENCRYPT", "no").lower() in ("1","true","yes","y","on","mandatory")
    trustcrt = os.getenv("MSSQL_TRUST_CERT", os.getenv("MSSQL_TRUST_CERTIFICATE","yes")).lower() in ("1","true","yes","y","on")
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

            # staging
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

            # products  (FIX: columnas alineadas; include src.product_key en VALUES)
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

            # snapshots (evitar duplicados por (product_id, captured_at))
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

            # métricas básicas
            cur.execute("SELECT @@ROWCOUNT;")
            inserted_snapshots = cur.fetchone()[0]
            cx.commit()

            return (0, 0, inserted_snapshots)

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
    name_norm = (item.get("nombre") or item.get("name") or "").strip().lower()
    pres = (item.get("presentacion") or item.get("presentation") or "").strip().lower()
    if not pres:
        qb = item.get("quantity_base"); ub = item.get("unit_measure")
        if qb and ub:
            pres = f"{qb} {str(ub).lower()}"
    product_key_src = (
        item.get("product_id") or item.get("product_uuid") or item.get("sku_ext")
        | f"{name_norm}|{pres}".strip("|")
        if not (item.get("product_id") or item.get("product_uuid") or item.get("sku_ext")) else
        (item.get("product_id") or item.get("product_uuid") or item.get("sku_ext"))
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
