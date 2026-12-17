"""Insert a small fictional catalog in a verified local development database."""

from decimal import Decimal

from sqlalchemy import select

from app.core.config import get_settings
from app.db.models import Category, Product
from app.db.session import database_url_for, session_factory


def main() -> None:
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
        for category_name, products in catalog.items():
            category = session.scalar(select(Category).where(Category.name == category_name))
            if category is None:
                category = Category(name=category_name, description="Fictional development seed data")
                session.add(category)
                session.flush()
            for sku, name, price in products:
                if session.scalar(select(Product.id).where(Product.sku == sku)) is None:
                    session.add(
                        Product(
                            category_id=category.id,
                            sku=sku,
                            name=name,
                            price=Decimal(price),
                        )
                    )
    print("Development seed catalog is present.")


if __name__ == "__main__":
    main()
