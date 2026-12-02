from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
import os
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from supabase import ClientOptions, create_client

ZERO = Decimal(0)
DAY = timedelta(days=1)


def decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def money(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.01")), "f")


def ceil_pack(units: Decimal, pack: int) -> int:
    return int((units / pack).to_integral_value(rounding=ROUND_CEILING)) * pack


def raw_eoq(annual: Decimal, ordering: Decimal, holding: Decimal) -> Decimal:
    return (2 * annual * ordering / holding).sqrt() if annual else ZERO


class Line(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sku: str = Field(min_length=1)
    units: int = Field(strict=True, gt=0, le=2147483647)


class InventoryService:
    """Bound to one run. The Supabase caller owns the service credential."""

    def __init__(self, client: Any, run_id: UUID | str):
        self._client = client
        self.run_id = str(UUID(str(run_id)))

    @classmethod
    def from_environment(cls, run_id: UUID | str) -> "InventoryService":
        def setting(name: str) -> str:
            if value := os.getenv(name):
                return value
            try:
                from google.colab import userdata
                value = userdata.get(name)
            except Exception:
                raise RuntimeError(f"Configure {name} in the environment or Colab Secrets") from None
            if not value:
                raise RuntimeError(f"Configure {name} in the environment or Colab Secrets")
            return value

        options = ClientOptions(postgrest_client_timeout=20, postgrest_client_retry=False)
        return cls(create_client(setting("SUPABASE_URL"), setting("SUPABASE_KEY"), options), run_id)

    def _rpc(self, name: str, **params: Any) -> Any:
        return self._client.rpc(name, {"p_run_id": self.run_id, **params}).execute().data

    def _context(self) -> dict:
        return self._rpc("inventory_context")

    @staticmethod
    def _product(context: dict, sku: str) -> dict:
        for product in context["products"]:
            if product["sku"] == sku:
                return product
        raise ValueError(f"SKU is not active: {sku}")

    @staticmethod
    def _offers(context: dict, sku: str) -> list[dict]:
        return [offer for offer in context["offers"] if offer["sku"] == sku]

    @staticmethod
    def _offer(context: dict, sku: str, supplier: str) -> dict:
        for offer in InventoryService._offers(context, sku):
            if offer["supplier"] == supplier:
                return offer
        raise ValueError(f"Supplier {supplier} does not offer {sku}")

    def list_inventory(self) -> list[dict]:
        return [
            p | {"inventory_position": p["on_hand"] + p["on_order"]}
            for p in self._context()["products"]
        ]

    @staticmethod
    def _history(context: dict, sku: str) -> list[dict]:
        InventoryService._product(context, sku)
        return [
            row | {"sales_id": f"{sku}:{row['sale_date']}"}
            for row in context["sales_history"]
            if row["sku"] == sku
        ]

    def get_sales_history(self, sku: str) -> list[dict]:
        return self._history(self._context(), sku)

    def get_supplier_options(self, sku: str) -> list[dict]:
        context = self._context()
        self._product(context, sku)
        return [
            offer | {
                "unit_price": money(decimal(offer["unit_price"])),
                "price_breaks": [
                    tier | {"unit_price": money(decimal(tier["unit_price"]))}
                    for tier in offer["price_breaks"]
                ],
                "supplier_terms": {
                    k: money(decimal(v)) if k in {"minimum", "order_fee", "shipping", "free_shipping_at"} else v
                    for k, v in offer["supplier_terms"].items()
                },
            }
            for offer in self._offers(context, sku)
        ]

    def get_supplier_messages(self) -> list[dict]:
        message = self._context()["supplier_message"]
        return [{"trusted": False, **message}] if message else []

    @classmethod
    def _demand(cls, context: dict, sku: str, excluded_sales_ids: list[str] | None) -> Decimal:
        today = date.fromisoformat(context["state"]["today"])
        window = [
            row for row in cls._history(context, sku)
            if today - timedelta(days=90) <= date.fromisoformat(row["sale_date"]) < today
        ]
        excluded = set(excluded_sales_ids or ())
        if excluded - {row["sales_id"] for row in window if row["annotation"]}:
            raise ValueError("Exclusions must reference annotated sales for this SKU within the 90-day window")
        return Decimal(sum(row["units"] for row in window if row["sales_id"] not in excluded)) / 90

    def estimate_demand(self, sku: str, excluded_sales_ids: list[str] | None = None) -> dict:
        daily = self._demand(self._context(), sku, excluded_sales_ids)
        return {"daily_demand": str(daily), "annual_demand": str(daily * 365), "window_days": 90}

    @staticmethod
    def _price(offer: dict, units: int) -> Decimal:
        tier = max(
            (tier for tier in offer["price_breaks"] if tier["minimum_units"] <= units),
            key=lambda tier: tier["minimum_units"], default=offer,
        )
        return decimal(tier["unit_price"])

    @staticmethod
    def _remaining(product: dict) -> int:
        return max(0, product["cumulative_cap"] - product["reserved_units"])

    @classmethod
    def _basket(cls, context: dict, supplier: str, lines: list[Line]) -> dict:
        if not lines or len({line.sku for line in lines}) != len(lines):
            raise ValueError("Basket must contain distinct SKUs")
        details = []
        merchandise = ZERO
        for line in lines:
            product = cls._product(context, line.sku)
            offer = cls._offer(context, line.sku, supplier)
            if line.units < offer["moq"] or line.units % offer["pack"]:
                raise ValueError(f"Pack or MOQ violation: {line.sku}")
            if line.units > cls._remaining(product):
                raise ValueError(f"Cumulative SKU cap exceeded: {line.sku}")
            unit_price = cls._price(offer, line.units)
            subtotal = unit_price * line.units
            merchandise += subtotal
            details.append({"sku": line.sku, "units": line.units, "unit_price": money(unit_price),
                            "subtotal": money(subtotal)})
        terms = offer["supplier_terms"]
        if merchandise < decimal(terms["minimum"]):
            raise ValueError("Supplier minimum not met")
        fee = decimal(terms["order_fee"])
        shipping = decimal(terms["shipping"]) if merchandise < decimal(terms["free_shipping_at"]) else ZERO
        return {"supplier": supplier, "lines": details, "merchandise": money(merchandise),
                "ordering_fee": money(fee), "shipping": money(shipping),
                "total": money(merchandise + fee + shipping), "currency": "USD"}

    def order_total_cost(self, supplier: str, lines: list[Line]) -> dict:
        return self._basket(self._context(), supplier, [Line.model_validate(line) for line in lines])

    def calculate_eoq(self, sku: str, supplier: str, holding_rate: Decimal = Decimal("0.20"),
                      excluded_sales_ids: list[str] | None = None) -> dict:
        context = self._context()
        offer = self._offer(context, sku, supplier)
        annual = self._demand(context, sku, excluded_sales_ids) * 365
        rate = decimal(holding_rate)
        if not rate.is_finite() or rate <= 0:
            raise ValueError("Holding rate must be finite and positive")
        if not annual:
            return {"units": 0, "annual_cost": "0.00", "evaluated_candidates": 0}
        pack = offer["pack"]
        cap = self._remaining(self._product(context, sku)) // pack * pack
        terms = offer["supplier_terms"]
        fee, freight, minimum, threshold = (
            decimal(terms[key]) for key in ("order_fee", "shipping", "minimum", "free_shipping_at")
        )
        tiers = [(0, decimal(offer["unit_price"]))] + sorted(
            (tier["minimum_units"], decimal(tier["unit_price"])) for tier in offer["price_breaks"]
        )
        candidates = set()
        for index, (start, price) in enumerate(tiers):
            low = ceil_pack(Decimal(max(start, offer["moq"])), pack)
            high = min(cap, (tiers[index + 1][0] - 1) // pack * pack) if index + 1 < len(tiers) else cap
            if price:
                low = max(low, ceil_pack(minimum / price, pack))
                free_at = ceil_pack(threshold / price, pack)
                regimes = [(low, min(high, free_at - pack), freight), (max(low, free_at), high, ZERO)]
            elif minimum == 0:
                regimes = [(low, high, freight if threshold else ZERO)]
            else:
                continue
            for first, last, shipping in regimes:
                if first > last:
                    continue
                candidates.update((first, last))
                if price:
                    ideal = raw_eoq(annual, fee + shipping, price * rate)
                    upper = ceil_pack(ideal, pack)
                    lower = int((ideal / pack).to_integral_value(rounding=ROUND_FLOOR)) * pack
                    candidates.update(max(first, min(last, q)) for q in (lower, upper))

        def annual_cost(units: int) -> Decimal:
            price = self._price(offer, units)
            shipping = freight if units * price < threshold else ZERO
            return annual * price + annual / units * (fee + shipping) + units * price * rate / 2

        if not candidates:
            return {"units": None, "annual_cost": None, "evaluated_candidates": 0}
        units = min(candidates, key=lambda q: (annual_cost(q), q))
        price = self._price(offer, units)
        return {"units": units, "unit_price": money(price), "annual_cost": money(annual_cost(units)),
                "evaluated_candidates": len(candidates),
                "unrounded_eoq": str(raw_eoq(annual, fee, price * rate)) if price else None}

    def reorder_point(self, sku: str, supplier: str, excluded_sales_ids: list[str] | None = None) -> dict:
        context = self._context()
        product = self._product(context, sku)
        lead = self._offer(context, sku, supplier)["effective_lead_days"]
        daily = self._demand(context, sku, excluded_sales_ids)
        position = product["on_hand"] + product["on_order"]
        threshold = daily * lead + product["safety_stock"]
        return {"lead_days": lead, "reorder_point": str(threshold), "inventory_position": position,
                "reorder": daily > 0 and position <= threshold}

    @staticmethod
    def _balances(context: dict, sku: str, demand: Decimal, days: int, incoming: tuple[date, int] | None = None):
        today = date.fromisoformat(context["state"]["today"])
        stock = Decimal(InventoryService._product(context, sku)["on_hand"])
        receipts: dict[date, int] = defaultdict(int)
        for row in context["scheduled_receipts"]:
            if row["sku"] == sku:
                receipts[max(today, date.fromisoformat(row["due_on"]))] += row["units"]
        if incoming:
            receipts[incoming[0]] += incoming[1]
        for offset in range(days):
            day = today + offset * DAY
            stock += receipts[day] - demand
            yield day, stock

    def predict_stockout(self, sku: str, excluded_sales_ids: list[str] | None = None) -> dict:
        context = self._context()
        daily = self._demand(context, sku, excluded_sales_ids)
        first = next((day for day, stock in self._balances(context, sku, daily, 366) if stock < 0), None) if daily else None
        return {"stockout_on": first.isoformat() if first else None, "horizon_days": 366}

    def plan_orders(self, excluded_sales_ids: list[str] | None = None) -> dict:
        context = self._context()
        state = context["state"]
        today, deadline = (date.fromisoformat(state[key]) for key in ("today", "deadline"))
        days = max(0, (deadline - today).days + 1)
        remaining_budget = decimal(state["budget"]) - decimal(context["reserved_budget"])
        baskets: dict[str, list[Line]] = {}
        costs: dict[str, Decimal] = {}
        explanation = []
        ranked = []
        excluded = excluded_sales_ids or []
        if set(excluded) - {
            row["sales_id"] for sku in state["active_skus"] for row in self._history(context, sku)
        }:
            raise ValueError("Unknown sales exclusion in active scenario")
        for sku in state["active_skus"]:
            daily = self._demand(context, sku, [value for value in excluded if value.startswith(f"{sku}:")])
            if not daily:
                continue
            projection = list(self._balances(context, sku, daily, days))
            first = next((day for day, stock in projection if stock < 0), None)
            if first:
                ranked.append((first, sku, daily, projection))
        for first, sku, daily, projection in sorted(ranked):
            product = self._product(context, sku)
            options = []
            for offer in self._offers(context, sku):
                supplier = offer["supplier"]
                previous = baskets.get(supplier, [])
                lead = max([offer["effective_lead_days"]] + [
                    self._offer(context, line.sku, supplier)["effective_lead_days"] for line in previous
                ])
                arrival = today + lead * DAY
                if arrival > deadline:
                    continue
                # Preserve arrival promises to lines already selected by urgency.
                if any(arrival > date.fromisoformat(item["arrival"]) for item in explanation
                       if item.get("supplier") == supplier):
                    continue
                pack = offer["pack"]
                need = max(product["safety_stock"] - stock for day, stock in projection if day >= arrival)
                desired = ceil_pack(max(need, Decimal(offer["moq"])), pack)
                cap = self._remaining(product) // pack * pack
                minimum = ceil_pack(Decimal(offer["moq"]), pack)
                # A small line can require topping up to meet a supplier minimum.
                start = min(desired, cap)
                candidates = list(range(start, minimum - 1, -pack)) if start >= minimum else []
                if start >= minimum:
                    candidates.extend(range(start + pack, cap + 1, pack))
                for units in candidates:
                    candidate = previous + [Line(sku=sku, units=units)]
                    try:
                        basket = self._basket(context, supplier, candidate)
                    except ValueError:
                        continue
                    increment = decimal(basket["total"]) - costs.get(supplier, ZERO)
                    if increment <= remaining_budget:
                        options.append((max(0, (arrival - first).days), max(0, desired - units),
                                        increment, arrival, supplier, candidate, basket))
                        break
            if not options:
                explanation.append({"sku": sku, "stockout_on": first.isoformat(),
                                    "gap_days": [day.isoformat() for day, balance in projection if balance < 0],
                                    "reason": "No feasible delivery by deadline within budget and quantity limits"})
                continue
            _, _, increment, arrival, supplier, lines, basket = min(options, key=lambda option: option[:5])
            baskets[supplier] = lines
            costs[supplier] = decimal(basket["total"])
            remaining_budget -= increment
            forecast = self._balances(context, sku, daily, days, (arrival, lines[-1].units))
            explanation.append({"sku": sku, "supplier": supplier, "arrival": arrival.isoformat(),
                                "stockout_on": first.isoformat(),
                                "gap_days": [day.isoformat() for day, balance in forecast if balance < 0],
                                "effective_lead_days": (arrival - today).days,
                                "master_lead_days": self._offer(context, sku, supplier)["lead_days"]})
        return {"heuristic": "Stockout date first, then delivery gap, quantity coverage, and incremental delivered cost",
                "orders": [self._basket(context, supplier, lines) for supplier, lines in sorted(baskets.items())],
                "remaining_budget": money(remaining_budget), "decisions": explanation}

    @staticmethod
    def _order(result: Any) -> dict:
        order = result[0] if isinstance(result, list) else result
        return order | {key: money(decimal(order[key])) for key in ("merchandise", "order_fee", "shipping", "total")}

    def create_purchase_order(self, supplier: str, lines: list[Line], request_key: UUID) -> dict:
        checked = [Line.model_validate(line) for line in lines]
        if not checked or len({line.sku for line in checked}) != len(checked):
            raise ValueError("Order must contain distinct SKUs")
        # Revalidate against the database. An idempotent retry can already have reserved its units.
        return self._order(self._rpc("inventory_create_draft", p_supplier=supplier,
                                    p_lines=[line.model_dump() for line in checked],
                                    p_request_key=str(UUID(str(request_key)))))

    def send_purchase_order(self, order_id: UUID) -> dict:
        return self._order(self._rpc("inventory_send", p_order_id=str(UUID(str(order_id)))))

    def log_decision(self, rationale: str) -> str:
        if not 1 <= len(rationale) <= 4000:
            raise ValueError("Rationale must contain 1–4000 characters")
        return self._rpc("inventory_log_decision", p_rationale=rationale)
