import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "../lib/api";
import { num } from "../lib/format";
import { useApp } from "../lib/store";
import { Empty, Loading, Panel } from "../components/ui";

interface ZoneRow {
  zone: string;
  rows: number;
  name: string;
}

interface ZonesData {
  zones: ZoneRow[];
  can_edit: boolean;
}

export function ZoneNamesPanel({ bare = false, onDirtyChange }: { bare?: boolean; onDirtyChange?: (dirty: boolean) => void }) {
  const toast = useApp((state) => state.toast);
  const queryClient = useQueryClient();
  const { data, isLoading, error } = useQuery({
    queryKey: ["zones"],
    queryFn: () => api<ZonesData>("/api/zones"),
  });
  const [names, setNames] = useState<Record<string, string>>({});

  useEffect(() => {
    if (!data) return;
    const next: Record<string, string> = {};
    data.zones.forEach((item) => {
      next[item.zone] = item.name || "";
    });
    setNames(next);
  }, [data]);

  const savedNames = (() => {
    const base: Record<string, string> = {};
    (data?.zones || []).forEach((item) => {
      base[item.zone] = item.name || "";
    });
    return base;
  })();
  const dirty = Boolean(data && (data.zones || []).some((item) => (names[item.zone] || "") !== (savedNames[item.zone] || "")));
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);

  const save = useMutation({
    mutationFn: () =>
      api<{ ok: boolean }>("/api/zones", {
        method: "PUT",
        body: {
          zones: (data?.zones || []).map((item) => ({
            zone: item.zone,
            name: (names[item.zone] || "").trim(),
          })),
        },
      }),
    onSuccess: () => {
      toast("库区名称已保存", "ok");
      void queryClient.invalidateQueries({ queryKey: ["zones"] });
      void queryClient.invalidateQueries({ queryKey: ["meta"] });
      void queryClient.invalidateQueries({ queryKey: ["widget"] });
    },
    onError: (err: Error) => toast(err.message, "err"),
  });

  return (
    <Panel
      bare={bare}
      title={bare ? undefined : "库区名称"}
      actions={data?.can_edit ? (
        <button className="btn btn-sm btn-primary" disabled={save.isPending}
          onClick={() => save.mutate()}>
          {save.isPending ? "保存中…" : "保存名称"}
        </button>
      ) : undefined}
    >
      {isLoading && <Loading />}
      {error && <Empty text={(error as Error).message} />}
      {data && data.zones.length === 0 && <Empty text="还没有带库区的发运数据" />}
      {data && data.zones.length > 0 && (
        <div className="table-wrap">
          <table className="tbl">
            <thead>
              <tr>
                <th>库区代码</th>
                <th className="num">行数</th>
                <th title="留空只显示代码；图表/表格显示为“F 散件区”">中文名</th>
                <th>显示效果</th>
              </tr>
            </thead>
            <tbody>
              {data.zones.map((item) => (
                <tr key={item.zone}>
                  <td><b>{item.zone}</b></td>
                  <td className="num">{num(item.rows)}</td>
                  <td>
                    {data.can_edit ? (
                      <input
                        className="input"
                        value={names[item.zone] || ""}
                        maxLength={30}
                        placeholder="如 散件区 / 玻璃区"
                        onChange={(event) => setNames((prev) => ({ ...prev, [item.zone]: event.target.value }))}
                      />
                    ) : (
                      item.name || "-"
                    )}
                  </td>
                  <td className="muted">
                    {names[item.zone]?.trim() ? `${item.zone} ${names[item.zone].trim()}` : item.zone}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Panel>
  );
}
