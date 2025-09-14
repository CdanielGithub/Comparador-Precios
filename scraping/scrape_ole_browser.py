from playwright.sync_api import sync_playwright

from playwright.sync_api import sync_playwright
import json
import os

def scrapear_ole_browser():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()

        print("Abriendo la tienda Olé en Uber Eats...")
        page.goto("https://www.ubereats.com/do-en/store/hipermercados-ole-27-de-febrero/J0FwjFWQVMaL5tsuNyPZFA", timeout=60000)

        input("👉 Presiona Enter cuando veas los productos cargados en pantalla...")

        print("\n📦 Buscando productos en Olé...\n")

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
        with open("resultados/ole.json", "w", encoding="utf-8") as f:
            json.dump(resultados, f, indent=2, ensure_ascii=False)

        print(f"\n✅ Guardado exitosamente en resultados/ole.json ({len(resultados)} productos)\n")
        input("Presiona Enter para cerrar el navegador...")
        browser.close()

if __name__ == "__main__":
    scrapear_ole_browser()
