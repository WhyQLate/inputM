"""场景感知模块 — 检测当前前台应用并为 LLM 提供场景上下文。

通过 Windows API 获取前台窗口标题（GetForegroundWindow + GetWindowText），
将应用名称作为场景上下文传给 LLM，让补正更贴合当前应用场景。

示例：
    - 在 IDE 中：补正更技术化（保留代码片段、技术术语）
    - 在微信中：补正更口语化、亲切
    - 在浏览器中：可识别 URL 上下文（如正在看 B 站）

跨平台兼容：
    - Windows: 使用 ctypes 调用 user32 API（首选）
    - 其他平台: 返回空上下文（不报错，降级为无场景感知）

依赖: 无（仅使用标准库 ctypes）
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class SceneContext:
    """场景上下文数据。

    Attributes:
        app_name: 应用名称（如 "Code.exe"、"WeChat.exe"、"chrome.exe"）。
        window_title: 窗口标题（如 "main.py - inputM - Code"）。
        category: 场景类别（ide/chat/browser/office/terminal/unknown）。
        hint: 给 LLM 的场景提示文本。
    """
    app_name: str = ""
    window_title: str = ""
    category: str = "unknown"
    hint: str = ""

    def is_empty(self) -> bool:
        return not self.app_name and not self.window_title


# 应用名 → 场景类别 的映射规则
# 按 app_name 小写包含匹配
_APP_CATEGORY_RULES: list[tuple[str, str, str]] = [
    # (关键词, 类别, 场景提示)
    ("code.exe", "ide", "用户正在使用 VS Code 编辑器，倾向保留代码片段、技术术语和英文专有名词"),
    ("idea.exe", "ide", "用户正在使用 IntelliJ IDEA，倾向保留代码片段和技术术语"),
    ("pycharm.exe", "ide", "用户正在使用 PyCharm，倾向保留代码片段和 Python 技术术语"),
    ("devenv.exe", "ide", "用户正在使用 Visual Studio，倾向保留代码片段和技术术语"),
    ("sublime_text.exe", "ide", "用户正在使用 Sublime Text 编辑器，倾向保留代码片段"),
    ("atom.exe", "ide", "用户正在使用 Atom 编辑器，倾向保留代码片段"),

    ("wechat.exe", "chat", "用户正在使用微信，补正应口语化、亲切，可适当加表情符号"),
    ("qq.exe", "chat", "用户正在使用 QQ，补正应口语化、亲切"),
    ("telegram.exe", "chat", "用户正在使用 Telegram，补正应口语化"),
    ("dingtalk.exe", "chat", "用户正在使用钉钉，补正应适度正式但不失亲切"),

    ("chrome.exe", "browser", "用户正在使用 Chrome 浏览器"),
    ("firefox.exe", "browser", "用户正在使用 Firefox 浏览器"),
    ("msedge.exe", "browser", "用户正在使用 Edge 浏览器"),

    ("winword.exe", "office", "用户正在使用 Word，补正应正式、符合文档写作风格"),
    ("excel.exe", "office", "用户正在使用 Excel，补正应简洁、表格友好"),
    ("powerpnt.exe", "office", "用户正在使用 PowerPoint，补正应适合演示文稿风格"),
    ("wps.exe", "office", "用户正在使用 WPS，补正应正式、符合文档写作风格"),
    ("et.exe", "office", "用户正在使用 WPS 表格"),
    ("wpp.exe", "office", "用户正在使用 WPS 演示"),

    ("windowspowershell.exe", "terminal", "用户正在使用 PowerShell，可保留命令行格式"),
    ("powershell.exe", "terminal", "用户正在使用 PowerShell，可保留命令行格式"),
    ("cmd.exe", "terminal", "用户正在使用 CMD，可保留命令行格式"),
    ("windowsterminal.exe", "terminal", "用户正在使用 Windows Terminal，可保留命令行格式"),
    ("conhost.exe", "terminal", "用户正在使用控制台，可保留命令行格式"),

    ("outlook.exe", "email", "用户正在使用 Outlook，补正应适合邮件写作，正式且礼貌"),
    ("foxmail.exe", "email", "用户正在使用 Foxmail，补正应适合邮件写作"),

    ("notion.exe", "notes", "用户正在使用 Notion，补正适合笔记风格"),
    ("obsidian.exe", "notes", "用户正在使用 Obsidian，补正适合笔记风格"),
    ("typora.exe", "notes", "用户正在使用 Typora，补正适合 Markdown 写作"),
]


def _get_foreground_window_windows() -> tuple[str, str]:
    """通过 Windows API 获取前台窗口的进程名和标题。

    Returns:
        (app_name, window_title)。失败时返回 ("", "")。
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ("", "")

        # 获取窗口标题
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        window_title = buf.value or ""

        # 获取进程名
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        app_name = _get_process_name(pid.value) or ""

        return (app_name, window_title)
    except Exception as e:
        logger.debug("获取前台窗口失败: %s", e)
        return ("", "")


def _get_process_name(pid: int) -> str:
    """通过进程 ID 获取进程名（.exe 文件名）。

    使用 PROCESS_QUERY_LIMITED_INFORMATION 权限，无需管理员权限。
    """
    try:
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi

        h_process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h_process:
            return ""

        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            if psapi.GetModuleFileNameExW(h_process, None, buf, ctypes.byref(size)):
                # 仅返回文件名部分
                full_path = buf.value
                return full_path.rsplit("\\", 1)[-1]
        finally:
            kernel32.CloseHandle(h_process)
    except Exception as e:
        logger.debug("获取进程名失败: %s", e)
    return ""


def _categorize(app_name: str) -> tuple[str, str]:
    """根据应用名匹配场景类别和提示。

    Returns:
        (category, hint)。未匹配时返回 ("unknown", "")。
    """
    app_lower = app_name.lower()
    for keyword, category, hint in _APP_CATEGORY_RULES:
        if keyword in app_lower:
            return (category, hint)
    return ("unknown", "")


# 平台分发
def _get_foreground_window() -> tuple[str, str]:
    """获取前台窗口信息（跨平台）。

    Windows 上使用 user32 API；其他平台返回空。
    """
    import sys
    if sys.platform == "win32":
        return _get_foreground_window_windows()
    # macOS / Linux 暂未实现，降级为空
    return ("", "")


def get_scene_context() -> SceneContext:
    """获取当前场景上下文。

    不会抛出异常，失败时返回空的 SceneContext。

    Returns:
        SceneContext 对象，包含 app_name/window_title/category/hint。
    """
    try:
        app_name, window_title = _get_foreground_window()
        if not app_name and not window_title:
            return SceneContext()
        category, hint = _categorize(app_name)
        return SceneContext(
            app_name=app_name,
            window_title=window_title,
            category=category,
            hint=hint,
        )
    except Exception as e:
        logger.debug("场景感知失败: %s", e)
        return SceneContext()


def build_scene_hint_for_llm(ctx: SceneContext | None = None) -> str:
    """构建可拼接到 LLM prompt 的场景提示文本。

    Args:
        ctx: 场景上下文，None 时实时获取。

    Returns:
        场景提示文本。无场景时返回空字符串。
    """
    if ctx is None:
        ctx = get_scene_context()
    if ctx.is_empty() or not ctx.hint:
        return ""

    # 窗口标题中可能含敏感信息（路径、用户名），先 redact 再截断
    title_preview = redact_window_title(ctx.window_title)[:60] if ctx.window_title else ""
    parts = [f"【场景感知】应用: {ctx.app_name}"]
    if title_preview:
        parts.append(f"窗口: {title_preview}")
    parts.append(ctx.hint)
    return "（" + " | ".join(parts) + "）"


# 敏感信息过滤：窗口标题可能含用户名、文件路径等
_SENSITIVE_PATTERNS = [
    re.compile(r"[A-Za-z]:\\[^\s]*"),  # Windows 路径
    re.compile(r"/home/[^\s]+"),        # Linux 路径
    re.compile(r"/Users/[^\s]+"),       # macOS 路径
]


def redact_window_title(title: str) -> str:
    """过滤窗口标题中的敏感信息（路径、用户名等）。

    Args:
        title: 原始窗口标题。

    Returns:
        过滤后的标题。路径替换为 [PATH]，用户名替换为 [USER]。
    """
    if not title:
        return ""
    redacted = title
    for pattern in _SENSITIVE_PATTERNS:
        redacted = pattern.sub("[PATH]", redacted)
    # 替换常见用户名模式（re.sub 替换串中 \\ 表示字面反斜杠）
    redacted = re.sub(r"\\Users\\[^\\]+", r"\\Users\\[USER]", redacted)
    return redacted
