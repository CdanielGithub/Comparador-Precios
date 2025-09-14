from playwright.sync_api import sync_playwright
import time

def scrapear_sirena_browser():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()

        print("Abriendo la tienda Sirena en Uber Eats...")
        page.goto("https://www.ubereats.com/store/heladeria-valentino-arroyo-hondo/0b7e4af8-6019-4a2d-94cf-914602771a53", timeout=60000)

        print("Esperando que cargue todo...")
        page.wait_for_timeout(5000)

        print("\n📦 Productos encontrados:\n")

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

        browser.close()

if __name__ == "__main__":
    scrapear_sirena_browser()
