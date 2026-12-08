import { Navigate, Route, Routes, useLocation, useParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";

import { PageHead } from "../../components/ui";
import BatchesPage from "./BatchesPage";
import NoTransferPage from "./NoTransferPage";
import ParamsPage from "./ParamsPage";
import RunPage from "./RunPage";
import SourcesPage from "./SourcesPage";
import ForecastPage from "./v15/ForecastPage";
import ModelPage from "./v2/ModelPage";
import NetworkPage from "./v2/NetworkPage";

const TITLES: Record<string, string> = {
  "/plan": "计划批次",
  "/plan/sources": "数据源",
  "/plan/no-transfer": "不做调拨清单",
  "/plan/params": "参数",
};

function pageTitle(pathname: string) {
  if (pathname.startsWith("/plan/runs/")) return "计划详情";
  return TITLES[pathname] || "分仓调拨计划";
}

function V15RunRedirect({ section }: { section?: "quality" | "overrides" | "review" }) {
  const { runId } = useParams();
  return <Navigate to={`/plan/runs/${runId}${section ? `/${section}` : ""}`} replace />;
}

export default function PlanModule() {
  const queryClient = useQueryClient();
  const location = useLocation();
  const isV2 = location.pathname.startsWith("/plan/v2");
  const isForecast = location.pathname === "/plan/forecast" || location.pathname === "/plan/forecast/";
  const isRun = location.pathname.startsWith("/plan/runs/");

  return (
    <div className="plan-main">
      {!isV2 && !isForecast && !isRun && (
        <PageHead
          title={pageTitle(location.pathname)}
          sub="V1 计划：批次、预测、数据源、不做调拨与参数。"
        >
          <button className="btn" onClick={() => void queryClient.invalidateQueries({ queryKey: ["plan"] })}>
            刷新
          </button>
        </PageHead>
      )}

      <Routes>
        <Route path="forecast" element={<ForecastPage />} />

        <Route path="v15" element={<Navigate to="/plan/forecast" replace />} />
        <Route path="v15/forecast" element={<Navigate to="/plan/forecast" replace />} />
        <Route path="v15/safety" element={<Navigate to="/plan/forecast" replace />} />
        <Route path="v15/runs" element={<Navigate to="/plan" replace />} />
        <Route path="v15/params" element={<Navigate to="/plan/params" replace />} />
        <Route path="v15/runs/:runId" element={<V15RunRedirect />} />
        <Route path="v15/runs/:runId/quality" element={<V15RunRedirect section="quality" />} />
        <Route path="v15/runs/:runId/overrides" element={<V15RunRedirect section="overrides" />} />
        <Route path="v15/runs/:runId/review" element={<V15RunRedirect section="review" />} />

        <Route path="v2" element={<NetworkPage />} />
        <Route path="v2/runs" element={<BatchesPage versions={["v2.0"]} />} />
        <Route path="v2/model" element={<ModelPage />} />
        <Route path="v2/params" element={<ParamsPage />} />
        <Route path="v2/runs/:runId" element={<RunPage section="lines" />} />
        <Route path="v2/runs/:runId/quality" element={<RunPage section="quality" />} />
        <Route path="v2/runs/:runId/overrides" element={<RunPage section="overrides" />} />
        <Route path="v2/runs/:runId/review" element={<RunPage section="review" />} />

        <Route index element={<BatchesPage versions={["v1.0", "v1.5"]} />} />
        <Route path="sources" element={<SourcesPage />} />
        <Route path="no-transfer" element={<NoTransferPage />} />
        <Route path="params" element={<ParamsPage />} />
        <Route path="runs/:runId" element={<RunPage section="lines" />} />
        <Route path="runs/:runId/quality" element={<RunPage section="quality" />} />
        <Route path="runs/:runId/overrides" element={<RunPage section="overrides" />} />
        <Route path="runs/:runId/review" element={<RunPage section="review" />} />
        <Route path="*" element={<Navigate to="/plan" replace />} />
      </Routes>
    </div>
  );
}
