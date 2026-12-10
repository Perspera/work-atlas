import { StatusBadge } from "../../components/ui";

export const KINDS: { key: string; label: string }[] = [
  { key: "asn", label: "ASN 在途" },
  { key: "stock", label: "供应链库存" },
  { key: "orders", label: "出库订单池" },
  { key: "supply", label: "货品供应信息" },
  { key: "price", label: "销售价格表" },
  { key: "master", label: "仓储备件主数据" },
  { key: "substitution", label: "替换件管理" },
];

export const KIND_LABEL: Record<string, string> = Object.fromEntries(
  KINDS.map((kind) => [kind.key, kind.label]),
);

export function statusBadge(status: string) {
  return <StatusBadge status={status} />;
}

export function errText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

export function shortTime(value: unknown): string {
  if (!value) return "—";
  const date = new Date(String(value));
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString("zh-CN", { hour12: false });
}
