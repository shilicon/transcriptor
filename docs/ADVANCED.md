# 进阶使用

[返回使用指南](../README.md) · [开发参考](DEVELOPMENT.md)

日常转写与导出请先阅读仓库首页。本页介绍可选模型、命令行及需要额外配置的用法。

## 可选语音模型

默认模型为 `large-v3`，位于 `models/whisper-large-v3/`。如需使用 `turbo`，在仓库根目录下载后，在新建任务时选择：

```bash
.venv/bin/python -c "from huggingface_hub import snapshot_download; snapshot_download('mlx-community/whisper-large-v3-turbo', local_dir='models/whisper-large-v3-turbo')"
```

模型必须为 MLX 格式，目录中应包含 `config.json` 和 `weights.npz` 或 `weights.safetensors`。安装脚本不会自动下载模型。下载遇到网络问题时，可按网络情况配置 Hugging Face 镜像；Xet 下载卡住时可尝试设置 `HF_HUB_DISABLE_XET=1`。

## AI 章节

新建任务中的 **自动分章** 生成本地规则驱动的基础章节。需要按主题生成章节和标题时，在 **章节** 页另行点击 **AI 自动分章**，也可直接编辑章节时间点与标题。

- **DeepSeek**：使用已配置的 Key，章节页可调整 Base URL 和模型。
- **本地模型**：连接 OpenAI 兼容接口，例如 LM Studio 的 `http://127.0.0.1:1234/v1` 或 Ollama 的 `http://127.0.0.1:11434/v1`，模型填写服务实际加载的标识。应用会探测常见本地端口。
- **分章要求**：可填写“每 3–5 分钟一章，按技术主题细分”等要求。不填写时默认要求生成 6–12 章；自定义要求支持最多 30 章。标题语言可选中文或英文。

仓库的 `./scripts/start_llm.sh` 用于启动 LM Studio 并加载 `gemma-4-e4b-it-mlx`；需要先安装 LM Studio CLI 并准备对应模型。使用其他模型时，按本地服务的实际配置启动即可。AI 服务不可用时仍可使用基础分章或手动编辑。

## 命令行使用

`./transcriptor` 直接执行与 App 相同的转写流水线，无需先启动后端服务，任务完成后返回。

```bash
./transcriptor --help

./transcriptor \
  --file ./访谈.mp4 \
  --title "产品访谈" \
  --speakers "主持人,嘉宾" \
  --num-speakers 2 \
  --language en \
  --model large-v3 \
  --initial-prompt "产品名：Transcriptor" \
  --no-ai-correction \
  --chapters \
  --output-dir ./exports \
  --output-name product-interview
```

YouTube 输入使用 `--youtube` 替代 `--file`：

```bash
./transcriptor --youtube "https://www.youtube.com/watch?v=VIDEO_ID" --language auto --no-ai-correction
```

常用参数：

| 参数 | 作用 |
| --- | --- |
| `--file` / `--input`、`--youtube` / `--youtube-url` | 本地文件或单视频链接，二选一 |
| `--speakers`、`--num-speakers` | 按首次发言顺序的姓名，人数 1–4，默认 2 |
| `--language`、`--model` | `auto/en/zh`；`large-v3/turbo` |
| `--initial-prompt` | 人名、产品名或术语等识别提示 |
| `--[no-]ai-correction` | 是否进行 AI 校正，默认开启 |
| `--[no-]chapters`、`--[no-]glossary` | 基础分章默认开启，领域术语校正默认关闭 |
| `--deepseek-base-url`、`--deepseek-model` | AI 服务地址和模型 |
| `--output-dir`、`--output-name` | 复制四种导出文件到指定目录，并可指定共同文件名 |
| `--json` | 输出最终 JSON 任务摘要，便于脚本调用 |

CLI 不自动读取 macOS 钥匙串。启用 AI 时可通过 `TRANSCRIPTOR_DEEPSEEK_API_KEY` 环境变量提供 Key，也支持 `--deepseek-api-key` 参数；未配置时保留本地转写结果。CLI 目前不提供字幕去水词、AI 分行或译文字幕导出选项，需要这些功能时使用原生 App。

## YouTube 下载与排查

后端使用 `yt-dlp` 获取最佳音频流，再交给本地 Whisper 转写，**不会下载或使用 YouTube 自带字幕**。支持普通视频、短链接、Shorts 和直播回放等单视频地址；纯播放列表、频道和主页链接不受支持。含播放列表参数的视频链接只处理该视频。

- 播放器验证失败：安装 Node.js 或 Deno；必要时更新当前虚拟环境中的下载器：`uv pip install --python .venv/bin/python -U 'yt-dlp[default]'`。
- 需要登录验证：将 `TRANSCRIPTOR_YTDLP_COOKIES` 设置为导出的 cookies 文件路径。
- 需要代理：设置 `TRANSCRIPTOR_YTDLP_PROXY`，也支持 `HTTPS_PROXY` 等标准代理变量。

Finder 启动的 App 通常不会继承终端变量。需要传入上述配置时，可在设置环境变量的同一终端运行 `./Transcriptor.app/Contents/MacOS/Transcriptor`；也可用 `launchctl setenv` 设置后重新打开 App。

## 环境变量

以下命令和配置中的相对路径均以仓库根目录为起点。

以下变量主要用于 CLI 和手动启动的后端；原生 App 的工作流默认选项及 AI 配置以 App 设置为准，其自动启动的后端固定使用仓库下的 `data/` 和 `models/`。

| 变量 | 用途 / 默认值 |
| --- | --- |
| `TRANSCRIPTOR_DATA_DIR`、`TRANSCRIPTOR_MODELS_DIR` | 数据、语音模型目录，默认仓库内的 `data/`、`models/` |
| `TRANSCRIPTOR_DEEPSEEK_API_KEY` | AI API Key；CLI 也支持 `DEEPSEEK_API_KEY` |
| `TRANSCRIPTOR_DEEPSEEK_BASE_URL`、`TRANSCRIPTOR_DEEPSEEK_MODEL` | 默认 `https://api.deepseek.com`、`deepseek-flash` |
| `TRANSCRIPTOR_AI_CORRECTION`、`TRANSCRIPTOR_CHAPTERS`、`TRANSCRIPTOR_GLOSSARY` | `1` / `0`，默认依次为 `1`、`1`、`0` |
| `TRANSCRIPTOR_LLM_BASE_URL`、`TRANSCRIPTOR_LLM_MODEL` | 本地 AI 分章地址和模型，默认地址 `http://127.0.0.1:1234/v1` |
| `TRANSCRIPTOR_YTDLP_PROXY`、`TRANSCRIPTOR_YTDLP_COOKIES` | YouTube 下载代理与 cookies 文件 |
| `PORT` | `run.sh` 使用的后端端口，默认 `8765`；原生 App 使用固定端口 `8765` |

## 更新与启动排查

更新代码后，退出 App，在仓库根目录重新构建并打开：

```bash
./macapp/build_app.sh
open Transcriptor.app
```

若 Python 依赖发生变化，先重新运行 `./scripts/setup.sh` 安装依赖。

- 找不到运行环境或模型：确认已经完成安装和模型下载，并将 App 保留在仓库目录中。
- 本地服务启动失败：检查 `data/macapp-backend.log`，并确认没有旧版本后端占用端口 `8765`。
- 重建后再次询问钥匙串授权：与 App 签名有关，详见[运行与构建](DEVELOPMENT.md#运行与构建)。
