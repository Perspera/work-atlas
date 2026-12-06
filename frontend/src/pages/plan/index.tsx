import { Navigate, Route, Routes, useLocation } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";

import { PageHead } from "../../components/ui";
import BatchesPage from "./BatchesPage";
import NoTransferPage from "./NoTransferPage";
import ParamsPage from "./ParamsPage";
import RunPage from "./RunPage";
import SourcesPage from "./SourcesPage";
import V15Module from "./v15";
import V2Module from "./v2";

const V10_TITLES: Record<string, string> = {
  "/plan": "计划批次",
  "/plan/sources": "数据源",
  "/plan/no-transfer": "不做调拨清单",
  "/plan/params": "参数",
};

function v10Title(pathname: string) {
  if (pathname.startsWith("/plan/runs/")) return "计划详情";
  return V10_TITLES[pathname] || "分仓调拨计划";
}

export default function PlanModule() {
  const queryClient = useQueryClient();
  const location = useLocation();
  const isV10 = !location.pathname.startsWith("/plan/v15") && !location.pathname.startsWith("/plan/v2");

  return (
    <div className="plan-main">
      {isV10 && (
        <PageHead
          title={v10Title(location.pathname)}
          sub="V1.0 现行版本：批次、数据源、不做调拨与参数。"
        >
          <button className="btn" onClick={() => void queryClient.invalidateQueries({ queryKey: ["plan"] })}>
            刷新
          </button>
        </PageHead>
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
    </div>
  );
}
