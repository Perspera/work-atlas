import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { Empty, Loading, PageHead } from "../components/ui";
import { WidgetGrid, usePageLayout } from "../features/dashboard";
import { InboundAlertConfigModal } from "../features/inbound-alert-config";
import { useInboundBoard, useInboundOverview } from "../features/inbound-data";
import { useBizDate } from "../lib/hooks";
import { hasPerm, useApp } from "../lib/store";

export default function InboundPage() {
  const date = useBizDate();
  const warehouse = useApp((state) => state.warehouse);
  const me = useApp((state) => state.me);
  const queryClient = useQueryClient();
  const canConfigAlerts = hasPerm(me, "action.users.manage");
  const [alertConfigOpen, setAlertConfigOpen] = useState(false);
  const page = usePageLayout("inbound");
  const overviewQuery = useInboundOverview(date);
  const boardQuery = useInboundBoard(date);

  const overview = overviewQuery.data;
  const board = boardQuery.data;
  const coverage = board?.coverage.box_status;
  const visibleCodes = board?.scope?.warehouse_codes || overview?.scope.warehouse_codes || [];
  const selectedWarehouse = overview?.scope.selected_warehouse || board?.scope?.selected_warehouse || warehouse || "";
  const scopeLabel = selectedWarehouse
    ? selectedWarehouse
    : coverage
      ? `全部可见仓（${coverage.warehouses} / ${coverage.total} 已接入）`
      : `全部可见仓（${visibleCodes.length} 仓）`;
  const asOf = (overview?.as_of || board?.as_of || "").slice(0, 16);
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["inbound-overview"] });
    void queryClient.invalidateQueries({ queryKey: ["inbound-board"] });
    void page.refetch();
  };

  return (
    <>
      <PageHead title="入库总览" sub={`仓库：${scopeLabel} · 数据时点 ${asOf || "—"}`}>
        {canConfigAlerts ? (
          <button type="button" className="btn btn-sm" onClick={() => setAlertConfigOpen(true)}>
            预警阈值
          </button>
        ) : null}
        <button type="button" className="btn btn-sm" onClick={refresh}>刷新</button>
      </PageHead>
      {page.isLoading ? (
        <Loading />
      ) : page.error ? (
        <Empty text={(page.error as Error).message} />
      ) : page.data ? (
        <WidgetGrid layout={page.data.layout} date={date} />
      ) : null}
      {alertConfigOpen ? (
        <InboundAlertConfigModal
          initialWarehouse={warehouse || undefined}
          onClose={() => setAlertConfigOpen(false)}
        />
      ) : null}
    </>
  );
}
