import { Fragment, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { api } from "../lib/api";
import { num } from "../lib/format";
import { useApp } from "../lib/store";
import { PAGES, navGroups } from "../app/pages";
import { Badge, Empty, Kpi, KpiBand, Loading, Modal, PageHead, Panel, Seg } from "../components/ui";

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
  scopes: Record<string, string[]>;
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
  scopes: Record<string, string[]>;
}

interface PermissionsData {
  permissions: PermDef[];
  groups: GroupRow[];
  users: PermUser[];
  scope_dims: Record<string, string>;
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
  { key: "scopes", label: "数据范围" },
] as const;

type TabKey = (typeof TABS)[number]["key"];

const SCOPE_DIMS = [
  { key: "region", label: "区域" },
  { key: "route", label: "承运商/线路" },
  { key: "zone", label: "库区" },
  { key: "doc_type", label: "单据类型" },
  { key: "waves", label: "波次(own=本人)" },
] as const;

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

const PAGE_ACTIONS: Record<string, string[]> = {
  waves: ["action.waves.create", "action.waves.update", "action.waves.delete"],
  orders: ["action.orders.override", "action.orders.archive"],
  battery: ["action.battery.manage"],
  labor: ["action.labor.adjust", "action.labor.archive", "action.labor.settings", "action.labor.groups"],
  alerts: ["action.alerts.manage"],
  sources: ["action.scan", "action.dealers.manage"],
  dashboard: ["action.dashboard.edit", "action.dashboard.publish"],
  admin: ["action.users.manage", "action.users.resetpwd"],
  audit: ["action.audit.view"],
};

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
  const take = (codes: string[]) => codes.filter((code) => byCode.has(code));
  const sections: MatrixSection[] = navGroups(PAGES).map((group) => ({
    name: group.name,
    rows: group.pages.map((page) => {
      const codes = PAGE_ACTIONS[page.key] || [];
      used.add(page.perm);
      codes.forEach((code) => used.add(code));
      return {
        key: page.key,
        title: page.title,
        page: byCode.get(page.perm),
        actions: take(codes).map((code) => byCode.get(code)!),
      };
    }),
  }));

  used.add("page.screen");
  used.add("action.screen.config");
  used.add("action.export");
  sections.push({
    name: "大屏与通用",
    rows: [
      { key: "screen", title: "大屏模式", page: byCode.get("page.screen"), actions: take(["action.screen.config"]).map((code) => byCode.get(code)!) },
      { key: "general", title: "通用动作", actions: take(["action.export"]).map((code) => byCode.get(code)!) },
    ],
  });

  const widgets = perms.filter((perm) => perm.group === "组件" && !used.has(perm.code));
  if (widgets.length) {
    sections.push({ name: "看板组件", rows: [{ key: "widgets", title: "图表组件", actions: widgets }] });
  }
  const fields = perms.filter((perm) => (perm.group === "字段" || perm.group === "数据") && !used.has(perm.code));
  if (fields.length) {
    sections.push({ name: "字段与数据", rows: [{ key: "fields", title: "字段与数据权限", actions: fields }] });
  }
  const rest = perms.filter(
    (perm) => (perm.group === "页面" || perm.group === "动作") && !used.has(perm.code),
  );
  if (rest.length) {
    sections.push({
      name: "其他权限",
      rows: rest.map((perm) => ({
        key: perm.code,
        title: perm.title,
        page: perm.group === "页面" ? perm : undefined,
        actions: perm.group === "动作" ? [perm] : [],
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
  onChange,
}: {
  perm: PermDef;
  label?: string;
  value: PermValue;
  /** 选中用户组对该权限的合并结果（""=组未授予）；仅在用户弹窗传入。 */
  groupEffect?: PermValue;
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
        <option value="">继承</option>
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
  onChange,
}: {
  perms: PermDef[];
  value: Record<string, PermValue>;
  groupEffects?: Record<string, PermValue>;
  onChange: (code: string, next: PermValue) => void;
}) {
  const sections = matrixSections(perms);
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
                    onChange={onChange}
                  />
                )}
                {row.actions.map((perm) => (
                  <PermChip
                    key={perm.code}
                    perm={perm}
                    value={value[perm.code] || ""}
                    groupEffect={groupEffects?.[perm.code] || ""}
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
  const [username, setUsername] = useState("");
  const [displayName, setDisplayName] = useState(user?.display_name || "");
  const [password, setPassword] = useState(() => randomPassword());
  const [role, setRole] = useState("viewer");
  const [status, setStatus] = useState(user && user.status !== "active" ? "disabled" : "active");
  const [branchId, setBranchId] = useState(user?.branch_id ? String(user.branch_id) : "");
  const [groupIds, setGroupIds] = useState<number[]>(() => (user ? user.groups.map((group) => group.id) : []));
  const [permValues, setPermValues] = useState<Record<string, PermValue>>(() =>
    permState(perms, user ? user.allow : presets.viewer || [], user ? user.deny : []),
  );
  const [busy, setBusy] = useState(false);
  const viaGroup = groupPermState(groups, groupIds);
  const direct = collectPerms(permValues);
  const effective = effectivePermCodes(permValues, viaGroup);
  const groupAllowCount = Object.values(viaGroup).filter((value) => value === "allow").length;
  const groupDenyCount = Object.values(viaGroup).filter((value) => value === "deny").length;
  const hasDirect = direct.allow.length > 0 || direct.deny.length > 0;

  const changeRole = (next: string) => {
    setRole(next);
    setPermValues(permState(perms, presets[next] || [], []));
  };

  const save = async () => {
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
          },
        });
        if (nextBranchId !== (user.branch_id ?? null)) {
          await api(`/api/users/${user.id}/branch`, {
            method: "PUT",
            body: { branch_id: nextBranchId },
          });
        }
        toast("已保存", "ok");
      } else {
        const created = await api<{ ok: boolean; id: number }>("/api/users", {
          method: "POST",
          body: {
            username: username.trim(),
            display_name: displayName.trim(),
            password,
            role,
            groups: groupIds,
            allow,
            deny,
          },
        });
        if (created.id) {
          await api(`/api/users/${created.id}/branch`, {
            method: "PUT",
            body: { branch_id: nextBranchId },
          });
        }
        toast("用户已创建", "ok");
      }
      onSaved();
    } catch (error) {
      toast((error as Error).message, "err");
      setBusy(false);
    }
  };

  return (
    <Modal
      title={user ? `编辑用户 — ${user.display_name}` : "新建用户"}
      wide
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>取消</button>
          <button className="btn btn-primary" disabled={busy} onClick={save}>{isNew ? "创建" : "保存"}</button>
        </>
      }
    >
      {isNew ? (
        <>
          <div className="grid cols-2">
            <div className="field">
              <label>账号</label>
              <input className="input" value={username} onChange={(event) => setUsername(event.target.value)} />
            </div>
            <div className="field">
              <label>显示名称</label>
              <input className="input" value={displayName} onChange={(event) => setDisplayName(event.target.value)} />
            </div>
          </div>
          <div className="grid cols-2">
            <div className="field">
              <label>初始密码</label>
              <input className="input" value={password} onChange={(event) => setPassword(event.target.value)} />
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
            onClick={() => {
              if (!window.confirm("清除该用户的全部直接权限？之后权限只来自所属用户组，未授予项即为无权限。")) return;
              setPermValues({});
            }}
          >
            全部改为继承
          </button>
        </div>
        <div className="small muted" style={{ marginTop: 4 }}>
          「继承」表示不单独配置，最终权限取决于所属用户组；角色预设会写成用户的直接权限，可点「全部改为继承」改回完全跟随用户组。
        </div>
        <div style={{ maxHeight: 320, overflow: "auto", border: "1px solid #e6e9ef", borderRadius: 8, padding: 10, marginTop: 6 }}>
          <PermMatrix
            perms={perms}
            value={permValues}
            groupEffects={viaGroup}
            onChange={(code, next) => setPermValues((prev) => ({ ...prev, [code]: next }))}
          />
        </div>
      </div>
    </Modal>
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
  const [password, setPassword] = useState(() => randomPassword());
  const [busy, setBusy] = useState(false);

  const reset = async () => {
    setBusy(true);
    try {
      await api(`/api/users/${user.id}/reset`, { method: "POST", body: { password } });
      toast("密码已重置", "ok");
      onSaved();
    } catch (error) {
      toast((error as Error).message, "err");
      setBusy(false);
    }
  };

  return (
    <Modal
      title={`重置密码 — ${user.display_name}`}
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>取消</button>
          <button className="btn btn-primary" disabled={busy} onClick={reset}>重置</button>
        </>
      }
    >
      <div className="field">
        <label>临时密码</label>
        <input className="input" value={password} onChange={(event) => setPassword(event.target.value)} />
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
  users: UserRow[];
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

  const save = async () => {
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
        const created = await api<{ id: number }>("/api/groups", { method: "POST", body: payload });
        if (created.id) {
          await api(`/api/groups/${created.id}`, { method: "PUT", body: payload });
        }
      }
      toast("已保存", "ok");
      onSaved();
    } catch (error) {
      toast((error as Error).message, "err");
      setBusy(false);
    }
  };

  return (
    <Modal
      title={group ? `编辑用户组 — ${group.name}` : "新建用户组"}
      wide
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>取消</button>
          <button className="btn btn-primary" disabled={busy} onClick={save}>{isNew ? "创建" : "保存"}</button>
        </>
      }
    >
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
        <label>成员</label>
        <div style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
          {users.map((user) => (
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
              {user.display_name}
            </label>
          ))}
        </div>
      </div>
      <div className="field">
        <label>权限点</label>
        <div style={{ maxHeight: 320, overflow: "auto", border: "1px solid #e6e9ef", borderRadius: 8, padding: 10 }}>
          <PermMatrix
            perms={perms}
            value={permValues}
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

  const save = async () => {
    setBusy(true);
    try {
      const payload = collectPerms(permValues);
      await api(`/api/permissions/group/${group.id}`, { method: "PUT", body: payload });
      toast("权限已保存", "ok");
      onSaved();
    } catch (error) {
      toast((error as Error).message, "err");
      setBusy(false);
    }
  };

  return (
    <Modal
      title={`配置权限 — ${group.name}`}
      wide
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>取消</button>
          <button className="btn btn-primary" disabled={busy} onClick={save}>保存</button>
        </>
      }
    >
      <div style={{ maxHeight: "60vh", overflow: "auto" }}>
        <PermMatrix
          perms={perms}
          value={permValues}
          onChange={(code, next) => setPermValues((prev) => ({ ...prev, [code]: next }))}
        />
      </div>
    </Modal>
  );
}

interface ScopeOwner {
  type: "user" | "group";
  id: number;
  label: string;
  scopes: Record<string, string[]>;
}

function scopeDraft(owner?: ScopeOwner): Record<string, string> {
  const draft: Record<string, string> = {};
  SCOPE_DIMS.forEach((dim) => {
    draft[dim.key] = (owner?.scopes?.[dim.key] || []).join(",");
  });
  return draft;
}

function ScopesPanel({
  users,
  groups,
  onSaved,
}: {
  users: PermUser[];
  groups: GroupRow[];
  onSaved: () => void;
}) {
  const toast = useApp((state) => state.toast);
  const owners: ScopeOwner[] = [
    ...users.map((user) => ({
      type: "user" as const,
      id: user.id,
      label: `用户：${user.display_name}`,
      scopes: user.scopes || {},
    })),
    ...groups.map((group) => ({
      type: "group" as const,
      id: group.id,
      label: `用户组：${group.name}`,
      scopes: group.scopes || {},
    })),
  ];
  const [ownerKey, setOwnerKey] = useState(() => (owners[0] ? `${owners[0].type}:${owners[0].id}` : ""));
  const [draft, setDraft] = useState<Record<string, string>>(() => scopeDraft(owners[0]));
  const [busy, setBusy] = useState(false);
  const current = owners.find((owner) => `${owner.type}:${owner.id}` === ownerKey);

  const save = async () => {
    if (!current) return;
    setBusy(true);
    const scopes: Record<string, string[]> = {};
    SCOPE_DIMS.forEach((dim) => {
      const values = (draft[dim.key] || "").trim().split(/[,，\s]+/).filter(Boolean);
      if (values.length) scopes[dim.key] = values;
    });
    try {
      await api(`/api/scopes/${current.type}/${current.id}`, { method: "PUT", body: { scopes } });
      toast("数据范围已保存", "ok");
      onSaved();
    } catch (error) {
      toast((error as Error).message, "err");
    } finally {
      setBusy(false);
    }
  };

  if (!owners.length) {
    return (
      <Panel title="数据范围（行级过滤）">
        <Empty text="还没有用户或用户组" />
      </Panel>
    );
  }

  return (
    <Panel title="数据范围（行级过滤）">
      <div className="field" style={{ maxWidth: 420 }}>
        <label>选择用户或用户组</label>
        <select
          className="select"
          value={ownerKey}
          onChange={(event) => {
            const next = event.target.value;
            setOwnerKey(next);
            setDraft(scopeDraft(owners.find((owner) => `${owner.type}:${owner.id}` === next)));
          }}
        >
          {owners.map((owner) => (
            <option key={`${owner.type}:${owner.id}`} value={`${owner.type}:${owner.id}`}>
              {owner.label}
            </option>
          ))}
        </select>
      </div>
      <div className="grid cols-2">
        {SCOPE_DIMS.map((dim) => (
          <div key={dim.key} className="field">
            <label>{dim.label}</label>
            <input
              className="input"
              value={draft[dim.key] || ""}
              placeholder="多个用逗号分隔，留空不限"
              onChange={(event) => setDraft((prev) => ({ ...prev, [dim.key]: event.target.value }))}
            />
          </div>
        ))}
      </div>
      <div className="small muted">多个来源取并集；留空表示不限。填「own」表示只看本人登记的波次。</div>
      <div style={{ marginTop: 12 }}>
        <button className="btn btn-primary" disabled={busy} onClick={save}>保存数据范围</button>
      </div>
    </Panel>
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
    try {
      const data = await api<ImportResult>("/api/users/import", { method: "POST", rawBody: file });
      setResult(data);
      onSaved();
      toast(`导入完成：成功 ${data.created.length}，失败 ${data.errors.length}`, "ok");
    } catch (error) {
      toast((error as Error).message, "err");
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
  const [tab, setTab] = useState<TabKey>("users");
  const [editingUser, setEditingUser] = useState<{ user: UserRow | null } | null>(null);
  const [resetUser, setResetUser] = useState<UserRow | null>(null);
  const [editingGroup, setEditingGroup] = useState<{ group: GroupRow | null } | null>(null);
  const [permGroup, setPermGroup] = useState<GroupRow | null>(null);
  const [importOpen, setImportOpen] = useState(false);

  const usersQuery = useQuery({
    queryKey: ["admin", "users"],
    queryFn: () => api<{ rows: UserRow[]; groups: GroupRow[]; branches: BranchOption[] }>("/api/users"),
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
    // 组权限一变，用户的“最终生效权限”也随之变化，必须同时刷新用户列表。
    void usersQuery.refetch();
  };

  const removeGroup = async (group: GroupRow) => {
    if (!window.confirm("删除后该组成员会失去通过本组获得的权限。确定？")) return;
    try {
      await api(`/api/groups/${group.id}`, { method: "DELETE" });
      toast("已删除", "ok");
      refreshGroups();
    } catch (error) {
      toast((error as Error).message, "err");
    }
  };

  const renderUsers = () => {
    if (usersQuery.isLoading || permsQuery.isLoading) return <Loading />;
    if (usersQuery.error) return <Empty text={(usersQuery.error as Error).message} />;
    if (permsQuery.error) return <Empty text={(permsQuery.error as Error).message} />;
    return (
      <Panel
        title={`用户（${users.length}）`}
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
        <div className="table-wrap">
          <table className="tbl">
            <thead>
              <tr>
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
                  <td colSpan={7} className="empty-cell"><Empty text="暂无数据" /></td>
                </tr>
              )}
              {users.map((user) => (
                <tr key={user.id}>
                  <td>
                    <b>{user.display_name}</b>
                    <div className="small muted">{user.username}</div>
                  </td>
                  <td>{user.branch_name || <span className="muted">未分配</span>}</td>
                  <td>
                    {(user.groups || []).map((group) => (
                      <span key={group.id}><Badge>{group.name}</Badge> </span>
                    ))}
                  </td>
                  <td
                    className="num"
                    title={`最终生效 ${(user.permissions || []).length} 项；组授予 ${(user.group_allow || []).length}、组拒绝 ${(user.group_deny || []).length}；直接允许 ${(user.allow || []).length}、直接拒绝 ${(user.deny || []).length}（拒绝优先）`}
                  >
                    {(user.permissions || []).length}
                    <div className="small muted">组 {(user.group_allow || []).length} · 直接 {(user.allow || []).length}</div>
                  </td>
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
      </Panel>
    );
  };

  const renderGroups = () => {
    if (groupsQuery.isLoading || permsQuery.isLoading) return <Loading />;
    if (groupsQuery.error) return <Empty text={(groupsQuery.error as Error).message} />;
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
                  <td colSpan={5} className="empty-cell"><Empty text="暂无数据" /></td>
                </tr>
              )}
              {groups.map((group) => (
                <tr key={group.id}>
                  <td>
                    <b>{group.name}</b>
                    <div className="small muted">{group.description || ""}</div>
                  </td>
                  <td className="num">{(group.members || []).length}</td>
                  <td className="num">{(group.allow || []).length}</td>
                  <td className="num">{(group.deny || []).length}</td>
                  <td className="nowrap">
                    <button className="btn btn-sm btn-ghost" onClick={() => setEditingGroup({ group })}>编辑</button>
                    <button className="btn btn-sm btn-danger" onClick={() => void removeGroup(group)}>删除</button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Panel>
    );
  };

  const renderPermissions = () => {
    if (groupsQuery.isLoading || permsQuery.isLoading) return <Loading />;
    if (groupsQuery.error) return <Empty text={(groupsQuery.error as Error).message} />;
    if (permsQuery.error) return <Empty text={(permsQuery.error as Error).message} />;
    return (
      <>
        <Panel
          title="按用户组授权"
          sub={`权限点共 ${perms.length} 项，可逐项设置为允许/拒绝/继承`}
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
          <Panel title="按导航功能查看权限点" flush>
            <div className="table-wrap">
              <table className="tbl">
                <thead>
                  <tr>
                    <th>功能</th>
                    <th>页面权限</th>
                    <th>动作与其他权限</th>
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

  const renderScopes = () => {
    if (permsQuery.isLoading) return <Loading />;
    if (permsQuery.error) return <Empty text={(permsQuery.error as Error).message} />;
    return (
      <ScopesPanel
        users={permsQuery.data?.users || []}
        groups={permsQuery.data?.groups || []}
        onSaved={() => void permsQuery.refetch()}
      />
    );
  };

  return (
    <>
      <PageHead title="用户与权限">
        <Seg items={TABS.map((item) => ({ key: item.key, label: item.label }))} value={tab} onChange={setTab} />
      </PageHead>

      {(permsQuery.data || usersQuery.data || groupsQuery.data) && (
        <KpiBand cols={4}>
          <Kpi label="用户" value={num(users.length)} unit="个"
            sub={`启用 ${num(users.filter((item) => item.status === "active").length)} · 待改密 ${num(users.filter((item) => item.must_change_pwd).length)}`} />
          <Kpi label="用户组" value={num(groups.length)} unit="个"
            sub={groups.map((item) => item.name).join(" / ") || "—"} />
          <Kpi label="权限项" value={num(perms.length)} unit="项"
            sub={`页面 ${num(perms.filter((item) => item.group === "页面").length)} / 组件 ${num(perms.filter((item) => item.group === "组件").length)} / 动作 ${num(perms.filter((item) => item.group === "动作").length)} / 字段数据 ${num(perms.filter((item) => item.group === "字段" || item.group === "数据").length)}`} />
          <Kpi label="数据范围" value={num(Object.keys(permsQuery.data?.scope_dims || {}).length)} unit="维"
            sub={Object.values(permsQuery.data?.scope_dims || {}).join(" / ") || "—"} />
        </KpiBand>
      )}

      {tab === "users" && renderUsers()}
      {tab === "groups" && renderGroups()}
      {tab === "permissions" && renderPermissions()}
      {tab === "scopes" && renderScopes()}

      {editingUser && (
        <UserModal
          user={editingUser.user}
          branches={usersQuery.data?.branches || []}
          groups={usersQuery.data?.groups || []}
          perms={perms}
          presets={permsQuery.data?.presets || {}}
          roles={permsQuery.data?.roles || {}}
          onClose={() => setEditingUser(null)}
          onSaved={() => {
            setEditingUser(null);
            refreshUsers();
          }}
        />
      )}
      {resetUser && (
        <ResetPasswordModal
          user={resetUser}
          onClose={() => setResetUser(null)}
          onSaved={() => {
            setResetUser(null);
            void usersQuery.refetch();
          }}
        />
      )}
      {editingGroup && (
        <GroupModal
          group={editingGroup.group}
          users={users}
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
    </>
  );
}
