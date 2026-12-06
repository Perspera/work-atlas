import { useLocation, useNavigate } from "react-router-dom";

import { Seg } from "../../components/ui";

const ITEMS = [
  { key: "v1.0", label: "V1.0 现行" },
  { key: "v1.5", label: "V1.5 预测版" },
  { key: "v2.0", label: "V2.0 多仓版" },
] as const;

export default function VersionSwitch() {
  const navigate = useNavigate();
  const location = useLocation();
  const value = location.pathname.startsWith("/plan/v15")
    ? "v1.5"
    : location.pathname.startsWith("/plan/v2")
      ? "v2.0"
      : "v1.0";
  return (
    <div className="plan-version">
      <Seg
        items={ITEMS.map((item) => ({ key: item.key, label: item.label }))}
        value={value}
        onChange={(key) => navigate(key === "v1.0" ? "/plan" : key === "v1.5" ? "/plan/v15" : "/plan/v2")}
      />
    </div>
  );
}
