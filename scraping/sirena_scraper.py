from ubereats_scraper import obtener_productos_ubereats


# UUID de la tienda Sirena en Uber Eats (como lo compartiste antes)
SIRENA_UUID = "0b7e4af8-6019-4a2d-94cf-914602771a53"

def scrapear_sirena():
    data = obtener_productos_ubereats(store_uuid=SIRENA_UUID)

    if not data:
        print("No se pudo obtener información.")
        return

    print("\n📦 Productos encontrados en Sirena:\n")

    items = data.get("data", {}).get("catalogSectionsMap", {}).get("sectionUuidToItemsMap", {})

    for section, productos in items.items():
        for producto in productos:
            nombre = producto.get("title", "Sin nombre")
            precio = producto.get("price", {}).get("priceString", "Sin precio")
            print(f"- {nombre} | Precio: {precio}")

if __name__ == "__main__":
    scrapear_sirena()
