import { NavLink, Navigate, Route, Routes } from "react-router-dom";

import BatchesPage from "../BatchesPage";
import ParamsPage from "../ParamsPage";
import RunPage from "../RunPage";
import ModelPage from "./ModelPage";
import NetworkPage from "./NetworkPage";

export default function V2Module() {
  return (
    <>
      <nav className="plan-nav">
        <NavLink to="/plan/v2" end>网络总览</NavLink>
        <NavLink to="/plan/v2/runs">多仓计划</NavLink>
        <NavLink to="/plan/v2/model">模型与回测</NavLink>
        <NavLink to="/plan/v2/params">参数</NavLink>
      </nav>
      <Routes>
        <Route index element={<NetworkPage />} />
        <Route path="runs" element={<BatchesPage version="v2.0" />} />
        <Route path="model" element={<ModelPage />} />
        <Route path="params" element={<ParamsPage />} />
        <Route path="runs/:runId" element={<RunPage section="lines" />} />
        <Route path="runs/:runId/quality" element={<RunPage section="quality" />} />
        <Route path="runs/:runId/overrides" element={<RunPage section="overrides" />} />
        <Route path="*" element={<Navigate to="/plan/v2" replace />} />
      </Routes>
    </>
  );
}
