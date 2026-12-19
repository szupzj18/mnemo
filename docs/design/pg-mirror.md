# PG 镜像：可选的中心化存储

## 目标

- 设备离线（关机、合盖、出门在外）时，还能搜到它的会话和知识卡片，也能读取命中位置的上下文。
- 这是可选扩展。不配置 PG 时，mnemo 的行为、依赖和安装方式完全不变。

### 不做的事

- **不替代各设备自己的 `index.db`**。各设备的 `index.db` 仍是索引的唯一来源。PG 只存一份副本，丢了可以从各设备重新推送重建。
- **不上传原始会话日志**。`raw=true` 读取、`mnemo session --raw` 仍只能在会话所在的设备上执行。
- **不在 PG 里做跨设备的统一打分**。PG 返回的结果和其他设备一样，作为一个排好序的列表参加 RRF 合并。
- **不引入 Python 依赖**。PG 通过 `psql` 命令行访问，只有配置了 PG 的设备需要装它（macOS 用 `brew install libpq`，Linux 装 `postgresql-client`）。

## 角色：镜像节点

PG 在 mnemo 里是一种新的邻居，叫**镜像节点**。它登记在 `remotes.json` 里，`kind` 为 `pg`：

```json
{"name": "nas-pg", "kind": "pg", "dsn": "host=nas-pg port=5432 dbname=mnemo user=mnemo"}
```

```mermaid
flowchart LR
  subgraph 设备
    A[MacBook<br/>index.db]
    B[Mac mini<br/>index.db]
    C[devbox<br/>index.db]
  end
  P[(NAS 上的 PG<br/>镜像)]
  A -- mnemo mirror push --> P
  B -- mnemo mirror push --> P
  C -- mnemo mirror push --> P
  A -. 搜索：本机 + SSH 邻居 + 镜像 .-> P
```

| 操作 | SSH 邻居 | 镜像节点 |
|---|---|---|
| 写入 | 各设备自己建索引 | 各设备用 `mnemo mirror push` 推送自己的索引 |
| 搜索 | SSH 执行 `mnemo search` | `psql` 查询 PG |
| 读取上下文 | SSH 执行 `mnemo context/session` | 设备在线时去设备上读；离线时从 PG 读 |
| 代码升级、拓扑探测、转发 | 参与 | 不参与 |

## 部署：NAS 上的 PG

NAS（UGREEN DH4300 Plus，arm64）不在 Tailscale 里，离家后无法访问。所以 PG 和一个 Tailscale 容器放在同一个 compose 项目里，让 PG 以 `nas-pg` 的名字加入 tailnet：

```yaml
# ~/nas/docker/mnemo-pg/docker-compose.yaml（Mac mini 上的挂载路径）
services:
  tailscale:
    image: tailscale/tailscale:stable
    hostname: nas-pg
    restart: always
    environment:
      TS_AUTHKEY: ${TS_AUTHKEY}       # 一次性 key，登录后写入 state，可从 .env 删除
      TS_STATE_DIR: /var/lib/tailscale
      TS_USERSPACE: "true"            # 不需要 /dev/net/tun 和 NET_ADMIN
    volumes:
      - ./tailscale:/var/lib/tailscale
  pg:
    image: postgres:17-alpine
    restart: always
    network_mode: service:tailscale   # 只在 tailnet 上监听，不暴露到家里局域网
    environment:
      POSTGRES_DB: mnemo
      POSTGRES_USER: mnemo
      POSTGRES_PASSWORD: ${PG_PASSWORD}
    volumes:
      - ./data:/var/lib/postgresql/data
```

- 镜像沿用 NAS 上其他服务的做法：在 Mac 上 `docker pull --platform linux/arm64`，`docker save` 成 tar 放进 `docker/images/`，再在 NAS 的 Docker 页面导入并创建项目。
- `.env`（`TS_AUTHKEY`、`PG_PASSWORD`）权限设为 600，不进任何仓库。
- 各设备在 `~/.pgpass`（600）里存密码，`dsn` 里不写密码。
- 未验证：在 userspace 模式下，从 tailnet 进来的连接能不能转到同一网络命名空间里的 PG。部署时先用 `psql` 连一次确认；不行就改成内核模式（加 `/dev/net/tun` 和 `NET_ADMIN`）。
- MacBook 已有 `psql`，Mac mini 还没装，需要 `brew install libpq`。
- 数据目录 `./data` 在 NAS 本机磁盘上，由容器直接读写。不要从 Mac 上通过 SMB 挂载来运行 PG。
- 规模估算：本机索引 395 个会话、3.6 万条消息，正文约 11 MB。加上 `body` 和 GIN 索引，PG 里每台设备约 50–100 MB。

## PG 表结构

```sql
CREATE TABLE mirror_meta (key text PRIMARY KEY, value text);   -- mirror_schema

CREATE TABLE devices (
  node_id    text PRIMARY KEY,        -- node.json 的 id
  name       text NOT NULL,           -- node.json 的 name，推送时更新
  pushed_at  timestamptz,
  index_schema text                   -- 推送方 index.db 的 SCHEMA_VERSION
);

CREATE TABLE files (
  node_id    text REFERENCES devices ON DELETE CASCADE,
  path       text,
  source     text NOT NULL,
  session_id text, cwd text, title text, started_ts text,
  mtime      double precision NOT NULL,
  size       bigint NOT NULL,
  card       jsonb,                   -- kb 卡片的头部字段；其他来源为 NULL
  PRIMARY KEY (node_id, path)
);

CREATE TABLE messages (
  node_id    text,
  path       text,
  seq        int,                     -- 在文件内的顺序；同一 lineno 可能有多行
  lineno     int NOT NULL,
  source text, session_id text, cwd text, ts text, role text, kind text,
  envelope   boolean,
  body text, text text, grams text,
  tsv tsvector GENERATED ALWAYS AS (
    setweight(to_tsvector('simple', coalesce(text, '')),  'A') ||
    setweight(to_tsvector('simple', coalesce(grams, '')), 'B')
  ) STORED,
  PRIMARY KEY (node_id, path, seq),
  FOREIGN KEY (node_id, path) REFERENCES files ON DELETE CASCADE
);
CREATE INDEX messages_tsv ON messages USING gin (tsv);
CREATE INDEX messages_session ON messages (node_id, session_id);
```

- 中文不需要 zhparser 这类分词扩展。`grams` 列本来就是建索引时生成的中文二字组，用 `simple` 配置的 `to_tsvector` 就能索引。
- PG 的表结构有自己的版本号 `mirror_meta.mirror_schema`。版本不一致时，推送方报错并提示执行 `mnemo mirror push --rebuild`：清空自己设备的数据，再全量推送。镜像是派生数据，所以不需要迁移脚本。

## 写入：`mnemo mirror push`

本机的索引在会话文件变化时，会删掉这个文件的全部行再重写。推送也按文件整份替换，不做行级增量：

1. 先同步本机索引（`sync_if_stale`）。
2. 从 PG 读出本设备的 `files(path, mtime, size)`，和本机的 `files` 表比对。
3. 在一个事务里处理：
   - 本机已删除的文件：删除 PG 里对应的 `files` 行，`messages` 跟着级联删除。
   - 新增或变化的文件：先删掉 PG 里的旧行，再用 `COPY ... FROM STDIN` 写入新行。
   - 最后更新 `devices.pushed_at`。
4. 整个过程是一个 `psql -X -v ON_ERROR_STOP=1 -f -` 进程，SQL 和 COPY 数据都从 stdin 写入。失败时整个事务回滚，下次推送会重新比对。

- 推送是幂等的。离家连不上 PG 时，推送失败就算了，下次连上会补齐。
- 自动推送通过 `mnemo mirror push --install` 安装：macOS 用 launchd，Linux 用 systemd user timer，每 15 分钟跑一次。直接复用 `mnemo link --install` 用的 `service.py`。
- 不在 `mnemo index` 或搜索时顺带推送，避免搜索变慢或者因为网络问题失败。

## 搜索

镜像节点和 SSH 邻居一起在 `fan_out_search` 的线程池里并行查询：

1. **排除在线设备**。查询 PG 时带上 `covered`，也就是本机和本次直接查询的邻居的 `node_id`。这些设备会给出实时结果，PG 只返回其他设备的行。
2. **在线设备查询失败时，用 PG 补上**。某个直接邻居查询失败时，再查一次 PG，只查这台设备的 `node_id`。结果照常参加合并，并在 warnings 里注明「来自镜像，截至某时间」。
3. **路由**。镜像返回的命中，`host` 写成 `<镜像名>/<设备名>`，例如 `nas-pg/macbook-pro`，并带上 `node`（来源设备的 id）和 `mirror: true`。
4. **去重**。`_dedupe` 的比较键从「跳数少的优先」改为「非镜像优先，然后跳数少的优先」。一台设备如果同时通过中继和镜像查到，以中继返回的实时结果为准。
5. **合并**。镜像返回一个列表，作为一个 host 参加 RRF。知识卡片照常排在最前。
6. **不转发**。只有用户直接发起的搜索才查镜像（`visited` 为空）。中继代邻居搜索时不查。每台设备自己决定是否配置镜像，这样也不需要给镜像分配 `node_id` 来防止重复。

查询语句和本机 FTS5 的对应关系：

| FTS5（`build_match`） | PG |
|---|---|
| `text : "tok"*` | `'tok':*A` |
| `grams : ("中文" AND "文字")` | `('中文' & '文字'):B` |
| 词之间 AND，词内各种写法 OR | 相同，`&` 和 `\|` |
| `bm25` 排序 | `ts_rank_cd(tsv, q)` 排序（只影响镜像列表内部的顺序） |
| `snippet(... '[[', ']]' ...)` | 外层对 LIMIT 后的行执行 `ts_headline('simple', text, q, 'StartSel=[[,StopSel=]]')` |
| `source`、`kind`、`cwd`、`since`、`exclude_sessions` 过滤 | 同名列上的 `WHERE` 条件 |

- 查询词通过 `psql -v q=...` 传入，SQL 里用 `:'q'` 引用，由 psql 负责转义，不拼接字符串。
- 结果在 SQL 里用 `json_agg` 拼成 JSON 后一次返回。
- `include_injected` 在镜像上不生效，也就是不搜索 `body`。如果用户指定了它，就在 warnings 里提示。

## 读取上下文

`get_context`、`get_session` 收到 `nas-pg/<设备名>` 这样的路由时：

1. 如果这台设备是可达的直接邻居（按 `node_id` 匹配），就去设备上读，行为和现在完全一样。
2. 否则从 PG 读：用 `seq` 按顺序取出这个文件的 `messages`，再交给现有的 `clip_bodies` 和分页逻辑处理。
3. `raw=true` 在镜像上直接报错：「原始日志只在 <设备名> 上，设备当前离线」。

## 知识卡片

卡片在索引里本来就是 `source=kb` 的 `messages` 行，所以推送时会一起上传。现在卡片的头部字段（`type`、`verified` 等）是在返回结果时从卡片文件读取的。可是设备离线时，搜索方拿不到卡片文件，所以推送时会把头部存进 `files.card`，镜像返回的命中从这一列读取头部。

## CLI

```bash
mnemo mirror add nas-pg --dsn "host=nas-pg dbname=mnemo user=mnemo"   # 检查 psql、连接，建表，写入 remotes.json
mnemo mirror push [nas-pg] [--rebuild]                                 # 推送本设备
mnemo mirror push --install | --uninstall                              # 定时推送
mnemo mirror status                                                    # 每台设备的 pushed_at、文件数、消息数
mnemo mirror rm nas-pg [--purge]                                       # 取消登记；--purge 同时删掉本设备在 PG 里的数据
```

- MCP 和 dashboard 不需要新增入口。搜索结果里的 `mirror: true` 和 coverage 里的镜像状态就够了。
- dashboard 的设备页面显示每台设备的最后推送时间。这个可以放到第二步再做。

## 改动点

| 文件 | 改动 |
|---|---|
| `mnemo/mirror.py`（新） | 调用 psql、建表、推送、搜索、读取 |
| `mnemo/remote.py` | `fan_out_search` 加入镜像节点、失败时的补查、`_dedupe` 的优先级。所有走 SSH 的地方（`pushable`、`upgrade_devices`、`probe_topology`、`remote_status`）跳过 `kind=pg` |
| `mnemo/search.py` | 拆出 `build_match` 的词法分析，FTS5 和 PG 共用。`get_context`、`get_session` 支持镜像路由 |
| `mnemo/cli.py` | `mirror` 子命令 |
| `mnemo/service.py` | 定时推送的服务定义 |
| `docs/multi-device.md` | 新增「镜像」一节 |

`mirror.py` 只有在 `remotes.json` 里存在 `kind=pg` 的节点时才会被调用。不用镜像的设备，代码路径和现在一样。

## 测试

- 单元测试：查询转换（FTS5 词法 → tsquery）、推送时的比对逻辑、`_dedupe` 优先级、镜像路由解析。这些测试用假的 psql 跑，不需要真的 PG。
- 集成测试：设置了 `MNEMO_TEST_PG_DSN` 时才运行。覆盖建表、推送、增量推送、删除、搜索中英文、读取、`--rebuild`。CI 里加一个 postgres service container 跑这一组。
- 端到端：在 MacBook 和 Mac mini 上配好镜像后，让 MacBook 合盖，再从 Mac mini 搜索 MacBook 上的会话，结果应标为 `mirror: true`，并且能读取上下文。

## 安全

- **镜像集中存放了所有设备的会话正文，包括工具输出**。原来各设备的数据分散在各自机器上，访问需要 SSH 权限；现在只要拿到 PG 密码，就能读到全部设备的数据。约束如下：
  - PG 只在 tailnet 上监听，不暴露到局域网或公网。
  - 每台设备的推送用户可以只有自己设备的写权限（用 RLS 按 `node_id` 限制）。第一版先用一个共享用户。
  - `mnemo mirror add` 会明确提示：所有已索引的会话内容都会上传到这个 PG。
- 会话里出现过的密钥，会和本机索引里一样被原样上传。mnemo 现在不做脱敏，这一点不因镜像而改变。

## 已定的取舍

1. **第一版全量推送**，包括工具输出。部署后看实际体积，如果需要，再加 `--kinds` 来只推送部分内容。
2. **NAS 通过 compose 里的 Tailscale 容器接入 tailnet**，不用 Mac mini 做子网路由，避免把整个家庭局域网暴露给 tailnet。
3. **镜像命中的 `host` 写成 `nas-pg/<设备名>`**。这样可以直接复用现有的路由解析，`--host nas-pg` 能选中整个镜像，`--host nas-pg/macbook-pro` 能选中镜像里的一台设备。镜像和中继靠 `mirror: true` 区分。
