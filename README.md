# ebook-treasure-chest

城通网盘（ctfile）电子书批量下载工具。

## 功能特性

- **三层流水线**：解析 md 文件 → 获取 CDN 直链 → 并发下载
- **双模式 CDN 获取**：API 模式（httpx，推荐）+ Playwright 浏览器备选
- **断点续传**：支持 Range header 断点续传，失败自动重试
- **SQLite 状态机**：`pending → cdn_acquired → downloading → completed / failed`
- **并发控制**：`asyncio.Semaphore` 限制并发数 ≤5（可配置）

## 目录结构

```
ebook-treasure-chest/
├── src/
│   ├── __init__.py
│   ├── api_client.py     # httpx → z701.com → webapi.ctfile.com CDN 获取
│   ├── fetcher.py        # Playwright 备选（API 失效时启用）
│   ├── downloader.py     # asyncio + httpx 并发下载，断点续传
│   ├── queue_manager.py  # 生产者-消费者队列编排
│   ├── database.py       # SQLite 状态管理
│   ├── parser.py         # 解析 md/ 目录下 .md 文件
│   └── cli.py            # CLI 入口
├── data/     # SQLite 数据库
├── logs/     # 日志（预留）
├── downloads/ # 下载文件输出目录
├── md/        # 克隆的 GitHub md/ 目录放这里
├── requirements.txt
└── README.md
```

## 快速开始

### 1. 安装依赖

```bash
pip install -r requirements.txt
playwright install chromium   # 仅 Playwright 备选模式需要
```

### 2. 初始化数据库

```bash
python -m src.cli init
```

### 3. 克隆 md 文件仓库

```bash
git clone https://github.com/<user>/ebook-treasure-chest.git \
  --depth 1 --filter=blob:none --sparse \
  ebook-treasure-chest-repo
cd ebook-treasure-chest-repo
git sparse-checkout set md
```

将 `md/` 目录软链接或复制到项目目录：

```bash
ln -s /path/to/ebook-treasure-chest-repo/md ./md
```

### 4. 预览解析结果（可选）

```bash
python -m src.cli parse ./md -c 文学 -n 10
```

### 5. 运行完整流水线

```bash
python -m src.cli run \
  --md-dir ./md \
  --dest-dir ./downloads \
  --category 文学 \
  --workers 5 \
  --retry 3
```

### 6. 其他命令

```bash
# 查看状态
python -m src.cli status

# 重试失败任务
python -m src.cli retry

# 全部重置
python -m src.cli reset
```

## 常见操作场景 (恢复与重试)

### 场景 A：当前下载正在跑，不想中断，但有部分任务失败
等待当前运行的任务跑完，然后：
1. 重置所有 `failed` 任务（会清掉过期的 CDN 链接，强制重新获取新链接）：
   ```bash
   python -m src.cli retry
   ```
2. 提高重试次数重跑（`.tmp_zips` 目录中的文件会自动断点续传，不会从头重复下载）：
   ```bash
   python -m src.cli run -d md_temp/md -o downloads -w 2 -r 15
   ```

### 场景 B：进程被 Kill 或崩溃后重启
进程异常退出会导致部分任务卡在 `downloading` 状态，重启后需要先清理这些孤儿任务：
1. 修复卡在 `downloading` 状态的孤儿任务（重置为 `pending` 并清空过期链接）：
   ```bash
   python -m src.cli fix-stale
   ```
2. 重置其他 `failed` 任务：
   ```bash
   python -m src.cli retry
   ```
3. 重新运行下载：
   ```bash
   python -m src.cli run -d md_temp/md -o downloads -w 2 -r 15
   ```

### 场景 C：系统重启后无人值守循环补齐（推荐）

系统重启或长时间中断后，用以下脚本可自动处理孤儿任务、failed 重试、并循环下载直到指定分类全部完成：

```bash
cd /path/to/ebook-treasure-chest && while true; do
  python -m src.cli fix-stale          # 清理孤儿 downloading 任务 → pending
  python -m src.cli retry              # 把 failed 重新入队 → pending
  python -m src.cli run \
    -d md_temp/md \
    -o downloads \
    -c 文学 \
    -w 2 \
    -r 15
  left=$(sqlite3 data/ebook.db \
    "SELECT COUNT(*) FROM tasks WHERE category='文学' AND status IN ('pending','downloading','failed');")
  done_cnt=$(sqlite3 data/ebook.db \
    "SELECT COUNT(*) FROM tasks WHERE category='文学' AND status='completed';")
  total_cnt=$(sqlite3 data/ebook.db \
    "SELECT COUNT(*) FROM tasks WHERE category='文学';")
  echo "文学进度: completed=${done_cnt}, total=${total_cnt}, left=${left}"
  if [ "$left" -eq 0 ]; then
    echo "文学分类全部补齐完成。"
    break
  fi
done
```

**参数说明：**
- `-c 文学`：只处理「文学」分类，换成其他分类名即可
- `-w 2`：2 个并发 worker（网络一般时推荐，防限流）
- `-r 15`：每个文件最多 retry 15 次
- 每轮 `run` 结束后自动判断剩余量，为 0 则退出
- `retry` 命令目前为全局重置（不限分类），若同时跑多个分类请注意

> **提示**：每轮跑完后可以使用 `python -m src.cli status` 检查数量。如果还有 `failed`，可以继续 `retry` + 重跑。千万**不要删除** `downloads/.tmp_zips/` 目录中的未完成文件，断点续传机制会智能复用已下载的字节。

## CLI 参数

| 参数 | 说明 | 默认值 |
|------|------|--------|
| `--md-dir` | md 文件目录 | `md` |
| `--dest-dir` | 下载输出目录 | `downloads` |
| `--category` | 指定分类（子目录名） | 全部 |
| `--workers` | 并发数 | `5` |
| `--retry` | 失败重试次数 | `3` |
| `--use-browser` | 使用 Playwright 代替 API | `False` |
| `-v` | 开启 DEBUG 日志 | `False` |

## 数据库状态说明

```
pending       → 等待获取 CDN 链接
cdn_acquired → CDN 链接已就绪，等待下载
downloading   → 下载中
completed     → 下载完成
failed        → 失败（已超过重试上限）
```

## 注意事项

- CDN 链接含时间戳参数，会过期失效；建议获取后尽快下载
- 城通网盘普通用户需等待 5 分钟倒计时，CDN 才生效
- 请勿设置过高并发（>10），可能被限流封禁
