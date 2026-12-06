import { Navigate, NavLink, Route, Routes, useLocation } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";

import { PageHead } from "../../components/ui";
import BatchesPage from "./BatchesPage";
import NoTransferPage from "./NoTransferPage";
import ParamsPage from "./ParamsPage";
import RunPage from "./RunPage";
import SourcesPage from "./SourcesPage";
import V15Module from "./v15";
import V2Module from "./v2";
import VersionSwitch from "./VersionSwitch";

export default function PlanModule() {
  const queryClient = useQueryClient();
  const location = useLocation();
  const isV10 = !location.pathname.startsWith("/plan/v15") && !location.pathname.startsWith("/plan/v2");
  return (
    <>
      <PageHead
        title="分仓调拨计划"
        sub="V1.0 现行、V1.5 预测版、V2.0 多仓版共用数据源、不做调拨清单与参数；各版本批次独立。"
      >
        <button className="btn" onClick={() => void queryClient.invalidateQueries({ queryKey: ["plan"] })}>
          刷新
        </button>
      </PageHead>

      <VersionSwitch />

      {isV10 && (
        <nav className="plan-nav">
          <NavLink to="/plan" end>
            计划批次
          </NavLink>
          <NavLink to="/plan/sources">数据源</NavLink>
          <NavLink to="/plan/no-transfer">不做调拨</NavLink>
          <NavLink to="/plan/params">参数</NavLink>
        </nav>
      )}

      <Routes>
        <Route path="v15/*" element={<V15Module />} />
        <Route path="v2/*" element={<V2Module />} />
        <Route index element={<BatchesPage />} />
        <Route path="sources" element={<SourcesPage />} />
        <Route path="no-transfer" element={<NoTransferPage />} />
        <Route path="params" element={<ParamsPage />} />
        <Route path="runs/:runId" element={<RunPage section="lines" />} />
        <Route path="runs/:runId/quality" element={<RunPage section="quality" />} />
        <Route path="runs/:runId/overrides" element={<RunPage section="overrides" />} />
        <Route path="*" element={<Navigate to="/plan" replace />} />
      </Routes>
    </>
  );
}
