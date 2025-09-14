from playwright.sync_api import sync_playwright
import json
import os

def scrapear_sirena_browser():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()

        print("Abriendo la tienda Sirena en Uber Eats...")
        page.goto("https://www.ubereats.com/store/supermercados-sirena-churchill/C35K-GAZSi2Uz5FGAncaUw/0b7e4af8-6019-4a2d-94cf-914602771a53", timeout=60000)

        input("👉 Presiona Enter cuando veas los productos cargados en pantalla...")

        print("\n📦 Buscando productos en Sirena...\n")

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
        with open("resultados/sirena.json", "w", encoding="utf-8") as f:
            json.dump(resultados, f, indent=2, ensure_ascii=False)

        print(f"\n✅ Guardado exitosamente en resultados/sirena.json ({len(resultados)} productos)\n")
        input("Presiona Enter para cerrar el navegador...")
        browser.close()

if __name__ == "__main__":
    scrapear_sirena_browser()

