/** 卡片改量的派生预览。口径与 backend/planning/repo.py 的 `_derived` 逐行对齐。 */

export interface DerivedInput {
  ac_pack?: number | null;
  ae_volume?: number | null;
  r_ec?: number | null;
  s_ec_shop?: number | null;
  t_air?: number | null;
  ak_price?: number | null;
}

const num = (v: number | null | undefined) => {
  const n = Number(v ?? 0);
  return Number.isFinite(n) ? n : 0;
};

export function derive(line: DerivedInput, qty: number) {
  const ac = num(line.ac_pack) || 1;
  const ae = num(line.ae_volume);
  const dc = num(line.r_ec) + num(line.s_ec_shop) + num(line.t_air);
  return {
    cartons: qty / ac,
    volume: dc < qty ? (dc / ac) * ae : (qty / ac) * ae,
    amount: (num(line.ak_price) * qty) / 10000,
  };
}

export interface CardCheck {
  level: "error" | "warn";
  text: string;
}

/** 输入时的即时校验。只做客观可判定的，不做需要业务口径的。 */
export function validate(_line: DerivedInput, raw: string): CardCheck[] {
  const text = raw.trim();
  if (text === "") return [];
  const qty = Number(text);
  if (!Number.isFinite(qty)) return [{ level: "error", text: "数量必须是数字" }];
  if (qty < 0) return [{ level: "error", text: "数量不能为负" }];
  return [];
}

/** 按包装量向上取整。返回 null 表示无需取整（留空 / 已整箱 / 无包装量）。 */
export function roundUpToPack(line: DerivedInput, raw: string): number | null {
  const text = raw.trim();
  if (text === "") return null;
  const qty = Number(text);
  if (!Number.isFinite(qty) || qty <= 0) return null;
  const pack = num(line.ac_pack);
  if (pack <= 1) return null;
  const boxes = Math.ceil(qty / pack - 1e-9);
  const rounded = boxes * pack;
  return Math.abs(rounded - qty) < 1e-9 ? null : rounded;
}
