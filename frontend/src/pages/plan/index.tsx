import { Navigate, Route, Routes, useParams } from "react-router-dom";

import BatchesPage from "./BatchesPage";
import NoTransferPage from "./NoTransferPage";
import ExportsPage from "./ExportsPage";
import ParamsPage from "./ParamsPage";
import RunPage from "./RunPage";
import SourcesPage from "./SourcesPage";
import ForecastPage from "./v15/ForecastPage";
import NetworkPage from "./v2/NetworkPage";

type RunSection = "quality" | "records";

function RunRedirect({ base, section }: { base: string; section?: RunSection }) {
  const { runId } = useParams();
  return <Navigate to={`${base}/${runId}${section ? `/${section}` : ""}`} replace />;
}

export default function PlanModule() {
  return (
    <div className="plan-main">
      <Routes>
        <Route path="forecast" element={<ForecastPage />} />
        <Route path="sources" element={<SourcesPage />} />
        <Route path="no-transfer" element={<NoTransferPage />} />
        <Route path="params" element={<ParamsPage />} />
        <Route path="v2/network" element={<NetworkPage />} />

        <Route index element={<BatchesPage />} />
        <Route path="runs/:runId" element={<RunPage section="lines" />} />
        <Route path="runs/:runId/quality" element={<RunPage section="quality" />} />
        <Route path="runs/:runId/overrides" element={<RunPage section="records" />} />
        <Route path="runs/:runId/records" element={<RunPage section="records" />} />
        <Route path="exports/:runId" element={<ExportsPage />} />

        {/* 旧链接兼容：版本已合并成策略，V1.5/V2 的专属路径一律回到统一入口 */}
        <Route path="v15" element={<Navigate to="/plan/forecast" replace />} />
        <Route path="v15/forecast" element={<Navigate to="/plan/forecast" replace />} />
        <Route path="v15/safety" element={<Navigate to="/plan/forecast" replace />} />
        <Route path="v15/runs" element={<Navigate to="/plan" replace />} />
        <Route path="v15/params" element={<Navigate to="/plan/params" replace />} />
        <Route path="v15/runs/:runId" element={<RunRedirect base="/plan/runs" />} />
        <Route path="v15/runs/:runId/quality" element={<RunRedirect base="/plan/runs" section="quality" />} />
        <Route path="v15/runs/:runId/overrides" element={<RunRedirect base="/plan/runs" section="records" />} />
        <Route path="v15/runs/:runId/records" element={<RunRedirect base="/plan/runs" section="records" />} />
        <Route path="v2" element={<Navigate to="/plan/v2/network" replace />} />
        <Route path="v2/runs" element={<Navigate to="/plan" replace />} />
        <Route path="v2/params" element={<Navigate to="/plan/params" replace />} />
        <Route path="v2/model" element={<Navigate to="/plan/v2/network" replace />} />
        <Route path="v2/runs/:runId" element={<RunRedirect base="/plan/runs" />} />
        <Route path="v2/runs/:runId/quality" element={<RunRedirect base="/plan/runs" section="quality" />} />
        <Route path="v2/runs/:runId/overrides" element={<RunRedirect base="/plan/runs" section="records" />} />
        <Route path="v2/runs/:runId/records" element={<RunRedirect base="/plan/runs" section="records" />} />

        {/* 审批发布流程已取消：旧的审核页链接回到批次详情 */}
        <Route path="runs/:runId/review" element={<RunRedirect base="/plan/runs" />} />
        <Route path="runs/:runId/review-history" element={<RunRedirect base="/plan/runs" />} />
        <Route path="v15/runs/:runId/review" element={<RunRedirect base="/plan/runs" />} />
        <Route path="v15/runs/:runId/review-history" element={<RunRedirect base="/plan/runs" />} />
        <Route path="v2/runs/:runId/review" element={<RunRedirect base="/plan/runs" />} />
        <Route path="v2/runs/:runId/review-history" element={<RunRedirect base="/plan/runs" />} />

        <Route path="*" element={<Navigate to="/plan" replace />} />
      </Routes>
    </div>
  );
}
