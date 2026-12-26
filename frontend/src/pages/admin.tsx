import { Fragment, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";

import { api } from "../lib/api";
import { num } from "../lib/format";
import { useApp } from "../lib/store";
import { Badge, ConfirmDialog, Empty, Kpi, KpiBand, Loading, Modal, PageHead, Panel, Seg } from "../components/ui";

interface GroupLite {
  id: number;
  name: string;
}

interface BranchOption {
  id: number;
  name: string;
}

interface GroupRow {
  id: number;
  name: string;
  description: string | null;
  members: number[];
  allow: string[];
  deny: string[];
}

interface GroupMemberOption {
  id: number;
  username: string;
  display_name: string;
}

interface UserRow {
  id: number;
  username: string;
  display_name: string;
  status: string;
  must_change_pwd: boolean;
  last_login_at: string | null;
  created_at: string | null;
  groups: GroupLite[];
  permissions: string[];
  allow: string[];
  deny: string[];
  branch_id: number | null;
  branch_name: string | null;
  /** 所属用户组合并后的允许/拒绝（后端 api_users 批量计算），用于展示权限来源。 */
  group_allow?: string[];
  group_deny?: string[];
}

interface PermDef {
  code: string;
  group: string;
  title: string;
  description: string;
}

interface PermUser {
  id: number;
  display_name: string;
  username: string;
  allow: string[];
  deny: string[];
}

interface UserListData {
  rows: UserRow[];
  total: number;
  page: number;
  size: number;
  pages: number;
  all_total: number;
  all_active: number;
  all_must_change: number;
  all_users: { id: number; username: string; display_name: string; status: string }[];
  groups: GroupRow[];
  branches: BranchOption[];
}

interface PermissionsData {
  permissions: PermDef[];
  groups: GroupRow[];
  users: PermUser[];
  presets: Record<string, string[]>;
  roles: Record<string, string>;
}

interface ImportResult {
  created: {
    row: number;
    username: string;
    display_name: string;
    role: string;
    groups: string[];
    password: string;
  }[];
  errors: { row: number; username: string; message: string }[];
  warnings: { row: number; message: string }[];
  total: number;
}

type PermValue = "" | "allow" | "deny";

const TABS = [
  { key: "users", label: "用户" },
  { key: "groups", label: "用户组" },
  { key: "permissions", label: "权限矩阵" },
] as const;

type TabKey = (typeof TABS)[number]["key"];

function randomPassword() {
  const chars = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789";
  let out = "";
  for (let i = 0; i < 10; i += 1) out += chars[Math.floor(Math.random() * chars.length)];
  return `${out}8a`;
}

function permState(perms: PermDef[], allow: string[], deny: string[]): Record<string, PermValue> {
  const state: Record<string, PermValue> = {};
  perms.forEach((perm) => {
    state[perm.code] = allow.includes(perm.code) ? "allow" : deny.includes(perm.code) ? "deny" : "";
  });
  return state;
}

function collectPerms(state: Record<string, PermValue>) {
  const allow: string[] = [];
  const deny: string[] = [];
  Object.entries(state).forEach(([code, value]) => {
    if (value === "allow") allow.push(code);
    if (value === "deny") deny.push(code);
  });
  return { allow, deny };
}

/** 选中用户组的权限并集（组拒绝优先于组允许），用于在用户弹窗里显示「继承自组」的来源。 */
function groupPermState(groups: GroupRow[], groupIds: number[]): Record<string, PermValue> {
  const wanted = new Set(groupIds);
  const allow = new Set<string>();
  const deny = new Set<string>();
  groups.forEach((group) => {
    if (!wanted.has(group.id)) return;
    (group.allow || []).forEach((code) => allow.add(code));
    (group.deny || []).forEach((code) => deny.add(code));
  });
  const state: Record<string, PermValue> = {};
  allow.forEach((code) => {
    state[code] = "allow";
  });
  deny.forEach((code) => {
    state[code] = "deny";
  });
  return state;
}

/** 与后端 auth.merge_permissions 同口径：组允许 ∪ 直接允许，再被组拒绝/直接拒绝覆盖。 */
function effectivePermCodes(
  direct: Record<string, PermValue>,
  viaGroup: Record<string, PermValue>,
): Set<string> {
  const allow = new Set<string>();
  const deny = new Set<string>();
  Object.entries(viaGroup).forEach(([code, value]) => {
    if (value === "allow") allow.add(code);
    if (value === "deny") deny.add(code);
  });
  Object.entries(direct).forEach(([code, value]) => {
    if (value === "allow") allow.add(code);
    if (value === "deny") deny.add(code);
  });
  deny.forEach((code) => allow.delete(code));
  return allow;
}

const WIDGET_CODES = [
  "widget.kpi",
  "widget.bar",
  "widget.line",
  "widget.pie",
  "widget.funnel",
  "widget.table",
  "widget.detail",
  "widget.alert",
  "widget.progress",
  "widget.text",
];

interface MatrixSectionDef {
  name: string;
  rows: { key: string; title: string; page?: string; actions?: string[] }[];
}

/** 权限业务分类：每个权限点只出现一次；后端新增未登记权限点时落到末尾「未分类」。 */
const MATRIX_SECTIONS: MatrixSectionDef[] = [
  {
    name: "总览与分析",
    rows: [
      { key: "overview", title: "今日总览", page: "page.overview" },
      { key: "volume", title: "单量分析", page: "page.volume" },
      {
        key: "metrics",
        title: "指标监控",
        page: "page.metrics",
        actions: [
          "action.metrics.pms_upload",
          "action.metrics.newpart_import",
          "action.metrics.dealer_map",
        ],
      },
    ],
  },
  {
    name: "分仓调拨计划",
    rows: [
      {
        key: "plan",
        title: "分仓调拨计划",
        page: "page.plan",
        actions: [
          "action.plan.upload",
          "action.plan.run",
          "action.plan.override",
          "action.plan.params",
          "action.plan.no_transfer",
        ],
      },
    ],
  },
  {
    name: "作业登记",
    rows: [
      {
        key: "labor",
        title: "人工作业量",
        page: "page.labor",
        actions: [
          "action.labor.adjust",
          "action.labor.remark",
          "action.labor.archive",
          "action.labor.settings",
          "action.labor.groups",
        ],
      },
      {
        key: "orders",
        title: "订单组登记",
        page: "page.orders",
        actions: ["action.orders.override", "action.orders.archive"],
      },
      {
        key: "battery",
        title: "动力电池登记",
        page: "page.battery",
        actions: ["action.battery.manage"],
      },
      {
        key: "waves",
        title: "波次登记",
        page: "page.waves",
        actions: ["action.waves.create", "action.waves.update", "action.waves.delete"],
      },
      {
        key: "alerts",
        title: "预警中心",
        page: "page.alerts",
        actions: ["action.alerts.manage"],
      },
    ],
  },
  {
    name: "数据与主数据",
    rows: [
      {
        key: "sources",
        title: "数据源与主数据",
        page: "page.sources",
        actions: ["action.scan", "action.parts.import", "action.dealers.manage"],
      },
      { key: "outbound", title: "出库归档", page: "page.outbound" },
    ],
  },
  {
    name: "看板与大屏",
    rows: [
      {
        key: "dashboard",
        title: "自定义看板",
        page: "page.dashboard",
        actions: ["action.dashboard.edit", "action.dashboard.publish"],
      },
      {
        key: "screen",
        title: "大屏模式",
        page: "page.screen",
        actions: ["action.screen.config"],
      },
      { key: "widgets", title: "看板图表组件", actions: WIDGET_CODES },
    ],
  },
  {
    name: "组织与权限",
    rows: [
      {
        key: "users",
        title: "用户、组织与仓库",
        page: "page.users",
        actions: ["action.users.manage", "action.users.resetpwd"],
      },
      {
        key: "audit",
        title: "审计日志",
        page: "page.audit",
        actions: ["action.audit.view"],
      },
    ],
  },
  {
    name: "通用与字段",
    rows: [
      { key: "export", title: "导出与打印", actions: ["action.export"] },
      { key: "amount", title: "金额可见性", actions: ["field.amount"] },
    ],
  },
];

interface MatrixRow {
  key: string;
  title: string;
  page?: PermDef;
  actions: PermDef[];
}

interface MatrixSection {
  name: string;
  rows: MatrixRow[];
}

function matrixSections(perms: PermDef[]): MatrixSection[] {
  const byCode = new Map(perms.map((perm) => [perm.code, perm]));
  const used = new Set<string>();
  const take = (codes: string[] = []) =>
    codes
      .map((code) => byCode.get(code))
      .filter((perm): perm is PermDef => {
        if (!perm) return false;
        used.add(perm.code);
        return true;
      });
  const sections: MatrixSection[] = MATRIX_SECTIONS.map((section) => ({
    name: section.name,
    rows: section.rows.map((row) => {
      const page = row.page ? byCode.get(row.page) : undefined;
      if (page) used.add(page.code);
      return {
        key: row.key,
        title: row.title,
        page,
        actions: take(row.actions),
      };
    }),
  }));
  const rest = perms.filter((perm) => !used.has(perm.code));
  if (rest.length) {
    sections.push({
      name: "未分类",
      rows: rest.map((perm) => ({
        key: perm.code,
        title: perm.title,
        page: perm.group === "页面" ? perm : undefined,
        actions: perm.group === "页面" ? [] : [perm],
      })),
    });
  }
  return sections;
}
function PermChip({
  perm,
  label,
  value,
  groupEffect,
  groupMode,
  onChange,
}: {
  perm: PermDef;
  label?: string;
  value: PermValue;
  /** 选中用户组对该权限的合并结果（""=组未授予）；仅在用户弹窗传入。 */
  groupEffect?: PermValue;
  /** 组权限上下文：未配置显示「未设置」，而不是「继承」。 */
  groupMode?: boolean;
  onChange: (code: string, next: PermValue) => void;
}) {
  const source =
    value === "allow"
      ? "直接允许"
      : value === "deny"
        ? "直接拒绝"
        : groupEffect === "allow"
          ? "组允许"
          : groupEffect === "deny"
            ? "组拒绝"
            : "";
  const override = value === "allow" && groupEffect === "deny";
  return (
    <label
      className="perm-chip"
      title={
        (perm.description || perm.title) +
        (source ? `（来源：${source}${override ? "，组拒绝会覆盖直接允许，最终不生效" : ""}）` : "")
      }
    >
      <span>{label || perm.title}</span>
      <select
        className="select"
        value={value}
        onChange={(event) => onChange(perm.code, event.target.value as PermValue)}
      >
        <option value="">{groupMode ? "未设置" : "继承"}</option>
        <option value="allow">允许</option>
        <option value="deny">拒绝</option>
      </select>
      {source && <span className="small muted">{source}</span>}
    </label>
  );
}

function PermMatrix({
  perms,
  value,
  groupEffects,
  groupMode,
  query,
  onlyChanged,
  onChange,
}: {
  perms: PermDef[];
  value: Record<string, PermValue>;
  groupEffects?: Record<string, PermValue>;
  groupMode?: boolean;
  query?: string;
  onlyChanged?: boolean;
  onChange: (code: string, next: PermValue) => void;
}) {
  const lower = (query || "").trim().toLowerCase();
  const filtering = Boolean(lower || onlyChanged);
  const matches = (perm: PermDef) => {
    if (onlyChanged && !(value[perm.code] || "")) return false;
    if (!lower) return true;
    return (
      perm.code.toLowerCase().includes(lower) ||
      perm.title.toLowerCase().includes(lower) ||
      (perm.description || "").toLowerCase().includes(lower)
    );
  };
  const sections = matrixSections(perms)
    .map((section) => ({
      ...section,
      rows: section.rows
        .map((row) => {
          if (!filtering) return row;
          const page = row.page && matches(row.page) ? row.page : undefined;
          const actions = row.actions.filter(matches);
          if (!page && actions.length === 0) return null;
          return { ...row, page, actions };
        })
        .filter(Boolean) as MatrixRow[],
    }))
    .filter((section) => section.rows.length > 0);
  if (!sections.length) {
    return <div className="small muted" style={{ padding: "12px 4px" }}>没有匹配的权限点</div>;
  }
  return (
    <>
      {sections.map((section) => (
        <div key={section.name} className="perm-section">
          <div className="panel-sub">{section.name}</div>
          {section.rows.map((row) => (
            <div className="perm-row" key={row.key}>
              <div className="perm-name">{row.title}</div>
              <div className="perm-actions">
                {row.page && (
                  <PermChip
                    perm={row.page}
                    label="页面"
                    value={value[row.page.code] || ""}
                    groupEffect={groupEffects?.[row.page.code] || ""}
                    groupMode={groupMode}
                    onChange={onChange}
                  />
                )}
                {row.actions.map((perm) => (
                  <PermChip
                    key={perm.code}
                    perm={perm}
                    value={value[perm.code] || ""}
                    groupEffect={groupEffects?.[perm.code] || ""}
                    groupMode={groupMode}
                    onChange={onChange}
                  />
                ))}
                {!row.page && row.actions.length === 0 && <span className="muted small">—</span>}
              </div>
            </div>
          ))}
        </div>
      ))}
    </>
  );
}

function PermMatrixTools({
  query,
  setQuery,
  onlyChanged,
  setOnlyChanged,
}: {
  query: string;
  setQuery: (value: string) => void;
  onlyChanged: boolean;
  setOnlyChanged: (value: boolean) => void;
}) {
  return (
    <div className="toolbar" style={{ marginBottom: 8, gap: 8 }}>
      <input
        className="input"
        style={{ height: 30, maxWidth: 260 }}
        placeholder="搜索权限点（名称/编码/说明）"
        value={query}
        onChange={(event) => setQuery(event.target.value)}
      />
      <label className="check small">
        <input
          type="checkbox"
          checked={onlyChanged}
          onChange={(event) => setOnlyChanged(event.target.checked)}
        />
        仅看已修改
      </label>
    </div>
  );
}

function FormError({ message }: { message: string }) {
  if (!message) return null;
  return (
    <div
      className="small"
      style={{
        marginBottom: 10,
        padding: "8px 10px",
        borderRadius: 6,
        background: "#fff1f0",
        border: "1px solid #ffa39e",
        color: "#a8071a",
      }}
    >
      {message}
    </div>
  );
}

function UserModal({
  user,
  branches,
  groups,
  perms,
  presets,
  roles,
  onClose,
  onSaved,
}: {
  user: UserRow | null;
  branches: BranchOption[];
  groups: GroupRow[];
  perms: PermDef[];
  presets: Record<string, string[]>;
  roles: Record<string, string>;
  onClose: () => void;
  onSaved: () => void;
}) {
  const toast = useApp((state) => state.toast);
  const isNew = !user;
  const initialPasswordRef = useRef(randomPassword());
  const [username, setUsername] = useState("");
  const [displayName, setDisplayName] = useState(user?.display_name || "");
  const [password, setPassword] = useState(initialPasswordRef.current);
  const [role, setRole] = useState("viewer");
  const [status, setStatus] = useState(user && user.status !== "active" ? "disabled" : "active");
  const [branchId, setBranchId] = useState(user?.branch_id ? String(user.branch_id) : "");
  const [groupIds, setGroupIds] = useState<number[]>(() => (user ? user.groups.map((group) => group.id) : []));
  const [permValues, setPermValues] = useState<Record<string, PermValue>>(() =>
    permState(perms, user ? user.allow : presets.viewer || [], user ? user.deny : []),
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [created, setCreated] = useState<{ username: string; password: string } | null>(null);
  const [permFilter, setPermFilter] = useState("");
  const [onlyChanged, setOnlyChanged] = useState(false);
  const [confirmClear, setConfirmClear] = useState(false);
  const viaGroup = groupPermState(groups, groupIds);
  const direct = collectPerms(permValues);
  const effective = effectivePermCodes(permValues, viaGroup);
  const groupAllowCount = Object.values(viaGroup).filter((value) => value === "allow").length;
  const groupDenyCount = Object.values(viaGroup).filter((value) => value === "deny").length;
  const hasDirect = direct.allow.length > 0 || direct.deny.length > 0;
  const singleGroup = groupIds.length === 1 ? groups.find((group) => group.id === groupIds[0]) : undefined;
  const initialRef = useRef<string | null>(null);
  const currentFingerprint = JSON.stringify({
    username, displayName, password, role, status, branchId, groupIds, permValues,
  });
  if (initialRef.current === null) initialRef.current = currentFingerprint;
  const dirty = !created && currentFingerprint !== initialRef.current;

  const changeRole = (next: string) => {
    setRole(next);
    setPermValues(permState(perms, presets[next] || [], []));
  };

  const copyText = async (text: string, okText: string) => {
    try {
      await navigator.clipboard.writeText(text);
      toast(okText, "ok");
    } catch {
      toast("复制失败，请手动选择复制", "err");
    }
  };

  const save = async () => {
    setError("");
    if (!isNew && !displayName.trim()) {
      setError("显示名称不能为空");
      return;
    }
    if (isNew) {
      if (!/^[A-Za-z0-9_.-]{3,32}$/.test(username.trim())) {
        setError("账号需为 3-32 位字母、数字、下划线、点或横线");
        return;
      }
      if (!password) {
        setError("初始密码不能为空");
        return;
      }
    }
    setBusy(true);
    const { allow, deny } = collectPerms(permValues);
    const nextBranchId = branchId ? Number(branchId) : null;
    try {
      if (user) {
        await api(`/api/users/${user.id}`, {
          method: "PUT",
          body: {
            display_name: displayName.trim(),
            status,
            groups: groupIds,
            allow,
            deny,
            branch_id: nextBranchId,
          },
        });
        toast("已保存", "ok");
        onSaved();
        onClose();
      } else {
        await api<{ ok: boolean; id: number }>("/api/users", {
          method: "POST",
          body: {
            username: username.trim(),
            display_name: displayName.trim(),
            password,
            role,
            groups: groupIds,
            allow,
            deny,
            branch_id: nextBranchId,
          },
        });
        onSaved();
        setCreated({ username: username.trim(), password });
      }
    } catch (err) {
      const message = (err as Error).message;
      setError(message);
      toast(message, "err");
    } finally {
      setBusy(false);
    }
  };

  if (created) {
    return (
      <Modal
        title="用户已创建"
        onClose={onClose}
        footer={
          <>
            <button
              className="btn"
              onClick={() => void copyText(`账号：${created.username}\n初始密码：${created.password}`, "账号与临时密码已复制")}
            >
              复制账号与密码
            </button>
            <button className="btn btn-primary" onClick={onClose}>完成</button>
          </>
        }
      >
        <div className="small" style={{ marginBottom: 10 }}>
          用户已创建。临时密码只显示这一次，请立即交给使用者并提醒首次登录后修改密码。
        </div>
        <div className="form-grid">
          <label>
            账号
            <input className="input" readOnly value={created.username} />
          </label>
          <label>
            临时密码
            <input className="input mono" readOnly value={created.password} onFocus={(event) => event.target.select()} />
          </label>
        </div>
        <div className="small muted" style={{ marginTop: 8 }}>
          下次登录会被强制修改密码。
        </div>
      </Modal>
    );
  }

  return (
    <>
      <Modal
        title={user ? `编辑用户 — ${user.display_name}` : "新建用户"}
        wide
        dirty={dirty}
        onClose={onClose}
        footer={
          <>
            <button className="btn" onClick={onClose}>取消</button>
            <button className="btn btn-primary" disabled={busy} onClick={() => void save()}>
              {busy ? (isNew ? "创建中…" : "保存中…") : (isNew ? "创建" : "保存")}
            </button>
          </>
        }
      >
        <FormError message={error} />
        {isNew ? (
          <>
            <div className="grid cols-2">
              <div className="field">
                <label>账号</label>
                <input className="input" value={username} placeholder="3-32 位字母数字下划线" onChange={(event) => setUsername(event.target.value)} />
              </div>
              <div className="field">
                <label>显示名称</label>
                <input className="input" value={displayName} onChange={(event) => setDisplayName(event.target.value)} />
              </div>
            </div>
            <div className="grid cols-2">
              <div className="field">
                <label>初始密码</label>
                <div style={{ display: "flex", gap: 6 }}>
                  <input className="input mono" value={password} onChange={(event) => setPassword(event.target.value)} />
                  <button type="button" className="btn btn-sm" onClick={() => setPassword(randomPassword())}>重新生成</button>
                  <button type="button" className="btn btn-sm" onClick={() => void copyText(password, "初始密码已复制")}>复制</button>
                </div>
              </div>
              <div className="field">
                <label>初始角色</label>
                <select className="select" value={role} onChange={(event) => changeRole(event.target.value)}>
                  {Object.entries(roles).map(([key, title]) => (
                    <option key={key} value={key}>{title}</option>
                  ))}
                </select>
                <div className="small muted">切换角色会按预设重置下方权限，可再逐项调整。</div>
              </div>
            </div>
          </>
        ) : (
          <div className="grid cols-2">
            <div className="field">
              <label>显示名称</label>
              <input className="input" value={displayName} onChange={(event) => setDisplayName(event.target.value)} />
            </div>
            <div className="field">
              <label>状态</label>
              <select className="select" value={status} onChange={(event) => setStatus(event.target.value)}>
                <option value="active">启用</option>
                <option value="disabled">停用</option>
              </select>
            </div>
          </div>
        )}
        <div className="field">
          <label>所属分公司</label>
          <select className="select" value={branchId} onChange={(event) => setBranchId(event.target.value)}>
            <option value="">未分配</option>
            {branches.map((branch) => (
              <option key={branch.id} value={branch.id}>{branch.name}</option>
            ))}
          </select>
          <div className="small muted">决定该账号可见的仓库数据范围；不影响页面与功能权限。</div>
        </div>
        <div className="field">
          <label>所属用户组</label>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
            {groups.length ? groups.map((group) => (
              <label key={group.id} className="check">
                <input
                  type="checkbox"
                  checked={groupIds.includes(group.id)}
                  onChange={(event) =>
                    setGroupIds((prev) =>
                      event.target.checked ? [...prev, group.id] : prev.filter((id) => id !== group.id),
                    )
                  }
                />
                {group.name}
              </label>
            )) : <span className="muted small">还没有用户组</span>}
          </div>
        </div>
        <div className="field">
          <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
            <label style={{ margin: 0 }}>权限点（逐项：继承 / 允许 / 拒绝）</label>
            <span className="small muted" title="最终生效 =（组允许 ∪ 直接允许）−（组拒绝 ∪ 直接拒绝），拒绝优先">
              最终生效 {effective.size} · 组授予 {groupAllowCount} · 组拒绝 {groupDenyCount} · 直接允许 {direct.allow.length} · 直接拒绝 {direct.deny.length}
            </span>
            <button
              className="btn btn-sm"
              disabled={!groupIds.length || !hasDirect}
              title={groupIds.length ? "清除用户直接权限，之后完全跟随所属用户组" : "先选择所属用户组"}
              onClick={() => setConfirmClear(true)}
            >
              全部改为继承
            </button>
          </div>
          <div className="small muted" style={{ marginTop: 4 }}>
            「继承」表示不单独配置，最终权限取决于所属用户组；角色预设会写成用户的直接权限，可点「全部改为继承」改回完全跟随用户组。
          </div>
          <div className="small muted" style={{ marginTop: 4 }}>
            最终生效 {effective.size} 项{effective.size ? `：${[...effective].slice(0, 12).join("、")}${effective.size > 12 ? "…" : ""}` : "（无页面/动作权限）"}
            {singleGroup ? `；当前仅属于用户组「${singleGroup.name}」` : groupIds.length > 1 ? `；属于 ${groupIds.length} 个用户组` : ""}
          </div>
          <PermMatrixTools
            query={permFilter}
            setQuery={setPermFilter}
            onlyChanged={onlyChanged}
            setOnlyChanged={setOnlyChanged}
          />
          <div style={{ maxHeight: 320, overflow: "auto", border: "1px solid #e6e9ef", borderRadius: 8, padding: 10 }}>
            <PermMatrix
              perms={perms}
              value={permValues}
              groupEffects={viaGroup}
              query={permFilter}
              onlyChanged={onlyChanged}
              onChange={(code, next) => setPermValues((prev) => ({ ...prev, [code]: next }))}
            />
          </div>
        </div>
      </Modal>
      {confirmClear && (
        <ConfirmDialog
          title="清除该用户的全部直接权限？"
          impact="清除后权限只来自所属用户组；未授予项即为无权限。"
          danger
          confirmLabel="全部改为继承"
          onCancel={() => setConfirmClear(false)}
          onConfirm={() => {
            setPermValues({});
            setConfirmClear(false);
          }}
        />
      )}
    </>
  );
}

function ResetPasswordModal({
  user,
  onClose,
  onSaved,
}: {
  user: UserRow;
  onClose: () => void;
  onSaved: () => void;
}) {
  const toast = useApp((state) => state.toast);
  const initialPasswordRef = useRef(randomPassword());
  const [password, setPassword] = useState(initialPasswordRef.current);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState("");
  const dirty = !result && password !== initialPasswordRef.current;

  const copyText = async (text: string, okText: string) => {
    try {
      await navigator.clipboard.writeText(text);
      toast(okText, "ok");
    } catch {
      toast("复制失败，请手动选择复制", "err");
    }
  };

  const reset = async () => {
    setError("");
    if (!password) {
      setError("临时密码不能为空");
      return;
    }
    setBusy(true);
    try {
      const res = await api<{ ok: boolean; temp_password?: string }>(`/api/users/${user.id}/reset`, {
        method: "POST",
        body: { password },
      });
      setResult(res.temp_password || password);
      toast("密码已重置", "ok");
      onSaved();
    } catch (err) {
      const message = (err as Error).message;
      setError(message);
      toast(message, "err");
    } finally {
      setBusy(false);
    }
  };

  if (result) {
    return (
      <Modal
        title={`密码已重置 — ${user.display_name}`}
        onClose={onClose}
        footer={
          <>
            <button className="btn" onClick={() => void copyText(`账号：${user.username}\n临时密码：${result}`, "账号与临时密码已复制")}>
              复制账号与密码
            </button>
            <button className="btn btn-primary" onClick={onClose}>完成</button>
          </>
        }
      >
        <div className="small" style={{ marginBottom: 10 }}>
          临时密码只显示这一次；用户下次登录会被强制修改密码。
        </div>
        <div className="form-grid">
          <label>账号<input className="input" readOnly value={user.username} /></label>
          <label>临时密码<input className="input mono" readOnly value={result} onFocus={(event) => event.target.select()} /></label>
        </div>
      </Modal>
    );
  }

  return (
    <Modal
      title={`重置密码 — ${user.display_name}`}
      dirty={dirty}
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>取消</button>
          <button className="btn btn-primary" disabled={busy} onClick={() => void reset()}>
            {busy ? "重置中…" : "重置"}
          </button>
        </>
      }
    >
      <FormError message={error} />
      <div className="field">
        <label>临时密码</label>
        <div style={{ display: "flex", gap: 6 }}>
          <input className="input mono" value={password} onChange={(event) => setPassword(event.target.value)} />
          <button type="button" className="btn btn-sm" onClick={() => setPassword(randomPassword())}>重新生成</button>
          <button type="button" className="btn btn-sm" onClick={() => void copyText(password, "临时密码已复制")}>复制</button>
        </div>
      </div>
      <div className="small muted">用户下次登录会被强制修改密码。</div>
    </Modal>
  );
}

function GroupModal({
  group,
  users,
  perms,
  onClose,
  onSaved,
}: {
  group: GroupRow | null;
  users: GroupMemberOption[];
  perms: PermDef[];
  onClose: () => void;
  onSaved: () => void;
}) {
  const toast = useApp((state) => state.toast);
  const isNew = !group;
  const [name, setName] = useState(group?.name || "");
  const [description, setDescription] = useState(group?.description || "");
  const [members, setMembers] = useState<number[]>(() => (group ? group.members : []));
  const [permValues, setPermValues] = useState<Record<string, PermValue>>(() =>
    permState(perms, group ? group.allow : [], group ? group.deny : []),
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [memberSearch, setMemberSearch] = useState("");
  const [permFilter, setPermFilter] = useState("");
  const [onlyChanged, setOnlyChanged] = useState(false);
  const initialRef = useRef<string | null>(null);
  const currentFingerprint = JSON.stringify({ name, description, members, permValues });
  if (initialRef.current === null) initialRef.current = currentFingerprint;
  const dirty = currentFingerprint !== initialRef.current;
  const memberLower = memberSearch.trim().toLowerCase();
  const filteredUsers = memberLower
    ? users.filter((user) =>
        (user.display_name || "").toLowerCase().includes(memberLower) ||
        (user.username || "").toLowerCase().includes(memberLower))
    : users;

  const save = async () => {
    setError("");
    if (!name.trim()) {
      setError("组名不能为空");
      return;
    }
    setBusy(true);
    const { allow, deny } = collectPerms(permValues);
    const payload = {
      name: name.trim(),
      description: description.trim(),
      members,
      allow,
      deny,
    };
    try {
      if (group) {
        await api(`/api/groups/${group.id}`, { method: "PUT", body: payload });
      } else {
        await api("/api/groups", { method: "POST", body: payload });
      }
      toast("已保存", "ok");
      onSaved();
    } catch (err) {
      const message = (err as Error).message;
      setError(message);
      toast(message, "err");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      title={group ? `编辑用户组 — ${group.name}` : "新建用户组"}
      wide
      dirty={dirty}
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>取消</button>
          <button className="btn btn-primary" disabled={busy} onClick={() => void save()}>
            {busy ? (isNew ? "创建中…" : "保存中…") : (isNew ? "创建" : "保存")}
          </button>
        </>
      }
    >
      <FormError message={error} />
      <div className="grid cols-2">
        <div className="field">
          <label>组名</label>
          <input className="input" value={name} onChange={(event) => setName(event.target.value)} />
        </div>
        <div className="field">
          <label>说明</label>
          <input className="input" value={description} onChange={(event) => setDescription(event.target.value)} />
        </div>
      </div>
      <div className="field">
        <label>成员（已选 {members.length} 人）</label>
        <input
          className="input"
          style={{ height: 30, maxWidth: 260, marginBottom: 8 }}
          placeholder="搜索成员姓名或账号"
          value={memberSearch}
          onChange={(event) => setMemberSearch(event.target.value)}
        />
        <div style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
          {filteredUsers.length ? filteredUsers.map((user) => (
            <label key={user.id} className="check">
              <input
                type="checkbox"
                checked={members.includes(user.id)}
                onChange={(event) =>
                  setMembers((prev) =>
                    event.target.checked ? [...prev, user.id] : prev.filter((id) => id !== user.id),
                  )
                }
              />
              {user.display_name}{user.username ? `（${user.username}）` : ""}
            </label>
          )) : <span className="muted small">没有匹配的成员</span>}
        </div>
      </div>
      <div className="field">
        <label>权限点</label>
        <PermMatrixTools
          query={permFilter}
          setQuery={setPermFilter}
          onlyChanged={onlyChanged}
          setOnlyChanged={setOnlyChanged}
        />
        <div style={{ maxHeight: 320, overflow: "auto", border: "1px solid #e6e9ef", borderRadius: 8, padding: 10 }}>
          <PermMatrix
            perms={perms}
            value={permValues}
            groupMode
            query={permFilter}
            onlyChanged={onlyChanged}
            onChange={(code, next) => setPermValues((prev) => ({ ...prev, [code]: next }))}
          />
        </div>
      </div>
    </Modal>
  );
}

function GroupPermissionModal({
  group,
  perms,
  onClose,
  onSaved,
}: {
  group: GroupRow;
  perms: PermDef[];
  onClose: () => void;
  onSaved: () => void;
}) {
  const toast = useApp((state) => state.toast);
  const [permValues, setPermValues] = useState<Record<string, PermValue>>(() =>
    permState(perms, group.allow, group.deny),
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [permFilter, setPermFilter] = useState("");
  const [onlyChanged, setOnlyChanged] = useState(false);
  const initialRef = useRef<string | null>(null);
  const currentFingerprint = JSON.stringify(permValues);
  if (initialRef.current === null) initialRef.current = currentFingerprint;
  const dirty = currentFingerprint !== initialRef.current;

  const save = async () => {
    setError("");
    setBusy(true);
    try {
      const payload = collectPerms(permValues);
      await api(`/api/permissions/group/${group.id}`, { method: "PUT", body: payload });
      toast("权限已保存", "ok");
      onSaved();
    } catch (err) {
      const message = (err as Error).message;
      setError(message);
      toast(message, "err");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      title={`配置权限 — ${group.name}`}
      wide
      dirty={dirty}
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>取消</button>
          <button className="btn btn-primary" disabled={busy} onClick={() => void save()}>
            {busy ? "保存中…" : "保存"}
          </button>
        </>
      }
    >
      <FormError message={error} />
      <PermMatrixTools
        query={permFilter}
        setQuery={setPermFilter}
        onlyChanged={onlyChanged}
        setOnlyChanged={setOnlyChanged}
      />
      <div style={{ maxHeight: "60vh", overflow: "auto" }}>
        <PermMatrix
          perms={perms}
          value={permValues}
          groupMode
          query={permFilter}
          onlyChanged={onlyChanged}
          onChange={(code, next) => setPermValues((prev) => ({ ...prev, [code]: next }))}
        />
      </div>
    </Modal>
  );
}

function csvCell(value: unknown) {
  let text = String(value ?? "");
  if (/^[=+\-@]/.test(text)) text = `'${text}`;
  return `"${text.replace(/"/g, '""')}"`;
}

function saveTextFile(filename: string, text: string) {
  const blob = new Blob([`\ufeff${text}`], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}

function ImportUsersModal({ onClose, onSaved }: { onClose: () => void; onSaved: () => void }) {
  const toast = useApp((state) => state.toast);
  const inputRef = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<ImportResult | null>(null);
  const [error, setError] = useState("");

  const downloadTemplate = () => {
    saveTextFile(
      "用户导入模板.csv",
      "账号,姓名,初始密码,角色,用户组,状态\nzhangsan,张三,,登记员,操作员,启用\n",
    );
  };

  const upload = async () => {
    if (!file) {
      toast("请先选择 CSV 或 XLSX 文件", "err");
      return;
    }
    setBusy(true);
    setError("");
    try {
      const data = await api<ImportResult>("/api/users/import", { method: "POST", rawBody: file });
      setResult(data);
      onSaved();
      toast(`导入完成：成功 ${data.created.length}，失败 ${data.errors.length}`, "ok");
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const resultText = () => {
    if (!result) return "";
    const lines = ["行号,账号,姓名,角色,用户组,临时密码"];
    result.created.forEach((item) => {
      lines.push([
        item.row, item.username, item.display_name, item.role, item.groups.join("、"), item.password,
      ].map(csvCell).join(","));
    });
    if (result.errors.length) {
      lines.push("", "行号,账号,失败原因");
      result.errors.forEach((item) => {
        lines.push([item.row, item.username, item.message].map(csvCell).join(","));
      });
    }
    if (result.warnings.length) {
      lines.push("", "行号,提示");
      result.warnings.forEach((item) => {
        lines.push([item.row, item.message].map(csvCell).join(","));
      });
    }
    return lines.join("\n");
  };

  const copyResult = async () => {
    try {
      await navigator.clipboard.writeText(resultText());
      toast("结果已复制", "ok");
    } catch {
      toast("复制失败，请下载结果文件", "err");
    }
  };

  return (
    <Modal
      title="导入用户"
      wide
      dirty={Boolean(file) && !result && !busy}
      onClose={onClose}
      footer={
        result ? (
          <>
            <button className="btn" onClick={onClose}>关闭</button>
            <button className="btn" onClick={copyResult}>复制结果</button>
            <button className="btn btn-primary" onClick={() => saveTextFile("用户导入结果.csv", resultText())}>
              下载结果
            </button>
          </>
        ) : (
          <>
            <button className="btn" onClick={onClose}>取消</button>
            <button className="btn btn-primary" disabled={busy || !file} onClick={upload}>
              {busy ? "导入中…" : "开始导入"}
            </button>
          </>
        )
      }
    >
      <FormError message={error} />
      {!result ? (
        <>
          <div className="small muted" style={{ marginBottom: 12 }}>
            支持 CSV / XLSX，表头需包含「账号」，可选「姓名、初始密码、角色、用户组、状态」。
            密码留空会自动生成临时密码；角色支持 管理员 / 登记员 / 只读，状态支持 启用 / 停用；
            用户组用逗号分隔，组不存在时只提示不阻断导入。单次最多 1000 行。
          </div>
          <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
            <button className="btn" onClick={downloadTemplate}>下载模板</button>
            <button className="btn" onClick={() => inputRef.current?.click()}>选择文件</button>
            <span className="small muted">{file ? file.name : "未选择文件"}</span>
            <input
              ref={inputRef}
              type="file"
              accept=".csv,.xlsx,.xlsm"
              style={{ display: "none" }}
              onChange={(event) => {
                setFile(event.target.files?.[0] || null);
                setError("");
                event.target.value = "";
              }}
            />
          </div>
        </>
      ) : (
        <>
          <div className="small" style={{ marginBottom: 10 }}>
            共 {result.total} 行：成功 {result.created.length}，失败 {result.errors.length}
            {result.warnings.length ? `，提示 ${result.warnings.length}` : ""}。临时密码只显示一次。
          </div>
          {result.created.length > 0 && (
            <div className="table-wrap" style={{ maxHeight: 300 }}>
              <table className="tbl">
                <thead>
                  <tr>
                    <th>行</th>
                    <th>账号</th>
                    <th>姓名</th>
                    <th>角色</th>
                    <th>用户组</th>
                    <th>临时密码</th>
                  </tr>
                </thead>
                <tbody>
                  {result.created.map((item) => (
                    <tr key={item.username}>
                      <td className="num">{item.row}</td>
                      <td>{item.username}</td>
                      <td>{item.display_name}</td>
                      <td>{item.role}</td>
                      <td>{item.groups.join("、") || "-"}</td>
                      <td className="mono">{item.password}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {result.errors.length > 0 && (
            <div className="table-wrap" style={{ marginTop: 12, maxHeight: 220 }}>
              <table className="tbl">
                <thead>
                  <tr><th>行</th><th>账号</th><th>失败原因</th></tr>
                </thead>
                <tbody>
                  {result.errors.map((item, index) => (
                    <tr key={`${item.row}-${index}`}>
                      <td className="num">{item.row}</td>
                      <td>{item.username || "-"}</td>
                      <td>{item.message}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {result.warnings.length > 0 && (
            <div className="small muted" style={{ marginTop: 10 }}>
              {result.warnings.map((item, index) => (
                <div key={`${item.row}-${index}`}>第 {item.row} 行：{item.message}</div>
              ))}
            </div>
          )}
        </>
      )}
    </Modal>
  );
}

export default function AdminPage() {
  const toast = useApp((state) => state.toast);
  const [searchParams, setSearchParams] = useSearchParams();
  const rawTab = searchParams.get("tab");
  const tab: TabKey = TABS.some((item) => item.key === rawTab) ? (rawTab as TabKey) : "users";
  const setTab = (key: TabKey) => {
    const next = new URLSearchParams(searchParams);
    next.set("tab", key);
    setSearchParams(next, { replace: true });
  };
  const [editingUser, setEditingUser] = useState<{ user: UserRow | null } | null>(null);
  const [resetUser, setResetUser] = useState<UserRow | null>(null);
  const [editingGroup, setEditingGroup] = useState<{ group: GroupRow | null } | null>(null);
  const [permGroup, setPermGroup] = useState<GroupRow | null>(null);
  const [importOpen, setImportOpen] = useState(false);
  const [deleteGroup, setDeleteGroup] = useState<GroupRow | null>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);

  const [userPage, setUserPage] = useState(1);
  const [userPageSize, setUserPageSize] = useState(50);
  const [userFilters, setUserFilters] = useState({
    q: "",
    status: "",
    branch_id: searchParams.get("branch_id") || "",
    group_id: searchParams.get("group_id") || "",
    must_change: searchParams.get("must_change") === "1",
  });
  const [selectedUsers, setSelectedUsers] = useState<number[]>([]);
  const [batchBranch, setBatchBranch] = useState("");
  const [batchGroup, setBatchGroup] = useState("");
  const [batchBusy, setBatchBusy] = useState(false);

  const usersQuery = useQuery({
    queryKey: ["admin", "users", userPage, userPageSize, userFilters],
    queryFn: () =>
      api<UserListData>("/api/users", {
        query: {
          page: userPage,
          page_size: userPageSize,
          q: userFilters.q,
          status: userFilters.status,
          branch_id: userFilters.branch_id,
          group_id: userFilters.group_id,
          must_change: userFilters.must_change ? "1" : "",
        },
      }),
  });
  const groupsQuery = useQuery({
    queryKey: ["admin", "groups"],
    queryFn: () => api<{ rows: GroupRow[] }>("/api/groups"),
  });
  const permsQuery = useQuery({
    queryKey: ["admin", "permissions"],
    queryFn: () => api<PermissionsData>("/api/permissions"),
  });

  const perms = permsQuery.data?.permissions || [];
  const users = usersQuery.data?.rows || [];
  const groups = groupsQuery.data?.rows || [];
  const allUsers = usersQuery.data?.all_users || [];
  const branches = usersQuery.data?.branches || [];
  const totalUsers = usersQuery.data?.total ?? users.length;
  const totalPages = usersQuery.data?.pages ?? 1;
  const allTotal = usersQuery.data?.all_total ?? users.length;
  const allActive = usersQuery.data?.all_active ?? users.filter((item) => item.status === "active").length;
  const allMustChange = usersQuery.data?.all_must_change ?? users.filter((item) => item.must_change_pwd).length;
  const filtered = Boolean(
    userFilters.q || userFilters.status || userFilters.branch_id || userFilters.group_id || userFilters.must_change,
  );
  const userNames = new Map(allUsers.map((item) => [item.id, item.display_name]));

  const patchUserFilter = (patch: Partial<typeof userFilters>) => {
    setUserFilters((prev) => ({ ...prev, ...patch }));
    setUserPage(1);
  };
  const clearUserFilters = () => {
    setUserFilters({ q: "", status: "", branch_id: "", group_id: "", must_change: false });
    setUserPage(1);
  };

  const refreshUsers = () => {
    void usersQuery.refetch();
    void groupsQuery.refetch();
    void permsQuery.refetch();
  };
  const refreshGroups = () => {
    void groupsQuery.refetch();
    void usersQuery.refetch();
    void permsQuery.refetch();
  };
  const refreshPermissions = () => {
    void permsQuery.refetch();
    void groupsQuery.refetch();
    void usersQuery.refetch();
  };

  const runBatch = async (action: string, extra: Record<string, unknown>) => {
    if (!selectedUsers.length) return;
    setBatchBusy(true);
    try {
      const res = await api<{ ok: boolean; updated: number }>("/api/users/batch", {
        method: "POST",
        body: { ids: selectedUsers, action, ...extra },
      });
      toast(`已更新 ${res.updated} 个账号`, "ok");
      setSelectedUsers([]);
      refreshUsers();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setBatchBusy(false);
    }
  };

  const doRemoveGroup = async () => {
    if (!deleteGroup) return;
    setDeleteBusy(true);
    try {
      await api(`/api/groups/${deleteGroup.id}`, { method: "DELETE" });
      toast("已删除", "ok");
      setDeleteGroup(null);
      refreshGroups();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setDeleteBusy(false);
    }
  };

  const renderUsers = () => {
    if (usersQuery.isLoading || permsQuery.isLoading) return <Loading />;
    if (usersQuery.error) {
      return (
        <Empty
          text={(usersQuery.error as Error).message}
          action={<button className="btn btn-sm" onClick={() => void usersQuery.refetch()}>重试</button>}
        />
      );
    }
    if (permsQuery.error) {
      return (
        <Empty
          text={(permsQuery.error as Error).message}
          action={<button className="btn btn-sm" onClick={() => void permsQuery.refetch()}>重试</button>}
        />
      );
    }
    const pageIds = users.map((user) => user.id);
    const pageAllSelected = pageIds.length > 0 && pageIds.every((id) => selectedUsers.includes(id));
    const toggleUser = (id: number) => {
      setSelectedUsers((prev) => (prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id]));
    };
    const togglePage = () => {
      setSelectedUsers((prev) =>
        pageAllSelected
          ? prev.filter((id) => !pageIds.includes(id))
          : Array.from(new Set([...prev, ...pageIds])),
      );
    };
    return (
      <Panel
        title={`用户（${allTotal}${filtered ? ` · 筛选 ${totalUsers}` : ""}）`}
        actions={
          <div style={{ display: "flex", gap: 8 }}>
            <button className="btn btn-sm" onClick={() => setImportOpen(true)}>导入用户</button>
            <button className="btn btn-primary btn-sm" onClick={() => setEditingUser({ user: null })}>
              新建用户
            </button>
          </div>
        }
        flush
      >
        <div
          style={{
            padding: "10px 12px",
            borderBottom: "1px solid var(--rule)",
            display: "flex",
            gap: 8,
            flexWrap: "wrap",
            alignItems: "center",
          }}
        >
          <input
            className="input"
            style={{ height: 30, width: 190 }}
            placeholder="搜索账号 / 姓名 / 用户组 / 分公司"
            value={userFilters.q}
            onChange={(event) => patchUserFilter({ q: event.target.value })}
          />
          <select
            className="select"
            style={{ height: 30, width: 110 }}
            value={userFilters.status}
            onChange={(event) => patchUserFilter({ status: event.target.value })}
          >
            <option value="">全部状态</option>
            <option value="active">启用</option>
            <option value="disabled">停用</option>
          </select>
          <select
            className="select"
            style={{ height: 30, width: 150 }}
            value={userFilters.branch_id}
            onChange={(event) => patchUserFilter({ branch_id: event.target.value })}
          >
            <option value="">全部分公司</option>
            <option value="none">未分配</option>
            {branches.map((branch) => (
              <option key={branch.id} value={branch.id}>{branch.name}</option>
            ))}
          </select>
          <select
            className="select"
            style={{ height: 30, width: 140 }}
            value={userFilters.group_id}
            onChange={(event) => patchUserFilter({ group_id: event.target.value })}
          >
            <option value="">全部用户组</option>
            {groups.map((group) => (
              <option key={group.id} value={group.id}>{group.name}</option>
            ))}
          </select>
          <label className="check small">
            <input
              type="checkbox"
              checked={userFilters.must_change}
              onChange={(event) => patchUserFilter({ must_change: event.target.checked })}
            />
            仅待改密
          </label>
          {filtered && (
            <button className="btn btn-sm btn-ghost" onClick={clearUserFilters}>清空筛选</button>
          )}
        </div>
        {selectedUsers.length > 0 && (
          <div
            style={{
              padding: "8px 12px",
              borderBottom: "1px solid var(--rule)",
              background: "#f7f9fc",
              display: "flex",
              gap: 8,
              flexWrap: "wrap",
              alignItems: "center",
            }}
          >
            <span className="small"><b>已选 {selectedUsers.length} 人</b></span>
            <select
              className="select"
              style={{ height: 30, width: 150 }}
              value={batchBranch}
              onChange={(event) => setBatchBranch(event.target.value)}
            >
              <option value="">选择分公司…</option>
              <option value="none">清空为未分配</option>
              {branches.map((branch) => (
                <option key={branch.id} value={branch.id}>{branch.name}</option>
              ))}
            </select>
            <button
              className="btn btn-sm"
              disabled={batchBusy || !batchBranch}
              onClick={() => void runBatch("branch", {
                branch_id: batchBranch === "none" ? null : Number(batchBranch),
              })}
            >
              分配分公司
            </button>
            <select
              className="select"
              style={{ height: 30, width: 130 }}
              value={batchGroup}
              onChange={(event) => setBatchGroup(event.target.value)}
            >
              <option value="">选择用户组…</option>
              {groups.map((group) => (
                <option key={group.id} value={group.id}>{group.name}</option>
              ))}
            </select>
            <button
              className="btn btn-sm"
              disabled={batchBusy || !batchGroup}
              onClick={() => void runBatch("add_group", { group_id: Number(batchGroup) })}
            >
              加入组
            </button>
            <button
              className="btn btn-sm"
              disabled={batchBusy || !batchGroup}
              onClick={() => void runBatch("remove_group", { group_id: Number(batchGroup) })}
            >
              移出组
            </button>
            <button
              className="btn btn-sm"
              disabled={batchBusy}
              onClick={() => void runBatch("status", { status: "active" })}
            >
              批量启用
            </button>
            <button
              className="btn btn-sm btn-danger"
              disabled={batchBusy}
              onClick={() => void runBatch("status", { status: "disabled" })}
            >
              批量停用
            </button>
            <button className="btn btn-sm btn-ghost" onClick={() => setSelectedUsers([])}>取消选择</button>
          </div>
        )}
        <div className="table-wrap">
          <table className="tbl">
            <thead>
              <tr>
                <th style={{ width: 34 }}>
                  <input
                    type="checkbox"
                    aria-label="选择当前页全部用户"
                    checked={pageAllSelected}
                    onChange={togglePage}
                  />
                </th>
                <th>用户</th>
                <th>用户组</th>
                <th className="num">权限数</th>
                <th>所属分公司</th>
                <th>状态</th>
                <th>最后登录</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {users.length === 0 && (
                <tr>
                  <td colSpan={8} className="empty-cell">
                    <Empty
                      text={filtered ? "没有符合筛选条件的用户" : "还没有用户"}
                      hint={filtered ? "可清空筛选或调整关键词" : "可以新建用户，或从 CSV/XLSX 批量导入"}
                      action={filtered ? (
                        <button className="btn btn-sm" onClick={clearUserFilters}>清空筛选</button>
                      ) : (
                        <>
                          <button className="btn btn-sm" onClick={() => setImportOpen(true)}>导入用户</button>
                          <button className="btn btn-sm btn-primary" onClick={() => setEditingUser({ user: null })}>新建用户</button>
                        </>
                      )}
                    />
                  </td>
                </tr>
              )}
              {users.map((user) => (
                <tr key={user.id}>
                  <td>
                    <input
                      type="checkbox"
                      aria-label={`选择用户 ${user.username}`}
                      checked={selectedUsers.includes(user.id)}
                      onChange={() => toggleUser(user.id)}
                    />
                  </td>
                  <td>
                    <b>{user.display_name}</b>
                    <div className="small muted">{user.username}</div>
                    {user.must_change_pwd && <Badge kind="warn">待改密</Badge>}
                  </td>
                  <td>
                    {(user.groups || []).map((group) => (
                      <span key={group.id}><Badge>{group.name}</Badge> </span>
                    ))}
                    {!(user.groups || []).length && <span className="muted">—</span>}
                  </td>
                  <td
                    className="num"
                    title={`最终生效 ${(user.permissions || []).length} 项；组授予 ${(user.group_allow || []).length}、组拒绝 ${(user.group_deny || []).length}；直接允许 ${(user.allow || []).length}、直接拒绝 ${(user.deny || []).length}（拒绝优先）`}
                  >
                    {(user.permissions || []).length}
                    <div className="small muted">组 {(user.group_allow || []).length} · 直接 {(user.allow || []).length}</div>
                  </td>
                  <td>{user.branch_name || <span className="muted">未分配</span>}</td>
                  <td>
                    {user.status === "active" ? <Badge kind="ok">启用</Badge> : <Badge kind="danger">停用</Badge>}
                  </td>
                  <td className="small muted">{user.last_login_at || "-"}</td>
                  <td className="nowrap">
                    <button className="btn btn-sm btn-ghost" onClick={() => setEditingUser({ user })}>编辑</button>
                    <button className="btn btn-sm btn-ghost" onClick={() => setResetUser(user)}>重置密码</button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <div className="pager">
          <span>共 {num(totalUsers)} 人 · 第 {num(usersQuery.data?.page || 1)} / {num(totalPages)} 页</span>
          <select
            className="select"
            style={{ height: 28, width: 92 }}
            value={userPageSize}
            onChange={(event) => {
              setUserPageSize(Number(event.target.value));
              setUserPage(1);
            }}
          >
            {[20, 50, 100].map((value) => (
              <option key={value} value={value}>每页 {value}</option>
            ))}
          </select>
          <button className="btn btn-sm" disabled={userPage <= 1} onClick={() => setUserPage((prev) => Math.max(1, prev - 1))}>
            上一页
          </button>
          <button className="btn btn-sm" disabled={userPage >= totalPages} onClick={() => setUserPage((prev) => prev + 1)}>
            下一页
          </button>
        </div>
      </Panel>
    );
  };

  const renderGroups = () => {
    if (groupsQuery.isLoading || permsQuery.isLoading) return <Loading />;
    if (groupsQuery.error) {
      return (
        <Empty
          text={(groupsQuery.error as Error).message}
          action={<button className="btn btn-sm" onClick={() => void groupsQuery.refetch()}>重试</button>}
        />
      );
    }
    return (
      <Panel
        title={`用户组（${groups.length}）`}
        actions={
          <button className="btn btn-primary btn-sm" onClick={() => setEditingGroup({ group: null })}>
            新建用户组
          </button>
        }
        flush
      >
        <div className="table-wrap">
          <table className="tbl">
            <thead>
              <tr>
                <th>组名</th>
                <th className="num">成员</th>
                <th className="num">允许权限</th>
                <th className="num">拒绝权限</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {groups.length === 0 && (
                <tr>
                  <td colSpan={5} className="empty-cell">
                    <Empty
                      text="还没有用户组"
                      hint="用户组用于批量授予权限，可先创建一个如「订单登记员」"
                      action={<button className="btn btn-sm btn-primary" onClick={() => setEditingGroup({ group: null })}>新建用户组</button>}
                    />
                  </td>
                </tr>
              )}
              {groups.map((group) => {
                const members = group.members || [];
                const names = members.slice(0, 4).map((id) => userNames.get(id) || `#${id}`);
                return (
                  <tr key={group.id}>
                    <td>
                      <b>{group.name}</b>
                      <div className="small muted">{group.description || ""}</div>
                    </td>
                    <td className="num">
                      {members.length}
                      {members.length > 0 && (
                        <div className="small muted" style={{ fontWeight: 400 }}>
                          {names.join("、")}{members.length > 4 ? ` 等 ${members.length} 人` : ""}
                        </div>
                      )}
                    </td>
                    <td className="num">{(group.allow || []).length}</td>
                    <td className="num">{(group.deny || []).length}</td>
                    <td className="nowrap">
                      <button className="btn btn-sm btn-ghost" onClick={() => setEditingGroup({ group })}>编辑</button>
                      <button className="btn btn-sm btn-danger" onClick={() => setDeleteGroup(group)}>删除</button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </Panel>
    );
  };

  const renderPermissions = () => {
    if (groupsQuery.isLoading || permsQuery.isLoading) return <Loading />;
    if (groupsQuery.error) {
      return (
        <Empty
          text={(groupsQuery.error as Error).message}
          action={<button className="btn btn-sm" onClick={() => void groupsQuery.refetch()}>重试</button>}
        />
      );
    }
    if (permsQuery.error) {
      return (
        <Empty
          text={(permsQuery.error as Error).message}
          action={<button className="btn btn-sm" onClick={() => void permsQuery.refetch()}>重试</button>}
        />
      );
    }
    return (
      <>
        <Panel
          title="按用户组授权"
          sub={`权限点共 ${perms.length} 项，可逐项设置为允许/拒绝/未设置`}
          flush
        >
          <div className="table-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th>用户组</th>
                  <th className="num">成员</th>
                  <th className="num">允许</th>
                  <th className="num">拒绝</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {groups.length === 0 && (
                  <tr>
                    <td colSpan={5} className="empty-cell"><Empty text="还没有用户组" /></td>
                  </tr>
                )}
                {groups.map((group) => (
                  <tr key={group.id}>
                    <td><b>{group.name}</b></td>
                    <td className="num">{(group.members || []).length}</td>
                    <td className="num">{(group.allow || []).length}</td>
                    <td className="num">{(group.deny || []).length}</td>
                    <td>
                      <button className="btn btn-sm btn-ghost" onClick={() => setPermGroup(group)}>配置权限</button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Panel>
        <div style={{ marginTop: 14 }}>
          <Panel title="按权限分类查看权限点" flush>
            <div className="table-wrap">
              <table className="tbl">
                <thead>
                  <tr>
                    <th>功能 / 模块</th>
                    <th>页面权限</th>
                    <th>动作权限</th>
                  </tr>
                </thead>
                <tbody>
                  {matrixSections(perms).map((section) => (
                    <Fragment key={section.name}>
                      <tr>
                        <td colSpan={3} className="small" style={{ background: "#f8fafc", fontWeight: 600 }}>
                          {section.name}
                        </td>
                      </tr>
                      {section.rows.map((row) => (
                        <tr key={row.key}>
                          <td>{row.title}</td>
                          <td className="small">
                            {row.page ? `${row.page.title} · ${row.page.code}` : "—"}
                          </td>
                          <td className="small">
                            {row.actions.length
                              ? row.actions.map((perm) => `${perm.title} · ${perm.code}`).join("；")
                              : "—"}
                          </td>
                        </tr>
                      ))}
                    </Fragment>
                  ))}
                </tbody>
              </table>
            </div>
          </Panel>
        </div>
      </>
    );
  };

  return (
    <>
      <PageHead title="用户与权限">
        <Seg items={TABS.map((item) => ({ key: item.key, label: item.label }))} value={tab} onChange={setTab} />
      </PageHead>

      {(permsQuery.data || usersQuery.data || groupsQuery.data) && (
        <KpiBand cols={3}>
          <Kpi label="用户" value={num(allTotal)} unit="个"
            sub={`启用 ${num(allActive)} · 待改密 ${num(allMustChange)}`} />
          <Kpi label="用户组" value={num(groups.length)} unit="个"
            sub={groups.map((item) => item.name).join(" / ") || "—"} />
          <Kpi label="权限项" value={num(perms.length)} unit="项"
            sub={`页面 ${num(perms.filter((item) => item.group === "页面").length)} / 组件 ${num(perms.filter((item) => item.group === "组件").length)} / 动作 ${num(perms.filter((item) => item.group === "动作").length)} / 字段数据 ${num(perms.filter((item) => item.group === "字段" || item.group === "数据").length)}`} />
        </KpiBand>
      )}

      {tab === "users" && renderUsers()}
      {tab === "groups" && renderGroups()}
      {tab === "permissions" && renderPermissions()}

      {editingUser && (
        <UserModal
          user={editingUser.user}
          branches={branches}
          groups={usersQuery.data?.groups || groups}
          perms={perms}
          presets={permsQuery.data?.presets || {}}
          roles={permsQuery.data?.roles || {}}
          onClose={() => setEditingUser(null)}
          onSaved={refreshUsers}
        />
      )}
      {resetUser && (
        <ResetPasswordModal
          user={resetUser}
          onClose={() => setResetUser(null)}
          onSaved={() => void usersQuery.refetch()}
        />
      )}
      {editingGroup && (
        <GroupModal
          group={editingGroup.group}
          users={allUsers}
          perms={perms}
          onClose={() => setEditingGroup(null)}
          onSaved={() => {
            setEditingGroup(null);
            refreshGroups();
          }}
        />
      )}
      {permGroup && (
        <GroupPermissionModal
          group={permGroup}
          perms={perms}
          onClose={() => setPermGroup(null)}
          onSaved={() => {
            setPermGroup(null);
            refreshPermissions();
          }}
        />
      )}
      {importOpen && (
        <ImportUsersModal
          onClose={() => setImportOpen(false)}
          onSaved={refreshUsers}
        />
      )}
      {deleteGroup && (
        <ConfirmDialog
          title="删除用户组？"
          impact={`将删除用户组「${deleteGroup.name}」，${(deleteGroup.members || []).length} 名成员会失去通过本组获得的权限；此操作不可撤销。`}
          danger
          confirmLabel="删除"
          busy={deleteBusy}
          onCancel={() => setDeleteGroup(null)}
          onConfirm={() => void doRemoveGroup()}
        />
      )}
    </>
  );
}
