import { Navigate, Route, Routes } from "react-router-dom";

import BatchesPage from "../BatchesPage";
import ParamsPage from "../ParamsPage";
import RunPage from "../RunPage";
import ForecastPage from "./ForecastPage";

export default function V15Module() {
  return (
    <Routes>
      <Route index element={<ForecastPage />} />
      <Route path="forecast" element={<ForecastPage />} />
      <Route path="safety" element={<ForecastPage />} />
      <Route path="runs" element={<BatchesPage version="v1.5" />} />
      <Route path="params" element={<ParamsPage />} />
      <Route path="runs/:runId" element={<RunPage section="lines" />} />
      <Route path="runs/:runId/quality" element={<RunPage section="quality" />} />
      <Route path="runs/:runId/overrides" element={<RunPage section="overrides" />} />
      <Route path="*" element={<Navigate to="/plan/v15" replace />} />
    </Routes>
  );
}
