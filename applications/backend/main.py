import os
import socket
from decimal import Decimal

import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(
    title="Order Management API",
    description="Highly Available Kubernetes Application",
    version="1.0.0",
)


# PostgreSQL connection
def get_connection():
    return psycopg.connect(
        host=os.environ["DB_HOST"],
        port=os.getenv("DB_PORT", "5432"),
        dbname=os.environ["DB_NAME"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        connect_timeout=5,
        options="-c statement_timeout=5000",
        row_factory=dict_row,
    )


# Input validation
class Order(BaseModel):
    customer_name: str = Field(min_length=1, max_length=100)
    product_name: str = Field(min_length=1, max_length=100)
    quantity: int = Field(gt=0)
    price: Decimal = Field(ge=0, max_digits=10, decimal_places=2)


class OrderStatus(BaseModel):
    status: str = Field(pattern="^(PENDING|PROCESSING|COMPLETED|CANCELLED)$")


# Database error handling
@app.exception_handler(psycopg.Error)
async def database_error(request, exc):
    from fastapi.responses import JSONResponse

    return JSONResponse(
        status_code=503, content={"detail": "Database operation unavailable"}
    )


# Application information
@app.get("/")
def home():
    return {
        "application": "Order Management API",
        "version": "1.0.0",
        "hostname": socket.gethostname(),
    }


# Liveness probe
@app.get("/healthz")
def health():
    return {"status": "healthy"}


# Readiness probe
@app.get("/readyz")
def readiness():
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()

    return {"status": "ready"}


# Retrieve all orders
@app.get("/api/orders")
def get_orders():
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM orders ORDER BY id")
            return cur.fetchall()


# Retrieve a single order
@app.get("/api/orders/{order_id}")
def get_order(order_id: int):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM orders WHERE id = %s", (order_id,))
            order = cur.fetchone()

    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")

    return order


# Create an order
@app.post("/api/orders", status_code=201)
def create_order(order: Order):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO orders
                (customer_name, product_name, quantity, price)
                VALUES (%s, %s, %s, %s)
                RETURNING *
                """,
                (order.customer_name, order.product_name, order.quantity, order.price),
            )
            return cur.fetchone()


# Update order status
@app.patch("/api/orders/{order_id}")
def update_order(order_id: int, order: OrderStatus):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE orders
                SET status = %s
                WHERE id = %s
                RETURNING *
                """,
                (order.status, order_id),
            )
            result = cur.fetchone()

    if result is None:
        raise HTTPException(status_code=404, detail="Order not found")

    return result


# Delete an order
@app.delete("/api/orders/{order_id}")
def delete_order(order_id: int):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM orders WHERE id = %s RETURNING id", (order_id,))
            result = cur.fetchone()

    if result is None:
        raise HTTPException(status_code=404, detail="Order not found")

    return {"message": "Order deleted", "id": order_id}
