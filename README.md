# ============================================================
#  🛒 Comparador de Precios — Backend (Flask + SQL Server)
#  Documentación TODO-EN-UNO (COMPLETAMENTE COMENTADA)
# ============================================================
#
# Este archivo contiene, en un único lugar:
# - Requisitos
# - Instalación
# - Variables de entorno (.env)
# - SQL COMPLETO (DB, tablas, vista y SPs)
# - Ejecución
# - Endpoints
# - Pruebas
# - Solución de problemas
#
# Cómo usar este archivo:
# - Todo está comentado con '#'.
# - Para ejecutar algo (por ejemplo el SQL), copia el bloque
#   indicado y quita el '#' inicial de cada línea antes de pegarlo.
#
# ------------------------------------------------------------
# 1) REQUISITOS
# ------------------------------------------------------------
# - Python 3.10+ (recomendado 3.11).
# - SQL Server (local o remoto).
# - ODBC Driver 17 for SQL Server (en Windows).
# - Git.
# - Playwright (Chromium).
# - (Opcional) Ollama si usarás /chat.
# Sugerencia: En Windows, reinicia la terminal tras instalar el ODBC Driver 17.

# ------------------------------------------------------------
# 2) INSTALACIÓN
# ------------------------------------------------------------
# > Copia todo este bloque en tu terminal y elimina el '#' inicial
#   de cada línea antes de ejecutarlo.
#
# git clone <URL_DEL_REPO>
# cd Comparador-Precios
#
# python -m venv venv
# # Windows (PowerShell):
# .\venv\Scripts\Activate.ps1
# # Linux/Mac:
# # source venv/bin/activate
#
# pip install -r requirements.txt
# python -m playwright install chromium

# ------------------------------------------------------------
# 3) ARCHIVO .ENV (crear en la raíz del proyecto)
# ------------------------------------------------------------
# > Crea un archivo llamado ".env" y pega lo siguiente SIN los '#':
#
# MSSQL_DRIVER=ODBC Driver 17 for SQL Server
# MSSQL_SERVER=localhost
# MSSQL_DATABASE=comparador_precios
#
# # A) Autenticación integrada (Windows)
# MSSQL_TRUSTED=yes
#
# # B) Usuario/clave (descomenta si no usas integrada)
# # MSSQL_TRUSTED=no
# # MSSQL_USER=sa
# # MSSQL_PASSWORD=********
#
# MSSQL_ENCRYPT=no
# MSSQL_TRUST_CERT=yes
# DB_COMMAND_TIMEOUT=60
#
# # Chat (opcional)
# OLLAMA_URL=http://127.0.0.1:11434
# OLLAMA_MODEL=llama3.2:3b
#
# # Ingesta automática al arrancar (desactivar = 1)
# # DISABLE_BG_INGEST=1

# ------------------------------------------------------------
# 4) SQL COMPLETO (crear BD, tablas, vista y SPs)
# ------------------------------------------------------------
# > Abre SQL Server Management Studio (SSMS).
# > Crea una nueva query.
# > Copia y pega este bloque QUITANDO el '#' inicial de cada línea.
#
# /* ====== Crear base de datos si no existe ====== */
# IF DB_ID(N'comparador_precios') IS NULL
# BEGIN
#   CREATE DATABASE comparador_precios;
# END
# GO
#
# USE comparador_precios;
# GO
#
# /* ====== Tablas ====== */
# IF OBJECT_ID('dbo.stores') IS NULL
# BEGIN
#   CREATE TABLE dbo.stores (
#     id            INT IDENTITY(1,1) PRIMARY KEY,
#     store_key     NVARCHAR(200) NOT NULL UNIQUE,
#     [name]        NVARCHAR(150) NULL,
#     created_at    DATETIME2(0)  NOT NULL DEFAULT SYSUTCDATETIME(),
#     updated_at    DATETIME2(0)  NOT NULL DEFAULT SYSUTCDATETIME()
#   );
# END;
#
# IF OBJECT_ID('dbo.products') IS NULL
# BEGIN
#   CREATE TABLE dbo.products (
#     id             INT IDENTITY(1,1) PRIMARY KEY,
#     store_id       INT NOT NULL FOREIGN KEY REFERENCES dbo.stores(id),
#     product_key    NVARCHAR(300) NOT NULL,
#     name_raw       NVARCHAR(500) NULL,
#     name_norm      NVARCHAR(400) NOT NULL,
#     presentation   NVARCHAR(200) NULL,
#     category       NVARCHAR(200) NULL,
#     image_url      NVARCHAR(700) NULL,
#     product_url    NVARCHAR(700) NULL,
#     unit_measure   NVARCHAR(20)  NULL,
#     quantity_base  DECIMAL(18,4) NULL,
#     product_uuid   NVARCHAR(100) NULL,
#     sku_ext        NVARCHAR(100) NULL,
#     currency       NVARCHAR(10)  NULL,
#     created_at     DATETIME2(0)  NOT NULL DEFAULT SYSUTCDATETIME(),
#     updated_at     DATETIME2(0)  NOT NULL DEFAULT SYSUTCDATETIME(),
#     CONSTRAINT UQ_products UNIQUE (store_id, product_key)
#   );
#   CREATE INDEX IX_products_store ON dbo.products(store_id, product_key);
#   CREATE INDEX IX_products_name  ON dbo.products(name_norm);
# END;
#
# IF OBJECT_ID('dbo.price_snapshots') IS NULL
# BEGIN
#   CREATE TABLE dbo.price_snapshots (
#     id            BIGINT IDENTITY(1,1) PRIMARY KEY,
#     product_id    INT NOT NULL FOREIGN KEY REFERENCES dbo.products(id),
#     price         DECIMAL(18,4) NOT NULL,
#     price_raw     NVARCHAR(100) NULL,
#     price_regular DECIMAL(18,4) NULL,
#     currency      NVARCHAR(10)  NULL,
#     availability  NVARCHAR(100) NULL,
#     is_sold_out   BIT NULL,
#     is_promo      BIT NULL,
#     captured_at   DATETIME2(0) NOT NULL
#   );
#   CREATE INDEX IX_snap_prod_time ON dbo.price_snapshots(product_id, captured_at DESC);
# END;
# GO
#
# /* ====== Vista de último precio por producto ====== */
# IF OBJECT_ID('dbo.v_latest_price') IS NULL
# EXEC('
# CREATE VIEW dbo.v_latest_price AS
# SELECT ps.*
# FROM dbo.price_snapshots ps
# JOIN (
#   SELECT product_id, MAX(captured_at) AS max_ts
#   FROM dbo.price_snapshots
#   GROUP BY product_id
# ) t ON t.product_id = ps.product_id AND t.max_ts = ps.captured_at;
# ');
# GO
#
# /* ====== Stored procedures ====== */
#
# -- Búsqueda por texto y mejor precio por producto
# IF OBJECT_ID('dbo.usp_comparar') IS NULL
# EXEC('
# CREATE PROCEDURE dbo.usp_comparar
#   @p_q       NVARCHAR(200),
#   @p_limit   INT = 20,
#   @p_sort    NVARCHAR(20) = ''price_asc'',   -- por ahora solo price_asc
#   @p_stores  NVARCHAR(400) = NULL,           -- "Olé,Carrefour,Plaza Lama,Sirena"
#   @p_offset  INT = 0
# AS
# BEGIN
#   SET NOCOUNT ON;
#
#   ;WITH S AS (
#     SELECT * FROM dbo.stores
#     WHERE (@p_stores IS NULL)
#        OR (('','' + @p_stores + '','') LIKE ''%,'' + [name] + '',%'')
#   ),
#   P AS (
#     SELECT p.*, s.[name] AS mejor_tienda
#     FROM dbo.products p
#     JOIN S s ON s.id = p.store_id
#     WHERE p.name_norm LIKE ''%'' + @p_q + ''%''
#   ),
#   L AS (
#     SELECT vp.product_id, vp.price AS mejor_precio_num, vp.price_raw AS mejor_precio_raw
#     FROM dbo.v_latest_price vp
#   )
#   SELECT
#     p.name_norm          AS producto,
#     p.presentation       AS presentacion,
#     p.category           AS mejor_categoria,
#     p.mejor_tienda       AS mejor_tienda,
#     l.mejor_precio_num,
#     l.mejor_precio_raw,
#     p.image_url          AS mejor_image_url
#   FROM P p
#   LEFT JOIN L l ON l.product_id = p.id
#   ORDER BY
#     CASE WHEN @p_sort = ''price_asc'' THEN l.mejor_precio_num END ASC,
#     p.name_norm
#   OFFSET @p_offset ROWS
#   FETCH NEXT @p_limit ROWS ONLY;
# END
# ');
# GO
#
# -- Navegación simple por categoría
# IF OBJECT_ID('dbo.usp_comparar_browse') IS NULL
# EXEC('
# CREATE PROCEDURE dbo.usp_comparar_browse
#   @p_limit   INT = 24,
#   @p_sort    NVARCHAR(20) = ''price_asc'',
#   @p_stores  NVARCHAR(400) = NULL,
#   @p_category NVARCHAR(200) = NULL,
#   @p_offset  INT = 0
# AS
# BEGIN
#   SET NOCOUNT ON;
#
#   ;WITH S AS (
#     SELECT * FROM dbo.stores
#     WHERE (@p_stores IS NULL)
#        OR (('','' + @p_stores + '','') LIKE ''%,'' + [name] + '',%'')
#   ),
#   P AS (
#     SELECT p.*, s.[name] AS mejor_tienda
#     FROM dbo.products p
#     JOIN S s ON s.id = p.store_id
#     WHERE (@p_category IS NULL OR p.category = @p_category)
#   ),
#   L AS (
#     SELECT vp.product_id, vp.price AS mejor_precio_num, vp.price_raw AS mejor_precio_raw
#     FROM dbo.v_latest_price vp
#   )
#   SELECT
#     p.name_norm          AS producto,
#     p.presentation       AS presentacion,
#     p.category           AS mejor_categoria,
#     p.mejor_tienda       AS mejor_tienda,
#     l.mejor_precio_num,
#     l.mejor_precio_raw,
#     p.image_url          AS mejor_image_url
#   FROM P p
#   LEFT JOIN L l ON l.product_id = p.id
#   ORDER BY
#     CASE WHEN @p_sort = ''price_asc'' THEN l.mejor_precio_num END ASC,
#     p.name_norm
#   OFFSET @p_offset ROWS
#   FETCH NEXT @p_limit ROWS ONLY;
# END
# ');
# GO

# ------------------------------------------------------------
# 5) EJECUCIÓN
# ------------------------------------------------------------
# > Ejecuta el backend con:
# python main.py
#
# Verás algo como:
# ✅ API EN EJECUCIÓN CON OPTIMIZACIONES
# 📊 Fuente por defecto: db
# 🗂️ Cache inteligente activado
# 🧹 Thread de limpieza de cache iniciado
# 🚚 Ingesta inicial programada
#  * Running on http://127.0.0.1:5000
#
# Para desactivar la ingesta automática en el arranque:
# - Añade DISABLE_BG_INGEST=1 en el .env

# ------------------------------------------------------------
# 6) ENDPOINTS
# ------------------------------------------------------------
# Salud/Métrica:
# - GET /health
# - GET /metrics
#
# Scraping por tienda (tiempo real):
# - GET /productos/sirena?pretty=1&view=basic&limit=5
# - GET /productos/ole?pretty=1&view=basic&limit=5
# - GET /productos/carrefour?pretty=1&view=basic&limit=5
# - GET /productos/plazalama?pretty=1&view=basic&limit=5
#
# Respuesta ejemplo (view=basic):
# [
#   {
#     "categoria": "PANADERIA",
#     "image_url": "https://...",
#     "nombre": "PAN DE AGUA X 12",
#     "precio": "DOP 59.95",
#     "precio_num": 59.95,
#     "url": null
#   }
# ]
#
# Buscar/Comparar (desde BD):
# - GET /buscar?q=arroz&limit=12&sort=price_asc
# - GET /comparar?q=arroz&limit=12&sort=price_asc
#
# Canasta:
# - POST /canasta
#   [
#     {"q": "arroz campo", "cantidad": 2},
#     {"q": "aceite 1l", "cantidad": 1}
#   ]
#
# Ingesta manual:
# - GET /ingestar  (o POST /ingestar)
#
# Diagnóstico de scraper:
# - GET /diag/store/ole

# ------------------------------------------------------------
# 7) PRUEBAS RÁPIDAS (curl)
# ------------------------------------------------------------
# curl http://127.0.0.1:5000/health
# curl "http://127.0.0.1:5000/productos/ole?pretty=1&view=basic&limit=3"
# curl "http://127.0.0.1:5000/comparar?q=arroz&limit=12&sort=price_asc"

# ------------------------------------------------------------
# 8) SOLUCIÓN DE PROBLEMAS
# ------------------------------------------------------------
# - pyodbc.InterfaceError: Data source name not found
#   -> Instala ODBC Driver 17 for SQL Server y reinicia la terminal.
#
# - KeyError: 'WERKZEUG_SERVER_FD' (Windows)
#   -> El main.py limpia esas variables. Si usas otros runners, bórralas:
#      setx WERKZEUG_SERVER_FD ""
#      setx WERKZEUG_RUN_MAIN ""
#
# - Playwright sin navegador:
#   -> python -m playwright install chromium
#
# - SPs no encontrados / permisos insuficientes:
#   -> Ejecuta el bloque de SQL COMPLETO con un usuario con permisos sobre la BD.
#
# - Precios “pegados” o con formato raro:
#   -> Los endpoints devuelven:
#      * precio_num (float) -> 59.95
#      * precio (string)    -> "DOP 59.95"
#      En el frontend usa: Intl.NumberFormat('es-DO',{style:'currency',currency:'DOP'})
#      o precio_num.toFixed(2) para 2 decimales.

# ------------------------------------------------------------
# 9) NOTAS
# ------------------------------------------------------------
# - Moneda por defecto: peso dominicano (DOP).
# - Claves store_key/product_key ayudan a deduplicar variantes.
# - price_snapshots guarda histórico; consultas usan la vista v_latest_price.
#
# FIN DEL ARCHIVO TODO-EN-UNO.
