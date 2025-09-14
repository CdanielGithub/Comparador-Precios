from flask import Blueprint, request, jsonify
from db.connection import comparar_db

comparar_bp = Blueprint("comparar", __name__)

@comparar_bp.route("/comparar")
def comparar():
    q = (request.args.get("q") or "").strip()
    limit = request.args.get("limit", "12")
    sort = (request.args.get("sort") or "price_asc").lower()
    stores = request.args.get("stores", "Olé,Carrefour,Plaza Lama,Sirena")

    data = comparar_db(q, limit, sort, stores)
    return jsonify(data)
