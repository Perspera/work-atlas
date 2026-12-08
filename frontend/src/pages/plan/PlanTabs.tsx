import { NavLink } from "react-router-dom";

import { hasPerm, useApp } from "../../lib/store";

const TABS = [
  { to: "/plan", label: "计划批次", end: true },
  { to: "/plan/forecast", label: "预测与安全库存", perm: "page.plan.v15" },
  { to: "/plan/sources", label: "数据源" },
  { to: "/plan/params", label: "参数" },
];

export default function PlanTabs() {
  const me = useApp((state) => state.me);
  return (
    <nav className="plan-nav" aria-label="分仓调拨计划功能">
      {TABS.filter((tab) => !tab.perm || hasPerm(me, tab.perm)).map((tab) => (
        <NavLink key={tab.to} to={tab.to} end={tab.end} className={({ isActive }) => (isActive ? "active" : "")}>
          {tab.label}
        </NavLink>
      ))}
    </nav>
  );
}
