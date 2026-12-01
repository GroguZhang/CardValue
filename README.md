# CardValue

> 球星卡全栈数字资产与智能分析平台：集 **资产库管理**、**六维严格定价引擎**、**二级市场捡漏雷达**、**AI 评级与居中度实验室** 与 **130point 浏览器同步插件** 于一体。

## 核心模块

| 目录 | 模块 | 说明 |
| :--- | :--- | :--- |
| [`card-vault/`](./card-vault) | **Card Vault 数字资产库** | FastAPI + SQLite + OpenCV + Checklist v3.5 真值锚定 + `pricing_engine_v1` 六维定价引擎 |
| [`radar/`](./radar) | **捡漏雷达（Sniper Radar）** | 二级市场实时扫描、AI Gatekeeper 降级重算、4 线程并发短词召回 |
| [`grading-lab/`](./grading-lab) | **AI 评级与居中度实验室** | OpenCV 透视矫正、居中度测量、四层评分引擎与 DeepSeek 视觉缺陷判定 |
| [`tools/`](./tools) | **浏览器同步插件** | `cardvault_130point_sync.user.js`（130point 历史成交一键同步） |
| [`docs/`](./docs) | **架构与工程文档** | 系统架构、设计演进与拆解文档 |

## 快速开始

参见各子模块目录内的 `README.md` 与 `docker-compose.yml`。
