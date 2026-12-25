# Multi-tenant SaaS POS — Architecture

This document records the Phase A audit of the original single-business POS
and the approved multi-tenant architecture that replaces it.

## 1. Audit of the pre-SaaS repository (commit `ac552c3`)

| Area | What existed |
| --- | --- |
| Web app | FastAPI factory (`app/main.py`) with `/`, `/health`, `/db/ready`, static files, Jinja2 welcome page, generic 500 handler. |
| Settings | Pydantic Settings (`app/core/config.py`) reading `.env`. |
| Database | SQLAlchemy 2.0 models in `app/db/models.py`: `User` (with a global `role`), `Category`, `Product`, `Order`, `OrderItem`, `Payment`, `Refund`, `Receipt`, `Expense`, `DailyClosing`, `AuditLog`, `BusinessSetting`. |
| Money | `NUMERIC(14,3)` / `NUMERIC(12,3)` with Decimal-only helpers (`app/db/money.py`). |
| Time | `business_date()` converts aware timestamps to Asia/Bahrain. |
| Integrity | Check constraints on amounts and statuses, idempotency keys, ORM and trigger-based delete protection of financial and audit rows (migration `0002`). |
| Migrations | `0001_initial_database`, `0002_preserve_financial_records`. |
| Test safety | `database_url_for()` refuses non-local or unmarked test databases. Tests ran against `create_all`, not migrations. |
| Auth / POS flows | None. |

### Compatibility issues identified

1. Every business record was global: identifiers such as `products.sku`, `categories.name`,
   `orders.order_number` and `daily_closings.business_date` were unique system-wide.
   In a multi-tenant system they must be unique **per shop**.
2. `users.role` mixed staff role with identity. Roles now belong to a tenant membership.
3. `audit_logs` and `business_settings` are shop-level concepts. They are renamed to
   `shop_audit_logs` and `shop_settings` and keep their data and delete triggers.
4. Tests used `Base.metadata.create_all`, so triggers and RLS policies created only by
   migrations were never tested. The fixture now runs `alembic upgrade head`.
5. The application database role owns its tables, and table owners skip RLS by default.
   Migration `0003` therefore uses `FORCE ROW LEVEL SECURITY`.

## 2. Revised architecture

```text
                 ┌────────────── platform level ──────────────┐
 User ─┬─ PlatformRole (superadmin)          SubscriptionPlan
       ├─ UserSession / EmailVerificationToken      │
       ├─ TenantMembership ── Tenant ── Subscription ┘
       │        │  (owner|manager|cashier)   │
       │        └─ ShopAssignment ─┐         ├─ BusinessApplication
       │                           │         ├─ PlatformAuditLog / Notification
       │                           └──────── Shop (1..n per tenant)
       │                                       │
                 ┌────────────── shop level ───┴──────────────┐
                 Category, Product, Order, OrderItem, Payment, Refund,
                 Receipt, Expense, DailyClosing, ShopSetting, ShopAuditLog
                 (each carries tenant_id + shop_id)
```

### Status dimensions are kept separate

| Entity | Column | Values |
| --- | --- | --- |
| `business_applications` | `status` | `pending_approval`, `approved`, `rejected` |
| `tenants` | `status` | `pending_approval`, `active`, `rejected`, `suspended` |
| `shops` | `status` | `pending`, `active`, `inactive`, `suspended` |
| `subscriptions` | `status` | `pending`, `trialing`, `active`, `past_due`, `suspended`, `cancelled` |

POS access requires **all** of: an active membership, an `active` tenant, an `active` shop,
a subscription in `trialing` or `active`, and, for cashiers, a `ShopAssignment` to that shop.

### Database-enforced integrity

* `shops (id, tenant_id)` is unique. Every shop-level table has a composite FK
  `(shop_id, tenant_id) → shops(id, tenant_id)`, so a row's tenant can never disagree with its shop.
* Child records use composite FKs on `(parent_id, shop_id)`, for example
  `order_items(order_id, shop_id) → orders(id, shop_id)`. A payment, item or receipt therefore
  cannot be attached to another shop's order, even by buggy code.
* Business identifiers are unique per shop: `(shop_id, sku)`, `(shop_id, order_number)`, etc.
* `tenant_memberships (tenant_id, user_id)` is unique. `shop_assignments (membership_id, shop_id)` is unique.
* `tenants.slug` and `tenants.registration_number` are unique.
* A user can have at most one pending application (partial unique index).
* A tenant can have at most one live subscription (partial unique index).
* `users.lower(email)` is unique.
* `platform_audit_logs` and `shop_audit_logs` reject DELETE through a trigger.

### Tenant isolation (defence in depth)

1. **Authorization layer** (`app/security/context.py`): the shop is loaded server-side from the
   path, membership is checked against the session user, and `tenant_id` is always taken from the
   database row, never from the request. Every query also filters by `shop_id`. Lookups that miss
   return 404 rather than 403, so callers cannot use the response to learn which IDs exist.
2. **PostgreSQL RLS**: every shop-level table has `ENABLE` and `FORCE ROW LEVEL SECURITY` with a
   policy comparing `tenant_id` to `current_setting('app.tenant_id')`. Platform operations set
   `app.bypass_rls = 'on'` explicitly.
3. **Pool-safe context**: the context is stored on `Session.info` and applied in an `after_begin`
   listener with `set_config(..., is_local => true)`. It lives only for the current transaction and
   is re-applied to every new transaction. A pooled connection therefore never carries one tenant's
   context into another request. Without a context, shop data is invisible.

RLS limitation: the application role can still set `app.bypass_rls`. RLS therefore guards against
application bugs that forget a filter, not against SQL injection. For production, run migrations
as an owner role and serve traffic with a separate non-owner role (see README).

### Authentication

* Argon2id hashing (`argon2-cffi`) with automatic rehash.
* Server-side sessions (`user_sessions`): the cookie stores a random token and the DB stores only
  its SHA-256. Cookies are `HttpOnly`, `SameSite=Lax`, and `Secure` outside development and test.
  Sessions can be revoked and expire.
* Tenant sessions and Superadmin sessions use different cookies, scopes and lifetimes. A tenant
  session never grants Superadmin access, even if the user holds a `PlatformRole`.
* CSRF: each session has a token, required as a form field or the `X-CSRF-Token` header on unsafe methods.
* Login lockout after repeated failures.
* Email verification tokens are random, stored hashed, single-use and expire.
* Superadmins are created only by `python -m scripts.create_superadmin`.

## 3. Migrations

| Revision | Purpose | Destructive? |
| --- | --- | --- |
| `0003_multi_tenant_foundation` | Platform tables, `tenant_id`/`shop_id` ownership columns, per-shop uniques, composite FKs, table renames, `users.role → legacy_role`, default `starter` plan (1 shop). Existing shop data, if any, is backfilled into a "Legacy business" tenant. | No. Columns are added, renamed or relaxed; no rows are dropped. Its downgrade refuses to run if tenant data exists. |
| `0004_row_level_security` | RLS policies with `FORCE`; delete protection for `platform_audit_logs`. | No. |
