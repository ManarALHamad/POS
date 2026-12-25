"""Insert a small fictional catalog into one shop of an approved business.

Only for a verified local development database. Catalog data belongs to a
shop, so name the business by its slug (shown in the Superadmin console):

    python -m scripts.seed_dev --tenant-slug fictional-karak-house [--shop-code MAIN]
"""

import argparse
from decimal import Decimal

from sqlalchemy import select

from app.core.config import get_settings
from app.db.models import Category, Product, Shop, Tenant
from app.db.session import database_url_for, session_factory, set_rls_context


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tenant-slug", required=True)
    parser.add_argument("--shop-code", default="MAIN")
    args = parser.parse_args(argv)

    settings = get_settings()
    if settings.app_env.lower() != "development":
        raise SystemExit("Seed data may only be added when APP_ENV=development")
    url = database_url_for(settings)
    if url.host not in {"localhost", "127.0.0.1", "::1"} or "test" in (url.database or "").lower():
        raise SystemExit("Seed data requires a local, non-test development database")

    SessionLocal = session_factory(settings)
    catalog = {
        "Hot Drinks": [("DRK-001", "Karak Tea", "0.500"), ("DRK-002", "Arabic Coffee", "1.000")],
        "Bakery": [("BAK-001", "Date Cookie", "0.350"), ("BAK-002", "Cheese Fatayer", "0.750")],
    }
    with SessionLocal.begin() as session:
        tenant = session.scalar(select(Tenant).where(Tenant.slug == args.tenant_slug))
        if tenant is None or tenant.status != "active":
            raise SystemExit("No approved (active) business with that slug.")
        shop = session.scalar(select(Shop).where(Shop.tenant_id == tenant.id, Shop.code == args.shop_code.upper()))
        if shop is None:
            raise SystemExit("That business has no shop with this code.")
        set_rls_context(session, tenant_id=tenant.id)
        owned = {"tenant_id": tenant.id, "shop_id": shop.id}
        for category_name, products in catalog.items():
            category = session.scalar(
                select(Category).where(Category.shop_id == shop.id, Category.name == category_name)
            )
            if category is None:
                category = Category(name=category_name, description="Fictional development seed data", **owned)
                session.add(category)
                session.flush()
            for sku, name, price in products:
                if session.scalar(select(Product.id).where(Product.shop_id == shop.id, Product.sku == sku)) is None:
                    session.add(Product(category_id=category.id, sku=sku, name=name, price=Decimal(price), **owned))
    print(f"Development seed catalog is present in {tenant.name} / {shop.name}.")


if __name__ == "__main__":
    main()
