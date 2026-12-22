# GameSaveP2PSync — 去中心化游戏存档同步（NAS 注册表 + 共享令牌）

多台设备各自保留游戏存档，通过一个**常开 NAS 上的中心注册表**互相发现，做**确定性双向合并**。
不使用广播：只有注册上来的设备才会被同步，且所有请求都带共享令牌，未授权设备连文件清单都拿不到。

> 网络层（NAS 如何部署注册表、子网/EasyTier 如何互通）由使用者自行打通；本工具只负责
> “读取注册表里有哪些客户端 → 与它们同步” 这一层逻辑。

---

## 架构

```
        ┌───────────────────── NAS (常开) ─────────────────────┐
        │  registry.py  (Python stdlib, 单文件)                 │
        │  端口 47850 · 共享令牌 · 持久化 registry.json          │
        │  /register /peers /unregister /ping                    │
        └────────▲──────────────────────────────▲──────────────┘
                 │ 注册/心跳(出站)               │ 读 peers(出站)
        ┌────────┴────────┐              ┌────────┴────────┐
        │ 设备 A (Windows) │  ←—TCP 47851—→ │ 设备 B (Windows) │
        │ Agent.ps1 常驻   │   拉清单/存档   │ Agent.ps1 常驻   │
        │ sync.ps1 每轮    │  (令牌门控)     │ sync.ps1 每轮    │
        └─────────────────┘              └─────────────────┘
```

- **registry.py**：跑在 NAS 上。设备启动时 `GET /register` 登记自己（deviceId/名称/IP/端口），
  之后每 60 秒心跳刷新。同步端 `GET /peers?exclude=<自己>` 拿到“除我之外还注册了谁”。
  所有登记/列取接口都校验 `X-Gss-Token`，令牌不对返回 403。
- **lib/Agent.ps1**：每台设备常驻。开机自动注册 + 心跳；对外只读 HTTP 服务
  `/ping`（开放）、`/manifest`、`/file`（后两者令牌门控，令牌不对 403）。只读，不写盘。
- **sync.ps1**：一次性同步轮（prelaunch / postexit / manual）。读注册表 → 取对端清单 →
  确定性合并 → 下载胜者（校验 SHA-256、覆盖前备份、保留对端 mtime）。
- **lib/Common.ps1**：共享助手（配置/设备身份/日志/SHA-256/清单/锁/路径安全/HTTP 客户端）。

## 文件清单

| 路径 | 作用 |
| --- | --- |
| `gui.py` | 设备端控制面板（tkinter 单文件 GUI，打包为单 EXE） |
| `savedetect.py` | 存档目录/参数自动识别（启发式扫描 + 清单查名，纯标准库） |
| `manifest_updater.py` | 清单表自动更新：轻量查上游版本 → 有更新才下载 → 真实解析校验 → 原子替换 %APPDATA% 缓存（纯标准库，离线/失败静默沿用旧表） |
| `data/manifest.yaml` | Ludusavi 社区存档清单快照（MIT，随 EXE 打包；本机未装 Ludusavi 时查名兜底） |
| `data/manifest.meta.json` | 随包快照出处元数据（上游提交/日期/sha256；自动更新的对照基线） |
| `data/manifest-LICENSE.txt` | 上游 MIT 许可与来源署名 |
| `registry.py` | NAS 中心注册表服务（部署到 NAS） |
| `lib/Common.ps1` | 共享助手 |
| `lib/Agent.ps1` | 设备常驻 agent（注册 + 只读文件服务） |
| `sync.ps1` | 一次性同步轮 |
| `config.example.json` | 配置模板（复制为 `config.json` 后改） |
| `setup-firewall.ps1` | 每台设备放行 agent 端口（管理员，幂等） |
| `test/run-registry-test.ps1` | 本机回环端到端测试（13 项断言） |

## 配置（config.example.json → config.json）

```jsonc
{
  "registry": {
    "url": "http://YOUR-NAS-IP:47850",   // NAS 注册表地址（填你自己的）
    "token": "CHANGE-ME-shared-passphrase" // 所有设备共用同一令牌
  },
  "agent":  { "httpPort": 47851, "bindIp": "" },  // bindIp 留空=自动选（优先私网 RFC1918 地址；多网卡机器可固定具体 IP）
  "backup": { "keepPerFile": 10 },                 // 每个文件保留几份历史备份
  "games": [
    { "key": "shadow-blade-zero", "version": "v38",
      "processName": "ShadowBladeZero",            // 进程在跑时跳过该游戏
      "savePath": "C:/Users/YOU/.../ShadowBladeZero", "enabled": true }
  ]
}
```

> **所有设备必须用同一个 `registry.url` 和同一个 `token`**；`games[].key`/`version` 也要一致才会互比。
> `deviceId` 每台设备自动生成并保存在 `state/device.json`，不要手工复制。

## 部署

1. **NAS（注册表）**：只需 `registry.py` 一个文件（纯 Python 标准库，需 Python 3.7+，**无需 pip 装任何包**）。
   `nas/` 目录提供两套现成部署：
   - **systemd**（标准 Linux / 自建 NAS）：`nas/gss-registry.service`，文件头部有逐条步骤。核心命令：
     `python3 registry.py --host 0.0.0.0 --port 47850 --token '<令牌>' --state /path/registry.json`
   - **Docker**（装了 Container Manager 的成品 NAS）：`nas/docker-compose.yml`，把 `CHANGE_ME` 换成令牌后 `docker compose up -d`。

   令牌生成：`openssl rand -hex 16`（或 `python3 -c "import secrets;print(secrets.token_hex(16))"`）；**所有 Windows 设备必须用同一个令牌**。
   NAS 防火墙放行 **TCP 47850** 入站（来源限家庭子网）。
   `registry.json` 是唯一状态文件（每次变更原子写入），服务重启后自动恢复已登记设备。
   部署后验证：
   - `curl http://127.0.0.1:47850/ping` → `pong`
   - `curl -H "X-Gss-Token: <令牌>" "http://127.0.0.1:47850/peers?exclude="` → `{"ok":true,"peers":[...]}`
   - 故意带错令牌再请求 → 应返回 403
2. **每台 Windows 设备**：
   - 复制整个 `GameSaveP2PSync` 目录到本机（如 `D:\download\GameSaveP2PSync`）。
   - 复制 `config.example.json` → `config.json`，填 `registry.url`/`token` 和 `games[]`。
   - 管理员运行 `setup-firewall.ps1`（放行 agent 端口；注册表在 NAS 侧，本机无需入站规则）。
   - 跑一轮 `sync.ps1` 即可（它会自动拉起隐藏的 agent 进程并注册）。
3. **接入游戏启动链**（可选）：把 `sync.ps1 -Mode prelaunch` 挂到启动前、`-Mode postexit` 挂到退出后。

## 同步语义（v1）

- **纯 PULL + 确定性合并**：每个文件在 {本地 + 所有可达对端} 里选胜者——**最新 mtime 胜，完全同值按 deviceId 最小胜**，
  保证所有设备最终收敛到同一状态。
- **覆盖前必备份**：本地旧文件先移入 `state/backups/<时间戳>/<game>/<rel>`，保留 `keepPerFile` 份。
- **版本门**：`version` 不一致的游戏不参与合并（避免跨版本存档互相污染）。
- **进程门**：游戏进程在跑时跳过该游戏（存档可能还在写）。
- **只读对端 / 不删**：agent 只读；任何删除都不传播（对端没有的文件本地保留）。
- **完整性**：下载后校验 SHA-256，不符则不动本地；拉来的文件保留对端 mtime。
- **单轮锁**：`state/lock/sync.lock` 保证同设备同一时刻只跑一轮（>10 分钟的陈旧锁可被抢占）。

## 安全

- 注册门：没向注册表登记（或令牌不对）的设备不会出现在 `/peers`，自然不会被同步。
- 令牌门：`/manifest`、`/file` 校验 `X-Gss-Token`，不对返回 403；注册表接口同样校验。
- 只读 agent：对端只能读存档，不能写；`Resolve-GssSafeFile` 做词法级路径穿越拦截（注意：不覆盖 junction/符号链接绕过，请勿在存档目录内放链接）。
- 写入侧防护：同步落盘前对每个对端 `rel` 做词法安全校验（`Test-GssSafeRel`：拒绝 `..` 段、根路径、盘符/ADS），并校验 manifest 的 `deviceId` 与注册表名单一致，不符即拒。
- 令牌即访问边界：请把 `token` 当作口令保管；防火墙可再加子网限制（`setup-firewall.ps1 -RemoteAddress`）。
- 空令牌退化：`token` 留空时 agent 的 `/manifest`、`/file` 不校验（开放模式）——正式使用勿留空。
- **仅限受信任局域网**：全链路为明文 HTTP + 单一共享令牌，只适合受信任的家庭内网；跨网段（EasyTier 等）部署请自行评估窃听/篡改风险，必要时改用 HTTPS 或按设备独立令牌。
- 多网卡机器请在 `agent.bindIp` 显式钉住参与同步的网卡 IP：自动启发式在多块 RFC1918 网卡（如物理 LAN + VPN/隧道虚拟网卡）之间按枚举序取第一个，可能选中不可回连的隧道地址。

## 测试（本机回环，已验证）

```
powershell -NoProfile -ExecutionPolicy Bypass -File test\run-registry-test.ps1
```

起本地注册表 + 两个设备 agent + 一个错误令牌 agent，断言 13 项：注册发现、新 mtime 胜、
覆盖前备份、对端独有文件拉取、本地独有文件保留（不删）、版本门、SHA-256 一致、mtime 保留、
注册门（错误令牌登记不上）、令牌门（匹配 200 / 不匹配 403 / 缺令牌 403）。**当前 13/13 通过。**

## 证据分级

- ✅ **已实测（本机回环）**：上述 13 项，2026-12-21，Python 3.15.2 + Windows PowerShell 5.1。
- ⏳ **待目标环境实测**：真双机 + NAS 部署验收（需两台设备与 NAS 互相可达，NAS 注册表由使用者部署并确认访问方式）。
  网络层互通不在本工具范围内。