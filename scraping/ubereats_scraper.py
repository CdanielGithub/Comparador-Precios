import requests
import json

def cargar_cookies(path="cookies_sirena.json"):
    with open(path, "r") as f:
        cookies = json.load(f)
    return {cookie["name"]: cookie["value"] for cookie in cookies}

def obtener_productos_ubereats(store_uuid, cookies_path="cookies_sirena.json"):
    url = f"https://www.ubereats.com/_p/api/getCatalogPresentationV2?storeUuid={store_uuid}&localeCode=es"

    headers = {
        "authority": "www.ubereats.com",
        "accept": "application/json",
        "x-requested-with": "XMLHttpRequest",
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "referer": f"https://www.ubereats.com/store/{store_uuid}",
        "accept-language": "es-ES,es;q=0.9",
    }

    cookies = cargar_cookies(cookies_path)

    session = requests.Session()
    response = session.get(url, headers=headers, cookies=cookies)

    if response.status_code == 200:
        return response.json()
    else:
        print(f"Error {response.status_code}: {response.text}")
        return None
