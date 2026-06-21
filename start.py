#!/usr/bin/env python
"""AI 输入法 Agent 启动脚本。

将本文件所在目录加入 sys.path，使 inputmethod 和 evomap 包可被导入。
"""
import os
import sys
from pathlib import Path

# 将 inputM 目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent))

# 设置 Hugging Face 镜像站（解决国内无法访问 huggingface.co 的问题）
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
# 解决 conda 环境中 OpenMP 运行时冲突（PyTorch + faster-whisper 同时加载 libiomp5md.dll）
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

from inputmethod.app import main

if __name__ == "__main__":
    main()
