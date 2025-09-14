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
