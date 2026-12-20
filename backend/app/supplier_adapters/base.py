from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol

from backend.app.offer_contracts import offer_fingerprint
from backend.app.ozon_monitor_offer import OZON_EXACT_CARD_VERSION, ozon_exact_offer_identity


class AccessStrategy(StrEnum):
    DIRECT_HTTP = "direct_http"
    PUBLIC_API = "public_api"
    BROWSER = "browser"
    CACHED = "cached"
    FIXTURE = "fixture"
    REGISTRY = "registry"


@dataclass(frozen=True, slots=True)
class AdapterRequest:
    supplier_product_id: int
    url: str
    external_id: str

    def __post_init__(self) -> None:
        if self.supplier_product_id < 1:
            raise ValueError("supplier_product_id must be positive")
        if not self.url.strip():
            raise ValueError("url must not be empty")
        if not self.external_id.strip():
            raise ValueError("external_id must not be empty")


@dataclass(frozen=True, slots=True)
class NormalizedOffer:
    supplier_product_id: int
    price: Decimal | None
    old_price: Decimal | None
    available: bool | None
    stock: int | None
    delivery_days: int | None
    seller: str | None
    adapter_schema_version: str
    observed_at: datetime
    raw_metadata: dict[str, Any] = field(default_factory=dict)
    currency: str | None = None

    def __post_init__(self) -> None:
        if self.supplier_product_id < 1:
            raise ValueError("supplier_product_id must be positive")
        if self.price is not None and self.price < 0:
            raise ValueError("price must not be negative")
        if self.old_price is not None and self.old_price < 0:
            raise ValueError("old_price must not be negative")
        if self.stock is not None and self.stock < 0:
            raise ValueError("stock must not be negative")
        if self.delivery_days is not None and self.delivery_days < 0:
            raise ValueError("delivery_days must not be negative")
        if not self.adapter_schema_version.strip():
            raise ValueError("adapter_schema_version must not be empty")
        if self.observed_at.tzinfo is None:
            raise ValueError("observed_at must be timezone-aware")
        if self.currency is not None:
            normalized = self.currency.strip().upper()
            if len(normalized) != 3 or not normalized.isalpha():
                raise ValueError("currency must be a three-letter ISO code or null")
            object.__setattr__(self, "currency", normalized)

    @property
    def fingerprint(self) -> str:
        identity = None
        if self.adapter_schema_version == OZON_EXACT_CARD_VERSION:
            identity = ozon_exact_offer_identity(
                self.raw_metadata, str(self.raw_metadata.get("offer_product_url") or ""),
            )
        return offer_fingerprint(
            supplier_product_id=self.supplier_product_id,
            price=self.price,
            available=self.available,
            stock=self.stock,
            delivery_days=self.delivery_days,
            seller=self.seller,
            adapter_schema_version=self.adapter_schema_version,
            currency=self.currency,
            offer_identity=identity,
        )


class SupplierAdapter(Protocol):
    code: str
    access_strategy: AccessStrategy | str

    async def fetch(self, request: AdapterRequest) -> NormalizedOffer:
        """Fetch one supplier card and return normalized business facts."""
