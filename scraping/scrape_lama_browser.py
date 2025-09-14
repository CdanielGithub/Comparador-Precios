from playwright.sync_api import sync_playwright

def scrapear_lama_browser():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()

        print("Abriendo la tienda Plaza Lama en Uber Eats...")
        page.goto("https://www.ubereats.com/do-en/store/plaza-lama-27-de-febrero/m69OjGP4SjyGYIMPfqyhcg", timeout=60000)

        print("Esperando que cargue todo...")
        page.wait_for_timeout(7000)

        print("\n📦 Productos encontrados en Plaza Lama:\n")

        productos = page.locator('[data-testid="store-contents"] [data-testid^="item-card"]').all()

        if not productos:
            print("❌ No se encontraron productos.")
        else:
            for producto in productos:
                try:
                    nombre = producto.locator('[data-testid="item-title"]').inner_text()
                    precio = producto.locator('[data-testid="item-price"]').inner_text()
                    print(f"- {nombre} | Precio: {precio}")
                except:
                    continue

        input("\nPresiona Enter para cerrar el navegador...")
        browser.close()

if __name__ == "__main__":
    scrapear_lama_browser()
