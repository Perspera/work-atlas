import { Badge } from "../../components/ui";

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

export const STATUS: Record<string, { label: string; kind: string }> = {
  draft: { label: "草稿", kind: "muted" },
  computing: { label: "计算中", kind: "warn" },
  ready: { label: "待提交", kind: "info" },
  reviewing: { label: "审核中", kind: "warn" },
  approved: { label: "已通过", kind: "ok" },
  published: { label: "已发布", kind: "pick" },
  archived: { label: "已归档", kind: "muted" },
  failed: { label: "计算失败", kind: "danger" },
};

export function statusBadge(status: string) {
  const item = STATUS[status] || { label: status || "未知", kind: "muted" };
  return <Badge kind={item.kind}>{item.label}</Badge>;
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
