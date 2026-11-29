# 🚀 三分钟跑起来

> 完整文档看 [README.md](README.md)，日常使用看 [使用说明.md](使用说明.md)。

## 1. 准备

- Windows + [Node.js](https://nodejs.org/)
- 一个 LLM API Key（默认走智谱 GLM，也可以换）

## 2. 安装

```bash
npm install
```

## 3. 填 Key

在项目根目录新建 `secrets.json`（不要提交到 git）：

```json
{ "zhipu": "你的 API Key" }
```

## 4. 启动

```bash
npm start
```

或双击 `start_neuro.bat`。

## 第一次启动会下载大脑数据

Neuro 的"大脑"基于果蝇全脑连接组（~16 万神经元），第一次启动自动下载
约 **260 MB** 到 `~/fly-data`，一次性，之后不再下载。启动时会自动做
sha256 完整性校验；如果下载中断，删掉 `~/fly-data` 目录重启即可。

## 常见问题

- **窗口空白 / 连不上**：先看终端里 bridge（6007）和 backend 的报错
- **下载中断**：删除 `~/fly-data`，重新 `npm start`
- **改配置**：`config.json`（人格、记忆、性能参数都有中文注释）
