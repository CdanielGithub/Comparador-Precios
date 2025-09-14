import pyodbc

CNX = (
    "Driver={ODBC Driver 17 for SQL Server};"
    "Server=localhost\\SQLEXPRESS;"   # ajusta a tu instancia
    "Database=comparador_precios;"
    "Trusted_Connection=yes;"
)

def comparar_db(q: str, limit: int, sort: str, stores_csv: str):
    sql = "EXEC dbo.usp_comparar @p_q=?, @p_limit=?, @p_sort=?, @p_stores=?"
    with pyodbc.connect(CNX, timeout=5) as conn:
        cur = conn.cursor()
        cur.execute(sql, (q or "", int(limit or 0), (sort or "price_asc").lower(), stores_csv or "Olé,Carrefour,Plaza Lama,Sirena"))
        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]

    grupos = []
    for r in rows:
        grupos.append({
            "producto": r["producto"],
            "presentacion": r["presentacion"],
            "mejor": {
                "tienda": r["mejor_tienda"],
                "precio_num": float(r["mejor_precio_num"]),
                "precio_raw": r["mejor_precio_raw"],
                "categoria": r["mejor_categoria"],
                "image_url": r["mejor_image_url"],
                "nombre": r["producto"],  # opcional
            },
            "opciones": {}  # si luego quieres llenar por tienda
        })
    return {"grupos": grupos, "errores": {}}
