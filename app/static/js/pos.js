// POS screen. Talks only to /api/shops/{shopId}/...; the server authorizes every call.
(() => {
  "use strict";
  const root = document.getElementById("pos");
  if (!root) return;
  const shopId = root.dataset.shopId;
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content ?? "";
  const base = `/api/shops/${encodeURIComponent(shopId)}`;
  const cart = new Map(); // productId -> {product, quantity}
  const el = (id) => document.getElementById(id);
  const message = (text, isError = false) => {
    const node = el("pos-message");
    node.textContent = text;
    node.classList.toggle("error", isError);
  };

  // Money stays in integer fils (1/1000 BHD) on the client to avoid float drift.
  const toFils = (value) => {
    const [whole, frac = ""] = String(value).split(".");
    return Number(whole) * 1000 + Number((frac + "000").slice(0, 3));
  };
  const fromFils = (fils) => `${Math.floor(fils / 1000)}.${String(fils % 1000).padStart(3, "0")}`;
  const idempotencyKey = () => `web-${crypto.randomUUID()}`;

  async function api(path, options = {}) {
    const response = await fetch(base + path, {
      credentials: "same-origin",
      ...options,
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf, ...(options.headers || {}) },
    });
    const body = response.status === 204 ? null : await response.json().catch(() => null);
    if (!response.ok) {
      const detail = body && typeof body.detail === "string" ? body.detail : `Request failed (${response.status})`;
      throw new Error(detail);
    }
    return body;
  }

  function renderProducts(products) {
    const grid = el("products");
    grid.replaceChildren();
    const active = products.filter((p) => p.is_active);
    if (!active.length) {
      const p = document.createElement("p");
      p.className = "muted";
      p.textContent = "No products yet.";
      grid.append(p);
      return;
    }
    for (const product of active) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "product";
      const name = document.createElement("span");
      name.textContent = product.name;
      const price = document.createElement("span");
      price.className = "muted";
      price.textContent = fromFils(toFils(product.price));
      button.append(name, price);
      button.addEventListener("click", () => addToCart(product));
      grid.append(button);
    }
  }

  function addToCart(product) {
    const line = cart.get(product.id) || { product, quantity: 0 };
    line.quantity += 1;
    cart.set(product.id, line);
    renderCart();
  }

  function renderCart() {
    const list = el("cart");
    list.replaceChildren();
    let total = 0;
    for (const [id, line] of cart) {
      const lineTotal = toFils(line.product.price) * line.quantity;
      total += lineTotal;
      const item = document.createElement("li");
      const label = document.createElement("span");
      label.textContent = `${line.quantity} × ${line.product.name} — ${fromFils(lineTotal)}`;
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "link";
      remove.textContent = "Remove";
      remove.addEventListener("click", () => { cart.delete(id); renderCart(); });
      item.append(label, remove);
      list.append(item);
    }
    el("cart-total").textContent = fromFils(total);
    el("checkout").disabled = cart.size === 0;
  }

  async function checkout() {
    const button = el("checkout");
    button.disabled = true;
    try {
      const order = await api("/orders", {
        method: "POST",
        body: JSON.stringify({
          idempotency_key: idempotencyKey(),
          items: [...cart.values()].map((l) => ({ product_id: l.product.id, quantity: String(l.quantity) })),
        }),
      });
      await api(`/orders/${order.id}/payments`, {
        method: "POST",
        body: JSON.stringify({
          idempotency_key: idempotencyKey(),
          method: el("payment-method").value,
          amount: order.total_amount,
        }),
      });
      cart.clear();
      renderCart();
      message(`Order ${order.order_number} paid.`);
      try {
        const receipt = await api(`/orders/${order.id}/receipt`, { method: "POST", body: "{}" });
        showReceiptLink(receipt);
      } catch (error) {
        message(`Order ${order.order_number} paid, but the receipt could not be issued: ${error.message}`, true);
      }
      await loadOrders();
    } catch (error) {
      message(error.message, true);
      button.disabled = cart.size === 0;
    }
  }

  function showReceiptLink(receipt) {
    const node = el("pos-message");
    const link = document.createElement("a");
    link.href = `/receipts/${encodeURIComponent(receipt.access_token)}`;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = `Receipt ${receipt.receipt_number}`;
    node.append(" ", link);
  }

  async function loadOrders() {
    const orders = await api("/orders");
    const body = el("orders");
    body.replaceChildren();
    for (const order of orders.slice(0, 20)) {
      const row = document.createElement("tr");
      for (const value of [order.order_number, fromFils(toFils(order.total_amount)), order.payment_status,
                           new Date(order.created_at).toLocaleString()]) {
        const cell = document.createElement("td");
        cell.textContent = value;
        row.append(cell);
      }
      body.append(row);
    }
  }

  async function loadCatalog() {
    renderProducts(await api("/products"));
    const select = document.querySelector('#product-form select[name="category_id"]');
    if (select) {
      const categories = await api("/categories");
      select.replaceChildren(...categories.map((c) => new Option(c.name, c.id)));
    }
  }

  function bindForm(id, handler) {
    const form = el(id);
    if (!form) return;
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      try {
        await handler(Object.fromEntries(new FormData(form)));
        form.reset();
        await loadCatalog();
        message("Saved.");
      } catch (error) {
        message(error.message, true);
      }
    });
  }

  bindForm("category-form", (data) => api("/categories", { method: "POST", body: JSON.stringify({ name: data.name }) }));
  bindForm("product-form", (data) => api("/products", { method: "POST", body: JSON.stringify(data) }));
  el("checkout").addEventListener("click", checkout);
  Promise.all([loadCatalog(), loadOrders()]).catch((error) => message(error.message, true));
})();
