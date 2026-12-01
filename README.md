# 档案照片裁图发布服务 (Archive Photo Crop & Publish API)

FastAPI + SQLite + Pillow 实现的档案照片智能裁图与公开链接发布服务。

## 业务规则

档案照片中：

* **必留框（keep boxes）**：展品所在区域，裁框必须把每个必留框**完整包入**（允许贴边）。
* **禁露框（forbidden boxes）**：姓名、联系方式等不得公开的区域，裁框**不得与其内部重叠**（允许贴边）。

裁框规则（"现行规则"）：

1. 整像素矩形，严格 **4:3**（`w = 4t`, `h = 3t`，`t` 为正整数）；
2. 完整包含所有必留框，允许贴边；
3. 不与任何禁露框内部重叠，允许贴边；
4. 不超出照片画布，允许贴画布边；
5. 在所有可行裁框中推荐**面积最大**者；同面积按最靠近画布中心确定唯一解；
6. 无可行解时返回 `422 no_solution` 并附原因，而不是返回错误裁框。

生命周期规则：

* 档案员核准时按**当前的**必留/禁露框重新校验，合规才发公开链接；
* 改框（任一组整体替换）后立即按现行规则复查所有已核准裁片，不合规者**立即停供**（公开链接返回 404）；
* 把框改回原状**不会**自动恢复链接，必须重新核准；重新核准复用原 token，同一链接恢复出图；
* 只停不合规的裁片，其他档案/裁片的链接照常出图；
* 公开链接出图前还会再做一次实时合规复查（纵深防御），任何漏网的不合规裁片也无法出图。

## 换原图（错裁底图的替换）

档案员用**同一份原件导出的完整 PNG**换掉误裁了边的底图时，已引用的裁片必须照原样使用。
`PUT /records/{id}/image` 以 multipart 上传新 PNG，并填写**旧图左上角在新图中的整数坐标**
`offset_x` / `offset_y`（均可为 0）。

换图规则：

* 新旧图**每边至多 2048 像素**；新图必须是包含旧图的完整导出，
  即旧图整体落在新图内（否则返回 `422 offset_out_of_bounds`）；
* 必留框、禁露框和**全部裁框**（含已停供的）按同一个 offset 平移；
  任何平移后的框出界即整体退回，响应说明是哪个框/token 出界；
* 每条旧链接对应的裁片在换图前后必须**逐像素 RGBA 相同**：比较全部裁片，
  **已停供的也参与**；任一裁片像素不一致即退回，并指明 token 与原因；
* 比对不持有写锁。比对期间仍可改框和核准；提交前在 `BEGIN IMMEDIATE` 事务里
  重新读取最新框与裁片，**先提交的框和裁片一并计入**比对，全部符合才提交；
* 若比对期间底图已被另一次换图替换，本次换图退回 `409 image_changed_during_comparison`；
* 成功时原图、宽高、必留框、禁露框、全部裁框坐标**在同一个事务里一起切换**；
  旧链接的地址（token）与供图状态（approved/revoked）照旧；
  公开取图在换图提交期间读到的要么是完整旧数据，要么是完整新数据，不会混用；
* 换图失败返回 422/409 与 `detail.code`、`detail.message`，本次请求**不改动**原图、
  标注和裁片（单一事务回滚）；
* 每次成功换图记入 `image_replacements` 审计表，可用
  `GET /records/{id}/replacements` 查看（新旧 SHA-256、尺寸、offset、比对裁片数）。

## 数据模型（SQLite）

数据库文件默认 `/data/archive.db`（环境变量 `ARCHIVE_DB` 可覆盖），PNG 原图以 BLOB 存库：

| 表 | 内容 |
| --- | --- |
| `records` | PNG 原图 BLOB、文件名、画布宽高、时间戳 |
| `keep_boxes` | 必留框（整组替换） |
| `forbidden_boxes` | 禁露框（整组替换，**至多 20 个**） |
| `crops` | 裁框坐标、公开 token、`approved`/`revoked` 状态、核准/吊销时间与原因 |
| `image_replacements` | 换图审计：新旧 SHA-256、尺寸、offset、比对裁片数、平移明细 |

## 用 Docker Compose 启动

```bash
docker compose up --build -d
# 打开交互式文档
open http://localhost:8000/docs      # 浏览器访问 /docs
curl http://localhost:8000/health
```

SQLite 数据保存在命名卷 `archive-data`（容器内 `/data`），容器重建不丢数据。
停止：`docker compose down`（加 `-v` 同时删除数据卷）。

> 注意：本仓库交付的沙箱环境没有安装 Docker Engine，因此 Compose 文件已写好并通过 YAML
> 校验，但无法在此环境实际 `docker compose up`。下文"本地直跑"方式可完成等价验证。

## 本地直跑（无 Docker 时的等价方式）

```bash
python3 -m venv .venv                         # 若系统 Python 没有 pip
.venv/bin/python .bootstrap/get-pip.py        # 引导 pip（按需）
.venv/bin/python -m pip install -r requirements.txt
mkdir -p data
ARCHIVE_DB=$PWD/data/archive.db .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

## 接口一览（详见 `/docs` Swagger UI）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/records` | multipart 上传 PNG + 必留框组 + 禁露框组（≤20） |
| GET | `/records` / `/records/{id}` | 列表 / 详情（含框与裁片状态） |
| GET | `/records/{id}/image` | 原始 PNG |
| PUT | `/records/{id}/image` | **换原图**：multipart 上传完整 PNG + `offset_x`/`offset_y`，平移全部框与裁框并逐像素校验 |
| GET | `/records/{id}/replacements` | 换图审计记录 |
| PUT | `/records/{id}/boxes/keep` | **整组替换**必留框，随后立即复查并停供不合规裁片 |
| PUT | `/records/{id}/boxes/forbidden` | **整组替换**禁露框（≤20），随后立即复查并停供 |
| GET | `/records/{id}/recommendation` | 最大面积 4:3 推荐裁框；无解返回 422 |
| POST | `/records/{id}/approvals` | 档案员核准（空 body 用推荐框，或给自定义框）；按现行规则复查后发公开链接 |
| GET | `/records/{id}/crops` | 该档案全部裁片及状态 |
| GET | `/archiver/crops` | 全部裁片总览（含吊销原因） |
| GET | `/public/crops/{token}` | 公开链接：仅 `approved` 且实时合规时返回 PNG，否则 404 |

框坐标为整像素 `{x, y, w, h}`，原点在左上角；框组用 JSON 提交，
如 `{"boxes":[{"x":40,"y":60,"w":280,"h":300}]}`。

## 在 /docs 手动试一次（核准出图 + 改框停供）

1. `POST /records`：上传 PNG，`keep_boxes` 填展品框，`forbidden_boxes` 填姓名/联系方式框；
2. `GET /records/{id}/recommendation`：拿到最大 4:3 推荐裁框（无解会得到 422 与原因）；
3. `POST /records/{id}/approvals`：body 留 `{}` 核准推荐框，响应里取 `crop.url`；
4. 浏览器或 curl 打开该 `url`：得到裁好的 PNG；
5. `PUT /records/{id}/boxes/forbidden`：用覆盖原裁框的新禁露框整组替换，
   响应 `revoked_crop_tokens` 列出被停供的 token，原链接立刻 404；
6. 再把禁露框改回原值 → 链接**仍是 404**；
7. 再次 `POST /records/{id}/approvals` → 返回 `reactivated`，同一链接恢复出图。

## 在 /docs 演示换图

1. 先按上一节上传、核准，得到一个公开 `url`，用 curl 保存当前裁片：
   `curl -s http://localhost:8000/public/crops/<token> -o before.png`；
2. 准备新图：把原 PNG 粘贴到更大的画布某个整数位置（例如左边 60、上边 40）；
3. 在 `/docs` 找到 `PUT /records/{id}/image`，`Try it out`：
   * `record_id` 填档案 id；
   * `file` 选择新 PNG；
   * `offset_x` 填 `60`，`offset_y` 填 `40`；
   * `Execute` → 200，响应里 `keep_boxes`、`forbidden_boxes`、`crops[].box`
     全部加上 `(60, 40)`，`crops[].token`/`status` 不变，`verified_crops` 为比对条数；
4. 用同一 `url` 再取一次图：200，且与 `before.png` **逐字节不同**（PNG 编码可能不同），
   但用 Pillow 解码后的 RGBA 像素逐一相同；
5. 故意填错 offset（例如把已平移过的图再按错误位置声明）→ 422
   `crop_pixels_changed`，原图、框、裁片和链接都保持原样；
6. `GET /records/{id}/replacements` 查看换图审计。

## 自动化测试与端到端演练

```bash
# 单元 + API 测试（TestClient + 真实 SQLite + 真实 PNG，共 45 项）
ARCHIVE_DB=/tmp/test-archive.db .venv/bin/python -m pytest tests/ -q

# 对运行中的服务做端到端演练（41 项检查，含像素尺寸、状态机与换图）
.venv/bin/python -I scripts/e2e_check.py
```

另含 `scripts/make_sample.py` 生成 640×480 示例档案图（左侧展品、右侧姓名与联系方式面板）。

## 并发与一致性说明

* 写操作（上传、改框、核准、换图提交）统一用 `BEGIN IMMEDIATE` 事务，
  先取写锁再读取校验，校验结果在提交时仍然成立；
* 换图的像素比对在写锁之外完成，只在最后一步取锁复核；
  因此比对期间档案员可以继续改框和核准，换图会把先提交的变更一并计入；
* 数据库启用 WAL；公开取图在一个只读快照里同时读取裁片、原图和框，
  配合换图的单事务切换，读到的一定是完整的一套数据。

## 目录结构

```
app/            FastAPI 应用、SQLite 层、几何算法、Pillow 图像处理
tests/          几何穷举交叉验证 + API 端到端测试
scripts/        示例图生成与端到端演练脚本
Dockerfile      python:3.11-slim，含 /health HEALTHCHECK
docker-compose.yml  单服务 + 命名卷 archive-data
```
