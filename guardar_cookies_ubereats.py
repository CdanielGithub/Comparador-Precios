from playwright.sync_api import sync_playwright
import json

def guardar_cookies_ubereats():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()

        page.goto("https://www.ubereats.com/", timeout=60000)
        print("🔑 Inicia sesión manualmente y navega un poco... luego presiona Enter.")
        input(">>> Esperando a que completes el login...")

        cookies = context.cookies()
        with open("cookies_ubereats.json", "w", encoding="utf-8") as f:
            json.dump(cookies, f, indent=2)

        print("✅ Cookies guardadas como 'cookies_ubereats.json'")
        browser.close()

if __name__ == "__main__":
    guardar_cookies_ubereats()
