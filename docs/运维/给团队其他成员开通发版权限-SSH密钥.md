# 给团队其他成员开通发版权限（SSH 密钥）

> 适用场景：新团队成员需要在自己电脑上执行 `deploy\deploy.ps1` 把 Work Atlas 发布到线上。
> 线上：`root@8.163.57.96`，入口 `http://8.163.57.96:18081`，服务名 `work-atlas`。
> 原则：**每人一把密钥、单独授权**；绝不复制或共享私钥。

## 一、背景：发版脚本靠什么登录服务器

`deploy\deploy.ps1` 通过系统 SSH 客户端直连服务器，使用的是**执行者本机的默认私钥**（`~/.ssh/id_*`），脚本和仓库里都不保存任何密钥。

因此新团队成员需要：

1. 在本机生成一把属于他自己的 SSH 密钥；
2. 把**公钥**交给管理员；
3. 管理员把公钥追加到服务器的 `~/.ssh/authorized_keys`；
4. 团队成员验证连通后即可直接发版，**脚本无需任何修改**。

## 二、前置条件（团队成员机器）

- Windows 自带 OpenSSH 客户端：执行 `ssh -V` 能输出版本号
- Node.js 20+、npm（脚本在本地构建前端，线上不装 Node）
- 能访问 `8.163.57.96:22` 和 `18081`
- 能拉取项目代码，PowerShell 5+
- `deploy\deploy.ps1` 保持 **UTF-8 with BOM** 编码

## 三、操作步骤

### 步骤 1：团队成员生成密钥（只需一次）

```powershell
ssh-keygen -t ed25519 -C "姓名-work-atlas-deploy"
```

- 一路回车即可；也可以设置密码，之后用 `ssh-agent` 托管
- 默认生成：
  - 私钥 `%USERPROFILE%\.ssh\id_ed25519`（**绝不能外发**）
  - 公钥 `%USERPROFILE%\.ssh\id_ed25519.pub`（发给管理员）

查看并复制公钥：

```powershell
Get-Content "$env:USERPROFILE\.ssh\id_ed25519.pub"
```

内容形如：

```
ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI... 姓名-work-atlas-deploy
```

### 步骤 2：管理员把公钥加到服务器

在**管理员自己的机器**上执行（把路径换成实际 `.pub` 文件）：

```powershell
scp "C:\path\to\id_ed25519.pub" root@8.163.57.96:/tmp/deploy.pub
ssh root@8.163.57.96 'mkdir -p ~/.ssh && chmod 700 ~/.ssh && touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys && KEY=$(cat /tmp/deploy.pub) && { grep -qxF "$KEY" ~/.ssh/authorized_keys || echo "$KEY" >> ~/.ssh/authorized_keys; } && rm -f /tmp/deploy.pub && ssh-keygen -lf ~/.ssh/authorized_keys'
```

这条命令会：

1. 创建并收紧 `~/.ssh`（700）与 `authorized_keys`（600）权限
2. 读取公钥，**已存在则跳过**，不存在才追加（避免重复）
3. 删除临时公钥文件
4. 打印所有已授权密钥的指纹，便于核对

> **PowerShell 引号坑**：远程命令必须用**单引号**包住。若用双引号，`$(cat ...)` 会被本地 PowerShell 先展开，`grep` 会把公钥内容当成文件名，报 `No such file or directory`（此时密钥通常仍被追加，但去重失效）。

校验权限与条目：

```powershell
ssh root@8.163.57.96 'ls -ld ~/.ssh; ls -l ~/.ssh/authorized_keys; grep -c 姓名-work-atlas-deploy ~/.ssh/authorized_keys'
```

期望结果：目录 `drwx------ root root`，文件 `-rw------- root root`，计数为 `1`。

### 步骤 3：团队成员验证连通

```powershell
ssh -o BatchMode=yes root@8.163.57.96 "echo ok"
```

输出 `ok` 即表示公钥登录成功。

如果团队成员的私钥文件名不是默认的 `id_ed25519`，在 `%USERPROFILE%\.ssh\config` 中指定（`deploy.ps1` 不用改）：

```
Host 8.163.57.96
  User root
  IdentityFile ~/.ssh/实际私钥文件名
  IdentitiesOnly yes
```

### 步骤 4：团队成员首次发版

```powershell
powershell -ExecutionPolicy Bypass -File deploy\deploy.ps1
```

可选参数：

```powershell
powershell -ExecutionPolicy Bypass -File deploy\deploy.ps1 -Keep 3           # 改保留版本数
powershell -ExecutionPolicy Bypass -File deploy\deploy.ps1 -Target root@8.163.57.96
```

脚本流程（详见 [README 第八节](../../README.md#八线上部署与数据更新)）：

1. 本地构建前端（`tsc --noEmit` + `vite build`）
2. 打包仓库（排除 `.git`、`data`、`node_modules`、下载机日志/密钥等）
3. `scp` 上传并解包到 `/opt/work-atlas/releases/<yyyyMMdd-HHmmss>/`
4. 缺 `openpyxl` 时自动安装运行依赖
5. `data` 软链到 `/opt/work-atlas/shared/data`，原子切换 `current` 并重启 `work-atlas`
6. 30 次 `/api/health` 健康检查，失败自动回滚上一版

人工回滚：

```bash
ssh root@8.163.57.96 'ln -sfn /opt/work-atlas/releases/<上一版本> /opt/work-atlas/current && systemctl restart work-atlas'
```

## 四、已授权台账

新增授权时在此登记；离职或换机时及时吊销。

| 使用人 | 密钥备注 | 指纹（SHA256） | 登记时间 |
|---|---|---|---|
| 卢亮亮 | luoliangliang-work-atlas-deploy | `2PQWYODSvAUXgzx1P+UK3s5d5yjQ+h+l39/e6kpEoVE` | 2026-11-16 |

查看当前全部授权指纹：

```powershell
ssh root@8.163.57.96 'ssh-keygen -lf ~/.ssh/authorized_keys'
```

## 五、吊销权限

按备注删除对应行即可，立即生效，**无需重启 sshd**：

```powershell
ssh root@8.163.57.96 "sed -i '/姓名-work-atlas-deploy/d' ~/.ssh/authorized_keys"
```

验证已删除：

```powershell
ssh root@8.163.57.96 'grep -c 姓名-work-atlas-deploy ~/.ssh/authorized_keys'
```

## 六、常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| `Permission denied (publickey)` | 公钥未追加、权限过宽、或私钥文件名不对 | 核对 `authorized_keys` 指纹；`chmod 700 ~/.ssh`、`600 ~/.ssh/authorized_keys`；检查 `~/.ssh/config` |
| `ssh: connect to host ... port 22: Connection timed out` | 网络/安全组未放行 | 换网络或联系管理员放行来源 IP |
| `Host key verification failed` | 本机 `known_hosts` 有旧记录 | `ssh-keygen -R 8.163.57.96` 后重试 |
| `grep: AAAA...: No such file or directory` | PowerShell 双引号把 `$(...)` 本地展开了 | 按步骤 2 用**单引号**重试，并确认只有一条记录 |
| 发版报 `npm` 不存在 / 构建失败 | 本机缺 Node.js 20+ | 安装 Node.js 后重试 |
| 发版报 `\r` 或 `bash: ... syntax error` | 脚本换行/编码被改 | `deploy.ps1` 保持 UTF-8 with BOM；`run_wms_download.bat` 保持 CRLF |
| 发版后 502 | 服务重启瞬间或健康检查失败已回滚 | 看部署输出与 `journalctl -u work-atlas -n 50` |

## 七、安全说明

- 当前授权对象是 **root**（`PermitRootLogin yes`），持钥者可执行服务器上任何命令，只发给可信团队成员。
- 禁止通过聊天工具、网盘、邮件传输**私钥**；私钥疑似泄露时立即吊销并重新生成。
- 人员增多后建议改用专用发布账号（如 `deploy`）：
  - 只授予 `/opt/work-atlas` 写权限
  - 仅允许 `systemctl restart work-atlas` 的 sudo 权限
  - 发版时使用 `deploy.ps1 -Target deploy@8.163.57.96`
- 定期（如每季度）核对一次 `authorized_keys` 与台账是否一致。
