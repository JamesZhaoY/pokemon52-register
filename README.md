# pokemon52-register

52pokemon（宝可梦星云）自动化注册与订阅提取工具：协议层直连 V2Board REST API，完成
「注册 → 选套餐 → 优惠码清零 → 0 元订单核销 → 订阅链接落库」的全链路闭环。

本项目从 `bkm.txt` 接力单提取完成，**框架层与站点适配器彻底解耦**：

```
pokemon52-register/
├── run.py                      # CLI 入口（dry-run / debug / 跑批 / 守护 / 回登校验 / 去重）
├── config.example.json         # 配置模板
├── core/                       # 母港框架层（与站点无关，可复用到其他站点）
│   ├── errors.py               #   错误分类 = Runner 的路由信号
│   ├── log.py                  #   分级日志 + 敏感字段遮蔽
│   ├── config.py               #   JSON -> 强类型 dataclass + 前置校验
│   ├── protocol.py             #   HTTP 会话 / 代理轮换 / 适配器基类
│   ├── mail.py                 #   接码 provider：mailhub | imap | file | console
│   ├── runner.py               #   跑批调度 / 重试 / 并发 / 守护
│   ├── store.py                #   台账落库 + 产物校验
│   └── cipher.py               #   置换式响应解密（折叠 N 轮 = 一次 translate）
├── pokemon52/
│   └── adapter.py              # 站点适配器：API 协议复刻 + 业务状态机
├── web/                        # 零依赖本地 Web 可视化控制台
│   ├── server.py               #   ThreadingHTTPServer + REST API + SSE 日志流
│   └── static/                 #   单页前端（概览/产物台账/配置与池编辑/加解密工具）
├── tests/
│   ├── mock_site.py            # 离线 mock 站点（含加密/白名单/限流/订单约束）
│   └── test_adapter.py         # 26 个用例：解密、配置、全链路、异常分支
├── tools/
│   └── e2e_offline.py          # 不依赖 pytest 的端到端自测
├── results/                    # 运行产物（已 gitignore）
└── logs/                       # 运行日志（已 gitignore）
```

---

## 快速开始

```powershell
# 1) 依赖
python -m pip install -r requirements.txt

# 2) 配置
copy config.example.json config.json
#    编辑 config.json：mail.provider / mail.pool_file / proxy.mode / site.coupon_code

# 3) 只校验配置与站点点连通性（不注册）
python run.py --dry-run

# 4) 单账号串行调试（详细日志）
python run.py --debug

# 5) 正式跑批
python run.py -c 1 -n 1          # 先跑 1 个验收闭环
python run.py -c 4 -n 20         # 4 并发、本次最多 20 个

# 6) 运维
python run.py --verify           # 回登校验台账里所有账号
python run.py --dedupe           # 台账去重
python run.py --daemon --target-keys 5 --interval 600   # 守护补货

# 7) 可视化 Web 控制台（零额外依赖，默认监听 127.0.0.1:8765）
python run.py --web
python run.py --web --port 9000 --no-browser
```

## 配置要点

| 字段 | 说明 |
|---|---|
| `site.api_base` | API 主机，默认 `https://api123.136470.xyz/api/v1` |
| `site.plan_id` | 目标套餐，默认 `8`（入门精灵球） |
| `site.coupon_code` | 优惠码，默认 `幸福蛋`；置空则按原价下单并因需支付而终止 |
| `site.preferred_period` | 优先周期，默认 `month_price`；受优惠码 `limit_period` 约束 |
| `mail.provider` | `pickup`（取件链接，如 iCloud HME）/ `mailhub`（生产）/ `imap`（通用）/ `file`（离线）/ `console`（手动） |
| `mail.pool_file` | 邮箱池，一行一个（`pickup` 模式为 `邮箱----取件URL`），**取出即删**（并发不抢号） |
| `proxy.mode` | `direct` / `single` / `pool` / `rotate` |
| `password` / `password_pool` | 留空则按 `password_prefix` + 随机体生成 |
| `password_length` | 生成密码长度，**必须 ≥ 8**（前端 `min:8`） |

`${ENV_VAR}` 语法可注入环境变量，凭据不必写进文件：

```json
"password": "${SITE_PASSWORD}",
"host": "${IMAP_HOST}"
```

`mailhub` 与 `imap` 方式的密钥走环境变量：`MAILHUB_BASE`、`MAILHUB_KEY`。

---

## 逆向情报（协议复刻核心）

### 1. API 主机藏在懒加载分包里

前端 JS 中**不存在**任何 `/api/` 明文；`baseURL` 位于 44 个懒加载 chunk 之一
（`Dta3Ylht`）的 axios 配置中。这是整道题最大的坑。

### 2. 响应体加密：base64 + 10 轮置换替换

```python
CIPHER = "nsz{gAWrkXlx08J6Eq:V4[deO1DQTCwm2oB3ty9jSYI]7RM5bHiUaf,c}KuPGpNhZLvF"
PLAIN  = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789,[]{}:"
```

两个字母表都是 68 个**互不重复**的字符，因此这是一个 **68 元置换** `p`：

* 连续 10 轮 = `p**10`，可折叠成一张等价表（一次 `str.translate`）
* 置换阶实测 **732**，`10` 不是 732 的倍数 → **这层替换真的会改变字节**，不能跳过
  （`core.cipher.permutation_order()` 可复算，`rounds_cancel(732) is True`）
* `rounds` 可配置：表结构若改版，只改配置即可

`decrypt_body()` 的处理链：`{` 开头直接透传 → padding → base64 → UTF-8 严格解码 →
折叠置换表 translate → JSON。空体 / HTML 错误页 / 非 UTF-8 都被归类为**网络层失败**
而不是业务失败，避免误诊。

### 3. 接口全景（V2Board / WYX2685 分支）

| 方法 路径 | 作用 | 关键返回 |
|---|---|---|
| `GET /guest/comm/config` | 公开配置 | `email_whitelist_suffix`、`is_email_verify`、`is_recaptcha` |
| `POST /passport/comm/sendEmailVerify` | 发验证码 | `data: true` |
| `POST /passport/auth/register` | 注册 | `data.token`、`data.auth_data` |
| `POST /passport/auth/login` | 回登校验 | `data.auth_data` |
| `GET /user/plan/fetch[?id=]` | 套餐 | `month_price…onetime_price` |
| `POST /user/coupon/check` | 优惠码校验 | `limit_period`、`limit_plan_ids` |
| `GET /user/order/fetch` | 既有订单 | `status`、`trade_no` |
| `POST /user/order/cancel` | 取消残留单 | — |
| `POST /user/order/save` | 下单 | `data: trade_no` |
| `GET /user/order/detail` | 实付核算 | `total_amount`、`discount_amount` |
| `GET /user/order/getPaymentMethod` | 支付方式 | `[{name,value}]` |
| `POST /user/order/checkout` | 核销 | 0 元 → 非 http；有价 → 支付链接 |
| `GET /user/order/check` | 状态轮询 | `0待支付/1待处理/2已取消/3已完成` |
| `GET /user/getSubscribe` | 订阅资产 | `subscribe_urls[]`、`token`、`uuid`、`expired_at` |

请求头：`theme-ua: mala-pro`、`Origin`/`Referer` 指向站点、`Authorization: <auth_data>`
（**非 JWT**）。请求体用 urlencoded（PHP `$_POST` 与 multipart 解析一致）。

### 4. 业务状态机与强制顺序

```
邮箱后缀白名单 ──✗──▶ AccountDead（丢弃，不重试）
      │✓
人机验证开启 ────✗──▶ AccountDead（协议流过不了码，提前退出，不浪费邮箱）
      │✓
密码 < 8 位 ─────✗──▶ RegisterError（前置拦截，不发请求）
      │✓
发信 → 收 OTP（since=now-5s 防旧码）→ 注册 → 注入 Authorization
      │
选套餐 → coupon/check 拿 limit_period → 周期决策（优先 month_price，否则按价降级）
      │
★ 清理残留未支付订单（status==0）── 否则 order/save 直接被拒
      │
order/save → order/detail 核对金额 → getPaymentMethod → checkout
      │
checkout 返回 http URL ──▶ RegisterError(payment_required)（优惠码失效人工支付）
      │
order/check 轮询到 3 → 套餐下发 → getSubscribe 取全量 subscribe_urls
      │
落库：results/accounts.txt + results/subscriptions.jsonl（0600）
```

---

## 错误路由（框架如何决定继续/放弃）

| 异常 | 语义 | Runner 处理 |
|---|---|---|
| `AccountDead` | 后缀不符 / 已注册 / 人机验证 | 丢弃，记 `dead`，不重试 |
| `ProxyRotationRequired` | HTTP 429/403/407/451 或代理错误 | 换 IP 重试，上限 `max_rotations` |
| `ArtifactMissing` | 账号已成但订阅未取到 | 账号入台账，单独重取产物，记 `partial` |
| `RegisterError` | 一般失败 | 退避重试 `max_retries` 次后记 `failed` |

Stats 输出：`ok / partial / failed / dead / attempts / rotations / elapsed`。

---

## 测试

```powershell
python -m pytest tests -q          # 26 个用例
python tools/e2e_offline.py -n 2   # 端到端：Runner + file 接码 + mock 站点
```

覆盖的边界：

* 解密往返（含中文、非 10 轮）、空体、HTML 错误页、置换阶 732 自检
* 配置：未知字段告警、`int→float` 纠正、短密码拦截、非法代理模式
* 全链路 0 元闭环；人机验证 / 后缀白名单 / 短密码**发信前**拦截
* 残留未支付单必须取消；优惠码与套餐不匹配；有价订单报 `payment_required`
* 429 → `ProxyRotationRequired`；网关 5xx → `stage=network`
* 订阅失败重试恢复；账密回登校验

`tools/e2e_offline.py` 用一个投递线程把 mock 生成的验证码写成 `.eml` 文本投递到
`watch_dir`，因此走的是**真实的** `file` 接码 provider 和真实 `Runner` 代码路径。

---

## 产物与安全

| 文件 | 内容 | 权限 |
|---|---|---|
| `results/accounts.txt` | `邮箱----密码` 台账 | 默认 |
| `results/subscriptions.jsonl` | 明细：邮箱/密码/套餐/订单/auth_data/订阅链接 | 强制 `0600` |
| `results/good.txt` | 仅通过产物校验的订阅链接 | `0600` |

* `auth_data` 是**面板完整会话凭据**，等于账号控制权，因此明细文件强制收紧权限
* 日志默认脱敏：`token=` 只留前 4 位、邮箱打码、`Authorization`/`auth_data`/`password` 全部 `***`
* `.gitignore` 已排除 `results/`、`logs/`、`config.json`

---

## 已知限制

1. **机房 IP 反爬**：订阅域 `*/api/v1/client/subscribe` 对机房出口返回 403 空体
   （同一 IP 访问域根 200、错误 token 同样 403），浏览器 UA 会命中
   `The User-Agent has been blocked` 白名单。需家宽/移动网络 + 客户端 UA 拉取。
   这是站点侧限制，不影响账号与链接本身的正确性。
2. **人机验证**：`is_recaptcha=1` 时协议流无法过码，适配器提前 `AccountDead`，
   不会空耗邮箱与 IP。
3. **优惠码时效**：`幸福蛋` 若被站点下线，`coupon/check` 会返回 400，流程在
   `coupon` 阶段终止并给出明确错误，不会产生扣费订单。

## 新增站点

1. 复制 `pokemon52/adapter.py` 为 `newsite/adapter.py`
2. 继承 `ProtocolAdapter`，实现 `register()` 与 `extract_artifact()`
3. 在 `run.py` 的 `SITE_ADAPTERS` 注册，`config.json` 的 `site` 段按需填写
