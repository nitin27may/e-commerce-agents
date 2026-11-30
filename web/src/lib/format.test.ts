import { describe, expect, it } from "vitest";
import { orderLabel } from "./format";

describe("orderLabel", () => {
  it("names an order by its order number when the payload has one", () => {
    expect(orderLabel({ order_number: "EC-XEZERBWA", id: "9dee7fee-d86b-5cca-a912-4987f224d562" })).toBe("EC-XEZERBWA");
  });

  it("falls back to the short id for payloads that predate order numbers", () => {
    expect(orderLabel({ id: "9dee7fee-d86b-5cca-a912-4987f224d562" })).toBe("#9dee7fee");
    expect(orderLabel({ order_id: "9dee7fee-d86b-5cca-a912-4987f224d562", order_number: null })).toBe("#9dee7fee");
  });

  it("is empty when there is nothing to name", () => {
    expect(orderLabel({})).toBe("");
  });
});
