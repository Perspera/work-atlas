import { Navigate, NavLink, Route, Routes } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";

import { PageHead } from "../../components/ui";
import BatchesPage from "./BatchesPage";
import NoTransferPage from "./NoTransferPage";
import ParamsPage from "./ParamsPage";
import RunPage from "./RunPage";
import SourcesPage from "./SourcesPage";

export default function PlanModule() {
  const queryClient = useQueryClient();
  return (
    <>
      <PageHead
        title="分仓调拨计划"
        sub="总仓→分仓调拨建议；批次、数据源、不做调拨清单与参数各自独立页面。"
      >
        <button className="btn" onClick={() => void queryClient.invalidateQueries({ queryKey: ["plan"] })}>
          刷新
        </button>
      </PageHead>

      <nav className="plan-nav">
        <NavLink to="/plan" end>
          计划批次
        </NavLink>
        <NavLink to="/plan/sources">数据源</NavLink>
        <NavLink to="/plan/no-transfer">不做调拨</NavLink>
        <NavLink to="/plan/params">参数</NavLink>
      </nav>

      <Routes>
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
