from playwright.sync_api import sync_playwright
import json

def guardar_cookies():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()

        print("Abriendo página de Uber Eats...")
        page.goto("https://www.ubereats.com", timeout=60000)

        print("Inicia sesión, navega a una tienda como Sirena, y luego presiona Enter aquí.")
        input(">>> Esperando a que completes el login y cargue la tienda... ")

        cookies = context.cookies()
        with open("cookies_sirena.json", "w") as f:
            json.dump(cookies, f)

        print("✅ Cookies de Uber Eats guardadas exitosamente.") 
        browser.close()

if __name__ == "__main__":
    guardar_cookies()
