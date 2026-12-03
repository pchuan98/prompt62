# Prompt62 for Codex

为 Codex 加载主提示词，并在提交消息、启动子代理和等待结果时补充提醒。

## 安装

需要支持 `codex plugin add` 的 Codex CLI 和 Python 3.10+。Windows 使用 `python`，macOS 和 Linux 使用 `python3`。

```sh
codex plugin marketplace add pchuan98/prompt62
codex plugin add prompt62@pchuan98
```

打开 Codex，在 `/hooks` 中信任本插件的 Hook，再新开会话。

## 本地试用

在仓库根目录运行 `codex plugin marketplace add .`，然后执行上面的第二条安装命令。

## 卸载

```sh
codex plugin remove prompt62@pchuan98
```

- 本项目 fork 自 [NB-Corp/gpt-with-taste](https://github.com/NB-Corp/gpt-with-taste)
