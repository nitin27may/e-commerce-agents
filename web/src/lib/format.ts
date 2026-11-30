export function formatPrice(price: number | null | undefined): string {
  if (price == null) return "$0.00";
  return new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }).format(price);
}

export function formatDate(dateStr: string | null | undefined): string {
  if (!dateStr) return "";
  try {
    return new Date(dateStr).toLocaleDateString("en-US", { year: "numeric", month: "short", day: "numeric" });
  } catch { return dateStr; }
}

export function formatDateTime(dateStr: string | null | undefined): string {
  if (!dateStr) return "";
  try {
    return new Date(dateStr).toLocaleDateString("en-US", { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  } catch { return dateStr; }
}

export function formatNumber(n: number | null | undefined): string {
  if (n == null) return "0";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return n.toLocaleString();
}

export function formatDuration(ms: number | null | undefined): string {
  if (ms == null) return "0ms";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(2)}s`;
}

/**
 * How the store names an order: its order number (EC-7K3P9Q2M, migration 0021), the code a customer reads out to
 * support. Payloads that predate order numbers fall back to the first eight characters of the id.
 */
export function orderLabel(order: {
  order_number?: string | null;
  id?: string | null;
  order_id?: string | null;
}): string {
  if (order.order_number) return order.order_number;
  const id = order.id ?? order.order_id;
  return id ? `#${shortOrderId(id)}` : "";
}

/** The first eight characters of an order id: the fallback when a payload has no order number. */
export function shortOrderId(id: string | null | undefined): string {
  if (!id) return "";
  return id.slice(0, 8);
}
