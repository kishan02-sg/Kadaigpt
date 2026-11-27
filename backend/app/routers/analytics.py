"""
KadaiGPT - Advanced Analytics Router
Business intelligence, reporting, and predictive analytics
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, and_
from datetime import date as CalendarDate
from datetime import datetime, time, timedelta, timezone
from typing import Optional
import random

from app.database import get_db
from app.routers.auth import get_current_user
from app.models import Bill, BillItem, BillStatus, Category, PaymentMethod, Product, User, UserRole
from app.rbac import require_min_role

router = APIRouter(prefix="/analytics", tags=["Analytics"])


# ═══════════════════════════════════════════════════════════════════
# Sales Analytics
# ═══════════════════════════════════════════════════════════════════

STORE_TZ = timezone(timedelta(hours=5, minutes=30))
PAYMENT_LABELS = {
    PaymentMethod.CASH: ("Cash", "#22c55e"),
    PaymentMethod.UPI: ("UPI", "#3b82f6"),
    PaymentMethod.CARD: ("Card", "#8b5cf6"),
    PaymentMethod.CREDIT: ("Credit", "#f59e0b"),
}
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _utc(value: datetime) -> datetime:
    # SQLite returns naive UTC timestamps for timezone-aware ORM columns.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _period_bounds(period: str, now: datetime) -> tuple[datetime, datetime]:
    """Return the previous and current calendar period starts in store time."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period in {"day", "today"}:
        return midnight - timedelta(days=1), midnight
    if period == "week":
        start = midnight - timedelta(days=midnight.weekday())
        return start - timedelta(weeks=1), start
    if period == "quarter":
        start = midnight.replace(month=((midnight.month - 1) // 3) * 3 + 1, day=1)
        previous = (start - timedelta(days=1)).replace(month=10 if start.month == 1 else start.month - 3, day=1)
        return previous, start
    if period == "year":
        start = midnight.replace(month=1, day=1)
        return start.replace(year=start.year - 1), start
    start = midnight.replace(day=1)
    return (start - timedelta(days=1)).replace(day=1), start


def _completed_sales(store_id: int, start: datetime, end: datetime):
    return (
        Bill.store_id == store_id,
        Bill.status == BillStatus.COMPLETED,
        Bill.bill_date >= start.astimezone(timezone.utc),
        Bill.bill_date < end.astimezone(timezone.utc),
    )


async def _top_products(db: AsyncSession, filters, limit: int):
    quantity = func.sum(BillItem.quantity)
    revenue = func.sum(BillItem.total)
    rows = await db.execute(
        select(BillItem.product_name, Category.name, quantity, revenue)
        .join(Bill, Bill.id == BillItem.bill_id)
        .outerjoin(Product, and_(Product.id == BillItem.product_id, Product.store_id == Bill.store_id))
        .outerjoin(Category, and_(Category.id == Product.category_id, Category.store_id == Bill.store_id))
        .where(*filters)
        .group_by(BillItem.product_id, BillItem.product_name, Category.name)
        .order_by(quantity.desc(), BillItem.product_name)
        .limit(limit)
    )
    return [
        {"rank": rank, "name": name, "category": category or "Uncategorized",
         "quantity_sold": count, "revenue": round(amount, 2)}
        for rank, (name, category, count, amount) in enumerate(rows, 1)
    ]


@router.get("/sales/overview")
async def get_sales_overview(
    period: str = Query("month", pattern="^(today|day|week|month|quarter|year)$"),
    current_user: User = Depends(require_min_role(UserRole.MANAGER)),
    db: AsyncSession = Depends(get_db),
):
    """Get completed sales and a comparison with the previous period."""
    now = datetime.now(STORE_TZ)
    previous_start, start = _period_bounds(period, now)
    filters = _completed_sales(current_user.store_id, start, now)
    rows = (await db.execute(
        select(Bill.bill_date, Bill.total_amount, Bill.payment_method, Bill.customer_phone).where(*filters)
    )).all()
    previous_sales, previous_count = (await db.execute(
        select(func.coalesce(func.sum(Bill.total_amount), 0), func.count(Bill.id))
        .where(*_completed_sales(current_user.store_id, previous_start, start))
    )).one()

    days = dict.fromkeys(DAY_NAMES, 0.0)
    hours = dict.fromkeys(range(24), 0.0)
    payments = {method.value.lower(): 0.0 for method in PAYMENT_LABELS}
    phones = set()
    for timestamp, amount, method, phone in rows:
        local = _utc(timestamp).astimezone(STORE_TZ)
        days[DAY_NAMES[local.weekday()]] += amount
        hours[local.hour] += amount
        if method:
            payments[method.value.lower()] += amount
        if phone:
            phones.add(phone)

    total_sales = round(sum(row.total_amount for row in rows), 2)
    growth = round((total_sales - previous_sales) / previous_sales * 100, 1) if previous_sales else 0
    top_products = await _top_products(db, filters, 5)
    average = round(total_sales / len(rows), 2) if rows else 0
    return {
        "period": period,
        "data_source": "store",
        "total_sales": total_sales,
        "total_bills": len(rows),
        "avg_bill_value": average,
        "growth": growth,
        "top_products": [
            {"name": row["name"], "quantity": row["quantity_sold"]} for row in top_products
        ],
        "sales_by_day": [{"day": day, "sales": round(value, 2)} for day, value in days.items()],
        "sales_by_hour": [{"hour": f"{hour:02d}:00", "sales": round(value, 2)} for hour, value in hours.items()],
        "payment_breakdown": {key: round(value, 2) for key, value in payments.items()},
        "current": {
            "start_date": start.isoformat(), "end_date": now.isoformat(),
            "total_sales": total_sales, "total_bills": len(rows),
            "average_bill_value": average, "unique_customers": len(phones),
        },
        "previous": {"total_sales": round(previous_sales, 2), "total_bills": previous_count},
        "change": {"sales_change": growth, "trend": "up" if growth > 0 else "down" if growth < 0 else "flat"},
    }


@router.get("/sales/hourly")
async def get_hourly_sales(
    date: Optional[CalendarDate] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get hourly completed sales for a store-local calendar day."""
    sales_day = date or datetime.now(STORE_TZ).date()
    start = datetime.combine(sales_day, time.min, tzinfo=STORE_TZ)
    rows = await db.execute(
        select(Bill.bill_date, Bill.total_amount)
        .where(*_completed_sales(current_user.store_id, start, start + timedelta(days=1)))
    )
    hours = [{"hour": f"{hour:02d}:00", "sales": 0.0, "bills": 0} for hour in range(24)]
    for timestamp, amount in rows:
        bucket = hours[_utc(timestamp).astimezone(STORE_TZ).hour]
        bucket["sales"] += amount
        bucket["bills"] += 1
    for bucket in hours:
        bucket["sales"] = round(bucket["sales"], 2)
    peak = max(hours, key=lambda bucket: bucket["sales"])
    return {
        "date": sales_day.isoformat(), "data_source": "store", "hourly_data": hours,
        "peak_hour": peak["hour"] if peak["sales"] > 0 else None,
        "total_sales": round(sum(bucket["sales"] for bucket in hours), 2),
    }


@router.get("/sales/by-payment")
async def get_sales_by_payment_method(
    period: str = Query("month", pattern="^(week|month|quarter)$"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    now = datetime.now(STORE_TZ)
    _, start = _period_bounds(period, now)
    amounts = dict((await db.execute(
        select(Bill.payment_method, func.sum(Bill.total_amount))
        .where(*_completed_sales(current_user.store_id, start, now))
        .group_by(Bill.payment_method)
    )).all())
    total = sum(amounts.values())
    return {
        "period": period, "data_source": "store", "total_sales": round(total, 2),
        "breakdown": [
            {"method": label, "amount": round(amounts.get(method, 0), 2),
             "percentage": round(amounts.get(method, 0) / total * 100, 1) if total else 0,
             "color": color}
            for method, (label, color) in PAYMENT_LABELS.items()
        ],
    }


@router.get("/products/top-selling")
async def get_top_selling_products(
    limit: int = Query(10, ge=1, le=50),
    period: str = Query("month", pattern="^(week|month|quarter)$"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    now = datetime.now(STORE_TZ)
    _, start = _period_bounds(period, now)
    filters = _completed_sales(current_user.store_id, start, now)
    products = await _top_products(db, filters, limit)
    total = await db.scalar(
        select(func.coalesce(func.sum(BillItem.total), 0)).join(Bill).where(*filters)
    )
    return {"period": period, "data_source": "store", "products": products, "total_revenue": round(total, 2)}


@router.get("/products/slow-moving")
async def get_slow_moving_products(
    limit: int = Query(10, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Find stocked items with no completed sale in the last seven days."""
    now = datetime.now(timezone.utc)
    last_sold = (
        select(BillItem.product_id.label("product_id"), func.max(Bill.bill_date).label("sold_at"))
        .join(Bill)
        .where(Bill.store_id == current_user.store_id, Bill.status == BillStatus.COMPLETED)
        .group_by(BillItem.product_id)
        .subquery()
    )
    activity = func.coalesce(last_sold.c.sold_at, Product.created_at)
    rows = await db.execute(
        select(Product.name, Product.current_stock, last_sold.c.sold_at)
        .outerjoin(last_sold, last_sold.c.product_id == Product.id)
        .where(
            Product.store_id == current_user.store_id,
            Product.is_active.is_(True),
            Product.current_stock > 0,
            activity <= now - timedelta(days=7),
        )
        .order_by(activity, Product.id)
        .limit(limit)
    )
    return {
        "data_source": "store",
        "products": [
            {"name": name, "stock": stock, "days_since_last_sale": (now - _utc(sold)).days if sold else None}
            for name, stock, sold in rows
        ],
        "recommendations": ["Review stock and reorder quantities for slow-moving items"],
    }


@router.get("/products/categories")
async def get_category_performance(
    period: str = Query("month", pattern="^(week|month|quarter)$"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get line-item revenue and quantities grouped by current category."""
    now = datetime.now(STORE_TZ)
    _, start = _period_bounds(period, now)
    revenue = func.sum(BillItem.total)
    rows = (await db.execute(
        select(Category.name, Category.color, revenue, func.sum(BillItem.quantity))
        .join(Bill, Bill.id == BillItem.bill_id)
        .outerjoin(Product, and_(Product.id == BillItem.product_id, Product.store_id == Bill.store_id))
        .outerjoin(Category, and_(Category.id == Product.category_id, Category.store_id == Bill.store_id))
        .where(*_completed_sales(current_user.store_id, start, now))
        .group_by(Category.id, Category.name, Category.color)
        .order_by(revenue.desc())
    )).all()
    total = sum(row[2] for row in rows)
    return {
        "period": period, "data_source": "store", "total_revenue": round(total, 2),
        "categories": [
            {"name": name or "Uncategorized", "color": color or "#087b60", "revenue": round(amount, 2),
             "percentage": round(amount / total * 100, 1) if total else 0, "products_sold": quantity}
            for name, color, amount, quantity in rows
        ],
    }


@router.get("/customers/overview")
async def get_customer_overview(
    current_user: User = Depends(get_current_user)
):
    """Get customer analytics overview"""
    total_customers = random.randint(200, 500)
    
    return {
        "data_source": "demo",
        "total_customers": total_customers,
        "new_this_month": random.randint(20, 50),
        "repeat_rate": round(random.uniform(60, 85), 1),
        "average_lifetime_value": random.randint(5000, 15000),
        "segments": [
            {"name": "Platinum", "count": int(total_customers * 0.05), "color": "#e5e4e2", "avg_spend": 25000},
            {"name": "Gold", "count": int(total_customers * 0.15), "color": "#ffd700", "avg_spend": 15000},
            {"name": "Silver", "count": int(total_customers * 0.30), "color": "#c0c0c0", "avg_spend": 8000},
            {"name": "Bronze", "count": int(total_customers * 0.50), "color": "#cd7f32", "avg_spend": 3000}
        ],
        "top_customers": [
            {"name": "Lakshmi Stores", "total_spent": random.randint(50000, 100000), "visits": random.randint(50, 100)},
            {"name": "Kumar Provision", "total_spent": random.randint(40000, 80000), "visits": random.randint(40, 80)},
            {"name": "Ganesh Trading", "total_spent": random.randint(30000, 60000), "visits": random.randint(30, 60)}
        ]
    }


@router.get("/customers/retention")
async def get_customer_retention(
    current_user: User = Depends(get_current_user)
):
    """Get customer retention analytics"""
    months = ["Aug", "Sep", "Oct", "Nov", "Dec", "Jan"]
    
    return {
        "data_source": "demo",
        "monthly_retention": [
            {"month": m, "rate": round(random.uniform(70, 90), 1)} for m in months
        ],
        "churn_rate": round(random.uniform(5, 15), 1),
        "at_risk_customers": random.randint(10, 30),
        "recommendations": [
            "Send personalized offers to at-risk customers",
            "Implement loyalty program for return customers",
            "Follow up with customers who haven't purchased in 30 days"
        ]
    }


# ═══════════════════════════════════════════════════════════════════
# Inventory Analytics
# ═══════════════════════════════════════════════════════════════════

@router.get("/inventory/health")
async def get_inventory_health(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Report current stock and its value at purchase cost."""
    rows = (await db.execute(
        select(Product.current_stock, Product.min_stock_alert, Product.cost_price, Product.expiry_date)
        .where(Product.store_id == current_user.store_id, Product.is_active.is_(True))
    )).all()
    counts = dict.fromkeys(("healthy", "low_stock", "out_of_stock", "expiring_soon"), 0)
    today = datetime.now(STORE_TZ).date()
    value = 0.0
    for stock, minimum, cost, expiry in rows:
        stock = max(stock or 0, 0)
        value += stock * (cost or 0)
        status = "out_of_stock" if stock == 0 else "low_stock" if stock <= (minimum or 0) else "healthy"
        counts[status] += 1
        if stock and expiry and today <= expiry.date() <= today + timedelta(days=30):
            counts["expiring_soon"] += 1
    return {
        "data_source": "store", "total_products": len(rows), "total_value": round(value, 2),
        "health_score": round(counts["healthy"] / len(rows) * 100, 1) if rows else None,
        "status_breakdown": counts,
        "turnover_rate": None, "dead_stock_value": None,
    }


@router.get("/inventory/predictions")
async def get_inventory_predictions(
    current_user: User = Depends(get_current_user)
):
    """Get AI-powered inventory predictions"""
    return {
        "data_source": "demo",
        "reorder_suggestions": [
            {"product": "Basmati Rice 5kg", "current_stock": 15, "predicted_demand": 45, "reorder_qty": 30, "urgency": "high"},
            {"product": "Toor Dal 1kg", "current_stock": 8, "predicted_demand": 25, "reorder_qty": 20, "urgency": "high"},
            {"product": "Sugar 1kg", "current_stock": 50, "predicted_demand": 80, "reorder_qty": 40, "urgency": "medium"},
            {"product": "Refined Oil 1L", "current_stock": 25, "predicted_demand": 40, "reorder_qty": 20, "urgency": "medium"}
        ],
        "demand_forecast": {
            "next_7_days": random.randint(50000, 100000),
            "next_30_days": random.randint(200000, 400000),
            "trending_up": ["Rice", "Dal", "Oil"],
            "trending_down": ["Premium items", "Imported goods"]
        },
        "seasonal_insights": [
            "Festival season approaching - stock up on sweets and snacks",
            "Monsoon expected next month - increase umbrella and rainwear stock"
        ]
    }


# ═══════════════════════════════════════════════════════════════════
# Financial Analytics
# ═══════════════════════════════════════════════════════════════════

@router.get("/financial/profit-loss")
async def get_profit_loss(
    period: str = Query("month", enum=["week", "month", "quarter", "year"]),
    current_user: User = Depends(get_current_user)
):
    """Get profit and loss statement"""
    revenue = random.randint(200000, 500000)
    cogs = int(revenue * random.uniform(0.6, 0.75))
    gross_profit = revenue - cogs
    
    expenses = {
        "rent": random.randint(15000, 30000),
        "salaries": random.randint(30000, 60000),
        "utilities": random.randint(5000, 15000),
        "marketing": random.randint(2000, 10000),
        "other": random.randint(5000, 20000)
    }
    
    total_expenses = sum(expenses.values())
    net_profit = gross_profit - total_expenses
    
    return {
        "data_source": "demo",
        "period": period,
        "revenue": revenue,
        "cost_of_goods_sold": cogs,
        "gross_profit": gross_profit,
        "gross_margin": round(gross_profit / revenue * 100, 1),
        "operating_expenses": expenses,
        "total_expenses": total_expenses,
        "net_profit": net_profit,
        "net_margin": round(net_profit / revenue * 100, 1),
        "trend": "up" if net_profit > 0 else "down"
    }


@router.get("/financial/cashflow")
async def get_cashflow(
    current_user: User = Depends(get_current_user)
):
    """Get cash flow analytics"""
    return {
        "data_source": "demo",
        "opening_balance": random.randint(100000, 300000),
        "inflows": {
            "cash_sales": random.randint(80000, 150000),
            "credit_collections": random.randint(20000, 50000),
            "other": random.randint(0, 10000)
        },
        "outflows": {
            "inventory_purchases": random.randint(50000, 100000),
            "operating_expenses": random.randint(30000, 60000),
            "loan_payments": random.randint(0, 20000)
        },
        "closing_balance": random.randint(120000, 350000),
        "pending_receivables": random.randint(30000, 80000),
        "pending_payables": random.randint(20000, 60000)
    }


# ═══════════════════════════════════════════════════════════════════
# Reports Generation
# ═══════════════════════════════════════════════════════════════════

@router.get("/reports/summary")
async def get_summary_report(
    period: str = Query("month", enum=["day", "week", "month", "quarter"]),
    current_user: User = Depends(require_min_role(UserRole.MANAGER))
):
    """Get comprehensive summary report"""
    return {
        "data_source": "demo",
        "period": period,
        "generated_at": datetime.utcnow().isoformat(),
        "sales": {
            "total": random.randint(100000, 300000),
            "growth": round(random.uniform(-5, 20), 1),
            "bills": random.randint(200, 600),
            "avg_bill": random.randint(400, 800)
        },
        "customers": {
            "total_served": random.randint(150, 400),
            "new": random.randint(20, 50),
            "returning": random.randint(100, 300)
        },
        "inventory": {
            "stock_value": random.randint(300000, 800000),
            "low_stock_items": random.randint(5, 15),
            "turnover": round(random.uniform(3, 7), 1)
        },
        "financials": {
            "revenue": random.randint(100000, 300000),
            "expenses": random.randint(30000, 80000),
            "profit": random.randint(50000, 200000),
            "margin": round(random.uniform(25, 45), 1)
        },
        "highlights": [
            "Sales increased by 15% compared to last period",
            "Customer retention rate improved to 78%",
            "Inventory turnover is optimal at 5.2x"
        ],
        "action_items": [
            "Reorder top 5 selling products before stock runs out",
            "Follow up on 3 customers with pending payments",
            "Review slow-moving items for potential discounts"
        ]
    }
