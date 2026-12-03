"""Flask API for the Smart Currency Exchange system.

Run from the repository root with: python -m backend.app
The API reuses the existing Oracle connection helper in database/connection.py.
"""
from pathlib import Path
import math
import sys

from flask import Flask, jsonify, request, send_from_directory
import oracledb

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from database.connection import get_connection  # noqa: E402

app = Flask(__name__, static_folder=None)


def query_rows(sql, params=None):
    """Run a read-only query and return rows as dictionaries."""
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql, params or {})
            columns = [item[0].lower() for item in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]
    finally:
        connection.close()


@app.get("/")
def home():
    return send_from_directory(ROOT, "index.html")


@app.get("/<path:filename>")
def frontend_files(filename):
    # Serve the existing frontend assets from the repository root.
    if filename in {"index.html", "style.css", "script.js"}:
        return send_from_directory(ROOT, filename)
    return jsonify({"error": "Not found"}), 404


@app.get("/api/health")
def health():
    """Check API availability and verify Oracle can answer a simple query."""
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM dual")
            value = cursor.fetchone()[0]
        return jsonify({"api": "ok", "oracle": "ok", "oracle_test_value": value})
    finally:
        connection.close()


@app.get("/api/currencies")
def currencies():
    rows = query_rows(
        """SELECT CurrencyID, Name, Symbol, BuyRate, SellRate, Status
           FROM Currencies
           ORDER BY Name"""
    )
    return jsonify(rows)


@app.get("/api/customers")
def customers():
    rows = query_rows(
        """SELECT CustomerID, Name, FatherName, Phone, Address, IDNumber, Status
           FROM Customers
           ORDER BY CustomerID DESC"""
    )
    return jsonify(rows)


@app.post("/api/customers")
def create_customer():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    if not name:
        return jsonify({"error": "Customer name is required."}), 400

    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            customer_id = cursor.var(oracledb.NUMBER)
            cursor.execute(
                """INSERT INTO Customers
                   (Name, FatherName, Phone, Address, IDNumber)
                   VALUES (:name, :father_name, :phone, :address, :id_number)
                   RETURNING CustomerID INTO :customer_id""",
                {
                    "name": name,
                    "father_name": data.get("father_name"),
                    "phone": data.get("phone"),
                    "address": data.get("address"),
                    "id_number": data.get("id_number"),
                    "customer_id": customer_id,
                },
            )
            new_id = int(customer_id.getvalue()[0])
        connection.commit()
        return jsonify({"message": "Customer created.", "customer_id": new_id}), 201
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.put("/api/customers/<int:customer_id>")
def update_customer(customer_id):
    """Update a customer's editable details."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "A JSON object is required."}), 400

    allowed = {
        "name": "Name",
        "father_name": "FatherName",
        "phone": "Phone",
        "address": "Address",
        "id_number": "IDNumber",
    }
    updates = {
        column: data[key].strip() if isinstance(data.get(key), str) else data.get(key)
        for key, column in allowed.items()
        if key in data
    }
    if not updates:
        return jsonify({"error": "No customer fields were provided."}), 400
    if "Name" in updates and not updates["Name"]:
        return jsonify({"error": "Customer name cannot be empty."}), 400

    set_clause = ", ".join(f"{column} = :{column}" for column in updates)
    params = dict(updates)
    params["customer_id"] = customer_id

    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                f"UPDATE Customers SET {set_clause} "
                "WHERE CustomerID = :customer_id AND Status = 'Active'",
                params,
            )
            if cursor.rowcount == 0:
                connection.rollback()
                return jsonify({"error": "Active customer not found."}), 404
        connection.commit()
        return jsonify({"message": "Customer updated.", "customer_id": customer_id})
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.delete("/api/customers/<int:customer_id>")
def deactivate_customer(customer_id):
    """Soft-delete a customer so transaction history and foreign keys remain safe."""
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """UPDATE Customers
                   SET Status = 'Inactive'
                   WHERE CustomerID = :customer_id AND Status = 'Active'""",
                {"customer_id": customer_id},
            )
            if cursor.rowcount == 0:
                connection.rollback()
                return jsonify({"error": "Active customer not found."}), 404
        connection.commit()
        return jsonify({
            "message": "Customer deactivated.",
            "customer_id": customer_id,
        })
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()



@app.get("/api/transactions")
def transactions():
    """List recent transactions with their customer, currency, and user names."""
    rows = query_rows(
        """SELECT t.TransactionID, t.CustomerID, c.Name AS CustomerName,
                  t.CurrencyID, cu.Name AS CurrencyName,
                  t.UserID, u.Username, t.TransactionType, t.Amount,
                  t.Rate, t.TotalAmount, t.Description,
                  t.TransactionDate, t.TransactionTime
           FROM Transactions t
           JOIN Customers c ON c.CustomerID = t.CustomerID
           JOIN Currencies cu ON cu.CurrencyID = t.CurrencyID
           JOIN Users u ON u.UserID = t.UserID
           ORDER BY t.TransactionID DESC"""
    )
    return jsonify(rows)


@app.post("/api/transactions")
def create_transaction():
    """Create a currency transaction in Oracle Database."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "A JSON object is required."}), 400

    try:
        customer_id = int(data.get("customer_id"))
        currency_id = int(data.get("currency_id"))
        user_id = int(data.get("user_id"))
        amount = float(data.get("amount"))
        rate = float(data.get("rate"))
    except (TypeError, ValueError):
        return jsonify({
            "error": "customer_id, currency_id, user_id, amount, and rate must be valid numbers."
        }), 400

    if min(customer_id, currency_id, user_id) <= 0:
        return jsonify({"error": "Customer, currency, and user IDs must be positive."}), 400
    if not math.isfinite(amount) or not math.isfinite(rate) or amount <= 0 or rate <= 0:
        return jsonify({"error": "Amount and rate must be positive valid numbers."}), 400

    transaction_type = str(data.get("transaction_type", "")).strip().upper()
    if transaction_type not in {"BUY", "SELL"}:
        return jsonify({"error": "transaction_type must be BUY or SELL."}), 400

    description = data.get("description")
    if description is not None:
        description = str(description).strip() or None

    total_amount = round(amount * rate, 2)
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            # Resolve AFN by its symbol; do not assume a fixed CurrencyID.
            cursor.execute(
                "SELECT CurrencyID FROM Currencies WHERE Symbol = 'AFN'"
            )
            afn_row = cursor.fetchone()
            if not afn_row:
                connection.rollback()
                return jsonify({"error": "AFN currency is not configured."}), 400
            afn_currency_id = int(afn_row[0])

            if currency_id == afn_currency_id:
                connection.rollback()
                return jsonify({
                    "error": "Choose a foreign currency; AFN is the settlement currency."
                }), 400

            # BUY: sarafi receives foreign currency and pays AFN.
            # SELL: sarafi gives foreign currency and receives AFN.
            outgoing_currency_id = (
                afn_currency_id if transaction_type == "BUY" else currency_id
            )

            # Serialize updates for the two affected currency balances.
            for locked_currency_id in sorted({afn_currency_id, currency_id}):
                cursor.execute(
                    """SELECT CurrencyID FROM Currencies
                       WHERE CurrencyID = :currency_id FOR UPDATE""",
                    {"currency_id": locked_currency_id},
                )
                if cursor.fetchone() is None:
                    connection.rollback()
                    return jsonify({"error": "Selected currency was not found."}), 404

            cursor.execute(
                """SELECT CurrentBalance
                   FROM CashSummary
                   WHERE CurrencyID = :currency_id""",
                {"currency_id": outgoing_currency_id},
            )
            balance_row = cursor.fetchone()
            current_balance = float(balance_row[0]) if balance_row else 0.0
            outgoing_amount = total_amount if transaction_type == "BUY" else amount
            if current_balance < outgoing_amount:
                connection.rollback()
                return jsonify({
                    "error": "Insufficient cash balance.",
                    "currency_id": outgoing_currency_id,
                    "available": current_balance,
                    "required": outgoing_amount,
                }), 400

            transaction_id = cursor.var(oracledb.NUMBER)
            cursor.execute(
                """INSERT INTO Transactions
                   (CustomerID, CurrencyID, UserID, TransactionType,
                    Amount, Rate, TotalAmount, Description)
                   VALUES
                   (:customer_id, :currency_id, :user_id, :transaction_type,
                    :amount, :rate, :total_amount, :description)
                   RETURNING TransactionID INTO :transaction_id""",
                {
                    "customer_id": customer_id,
                    "currency_id": currency_id,
                    "user_id": user_id,
                    "transaction_type": transaction_type,
                    "amount": amount,
                    "rate": rate,
                    "total_amount": total_amount,
                    "description": description,
                    "transaction_id": transaction_id,
                },
            )
            new_id = int(transaction_id.getvalue()[0])

            foreign_direction = "IN" if transaction_type == "BUY" else "OUT"
            afn_direction = "OUT" if transaction_type == "BUY" else "IN"
            cursor.executemany(
                """INSERT INTO CashMovements
                   (TransactionID, CurrencyID, Direction, Amount, Description)
                   VALUES (:transaction_id, :currency_id, :direction, :amount, :description)""",
                [
                    {
                        "transaction_id": new_id,
                        "currency_id": currency_id,
                        "direction": foreign_direction,
                        "amount": amount,
                        "description": f"{transaction_type} foreign currency",
                    },
                    {
                        "transaction_id": new_id,
                        "currency_id": afn_currency_id,
                        "direction": afn_direction,
                        "amount": total_amount,
                        "description": f"{transaction_type} AFN settlement",
                    },
                ],
            )

        connection.commit()
        return jsonify({
            "message": "Transaction and cash movements created.",
            "transaction_id": new_id,
            "total_amount": total_amount,
        }), 201
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.errorhandler(oracledb.Error)
def handle_oracle_error(error):
    app.logger.exception("Oracle database error")
    return jsonify({"error": "Database operation failed. Check the server log."}), 500


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
