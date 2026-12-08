import { Navigate, Route, Routes, useParams } from "react-router-dom";

import { Guard } from "../../app/guard";
import BatchesPage from "./BatchesPage";
import NoTransferPage from "./NoTransferPage";
import ParamsPage from "./ParamsPage";
import RunPage from "./RunPage";
import SourcesPage from "./SourcesPage";
import ForecastPage from "./v15/ForecastPage";
import ModelPage from "./v2/ModelPage";
import NetworkPage from "./v2/NetworkPage";

function V15RunRedirect({ section }: { section?: "quality" | "overrides" | "review" }) {
  const { runId } = useParams();
  return <Navigate to={`/plan/runs/${runId}${section ? `/${section}` : ""}`} replace />;
}

export default function PlanModule() {
  return (
    <div className="plan-main">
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

        <Route path="v2" element={<Guard perm="page.plan.v2"><NetworkPage /></Guard>} />
        <Route path="v2/runs" element={<Guard perm="page.plan.v2"><BatchesPage versions={["v2.0"]} /></Guard>} />
        <Route path="v2/model" element={<Guard perm="page.plan.v2"><ModelPage /></Guard>} />
        <Route path="v2/params" element={<Guard perm="page.plan.v2"><ParamsPage /></Guard>} />
        <Route path="v2/runs/:runId" element={<Guard perm="page.plan.v2"><RunPage section="lines" /></Guard>} />
        <Route path="v2/runs/:runId/quality" element={<Guard perm="page.plan.v2"><RunPage section="quality" /></Guard>} />
        <Route path="v2/runs/:runId/overrides" element={<Guard perm="page.plan.v2"><RunPage section="overrides" /></Guard>} />
        <Route path="v2/runs/:runId/review" element={<Guard perm="page.plan.v2"><RunPage section="review" /></Guard>} />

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
