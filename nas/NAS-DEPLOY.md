# NAS 部署说明（GameSaveP2PSync 注册表）

这个包是 `GameSaveP2PSync` 的 **NAS 侧**部署物料。它只做一件事：当"设备注册表"，
让每台 Windows 设备知道**还有哪些设备在同步名单里**，以及互相怎么连（IP:端口）。
文件同步本身是设备之间直连完成的，NAS 不碰任何存档数据。

## 包内容

| 文件 | 用途 |
| --- | --- |
| `registry.py` | 注册表服务本体（纯 Python 标准库，需 **Python 3.7+**，无需 pip 装任何包） |
| `docker-compose.yml` | 部署方式 A：Docker / Container Manager（推荐成品 NAS） |
| `gss-registry.service` | 部署方式 B：systemd（标准 Linux / 自建 NAS） |
| `NAS-DEPLOY.md` | 本说明 |

## 第 0 步：生成令牌（两种方式通用，先做）

```bash
openssl rand -hex 16
# 没有 openssl 就用：
python3 -c "import secrets;print(secrets.token_hex(16))"
```

把输出记下来。**所有 Windows 设备的 `config.json` 里 `registry.token` 必须填同一个**，
NAS 启动参数里也是它。令牌就是访问边界：不带对令牌的请求一律 403，
没注册进名单的设备根本不会出现在 `/peers` 里。

## 方式 A：Docker（群晖 / 绿联等带 Container Manager 的成品 NAS）

1. 在 NAS 建目录 `gss-registry/`，结构如下：

   ```
   gss-registry/
   ├── docker-compose.yml   （本包复制进去）
   └── data/
       └── registry.py      （本包复制进去）
   ```

2. 编辑 `docker-compose.yml`，把 `CHANGE_ME` 换成你的令牌。
3. 启动：`cd gss-registry && docker compose up -d`（旧版 Docker 用 `docker-compose up -d`）。
   镜像为官方 `python:3.12-alpine`；`restart: unless-stopped` 已配置，NAS 重启自动拉起。

## 方式 B：systemd（标准 Linux / 自建 NAS）

文件头部有逐条注释步骤，摘要：

```bash
sudo mkdir -p /opt/gss-registry
sudo cp registry.py /opt/gss-registry/
sudo cp gss-registry.service /etc/systemd/system/
# 编辑 /etc/systemd/system/gss-registry.service：
#   ExecStart 里的 REPLACE_ME 换成令牌；python3 路径不对就先 which python3 改掉
sudo systemctl daemon-reload
sudo systemctl enable --now gss-registry
```

## 防火墙

放行 **TCP 47850** 入站，来源**限家庭子网**（例如 `192.168.3.0/24`）。
注册表全链路是明文 HTTP + 共享令牌，只适合受信任内网；不要把 47850 暴露到公网。

## 部署后验证（在 NAS 上跑）

```bash
curl http://127.0.0.1:47850/ping
#   期望: pong

curl -H "X-Gss-Token: <你的令牌>" "http://127.0.0.1:47850/peers?exclude="
#   期望: {"ok":true,"peers":[...]}   （刚部署时是空数组 []）

# 故意带错令牌，期望: 403 {"ok":false,"error":"bad or missing token"}
curl -H "X-Gss-Token: WRONG" "http://127.0.0.1:47850/peers?exclude="
```

三条都符合预期，NAS 侧就绪。

## 然后 Windows 设备侧

每台设备 `config.json`：

```json
{
  "registry": { "url": "http://<NAS-IP>:47850", "token": "<同一个令牌>" },
  ...
}
```

GUI 里点"测试连接"应显示连通；agent 起来后 60 秒内自动注册，设备就会出现在
`/peers` 名单里，同步即可开始。`registry.json` 是唯一状态文件（每次变更原子写入），
注册表重启后自动恢复名单，无需任何迁移操作。

## 已验证范围（证据分级）

- ✅ `registry.py` 14 项端点/并发/持久化测试全过（`test/test_registry_nas.py`，Python 3.15 实测；
  代码无 3.7+ 以上特性，兼容各 NAS 常见 Python 版本）。
- ✅ 注册表在真实同步链路中端到端验证过（双 agent 回环 13/13：注册、名单、令牌门 403）。
- ⏳ `docker-compose.yml` 与 `gss-registry.service` 为模板级校验（本机无 Docker/systemd，
  未起过真容器）；结构为标准写法，若你的 NAS 管理界面有差异，以界面生成的为准。