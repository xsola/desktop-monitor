from pathlib import PureWindowsPath

APP_NAMES = {
    "chrome": "Chrome",
    "google chrome": "Chrome",
    "msedge": "Edge",
    "microsoft edge": "Edge",
    "firefox": "Firefox",
    "mozilla firefox": "Firefox",
    "brave": "Brave",
    "vivaldi": "Vivaldi",
    "opera": "Opera",
    "code": "VS Code",
    "code - insiders": "VS Code Insiders",
    "visual studio code": "VS Code",
    "visual studio code - insiders": "VS Code Insiders",
    "devenv": "Visual Studio",
    "microsoft visual studio": "Visual Studio",
    "chatgpt": "ChatGPT",
    "qq": "QQ",
    "wechat": "微信",
    "weixin": "微信",
    "微信": "微信",
    "notepad": "记事本",
    "记事本": "记事本",
    "explorer": "文件资源管理器",
    "文件资源管理器": "文件资源管理器",
    "winword": "Word",
    "microsoft word": "Word",
    "excel": "Excel",
    "microsoft excel": "Excel",
    "powerpnt": "PowerPoint",
    "microsoft powerpoint": "PowerPoint",
    "windowsterminal": "Windows Terminal",
    "windows terminal": "Windows Terminal",
    "powershell": "PowerShell",
    "pwsh": "PowerShell",
    "shell_traywnd": "Windows 桌面",
    "shell_secondarytraywnd": "Windows 桌面",
    "xamlexplorerhostislandwindow": "Windows 桌面",
    "新通知": "Windows 通知",
}
SYSTEM_SURFACES = {"Windows 桌面", "Windows 通知"}
HOST_PROCESSES = {"applicationframehost", "runtimebroker", "shellexperiencehost"}
TITLE_SEPARATORS = (" - ", " — ", " – ", " | ")


def application_identity(title: str, executable: str = "", window_class: str = ""):
    title = " ".join(title.split())
    surface = APP_NAMES.get(window_class.casefold())
    if surface in SYSTEM_SURFACES:
        return surface, None
    process = PureWindowsPath(executable).stem if executable else ""
    app = (
        APP_NAMES.get(process.casefold(), process)
        if process.casefold() not in HOST_PROCESSES
        else ""
    )
    direct = APP_NAMES.get(title.casefold())
    if direct in SYSTEM_SURFACES:
        return direct, None
    if direct and (not app or direct == app):
        return direct, None
    for separator in TITLE_SEPARATORS:
        head, found, tail = title.rpartition(separator)
        name = APP_NAMES.get(tail.casefold()) if found else None
        if name and (not app or name == app):
            return name, head[:200] or None
    if app:
        return app[:200], title[:200] or None
    if title and len(title) <= 40 and not any(sep in title for sep in TITLE_SEPARATORS):
        return title, None
    return "未识别应用", title[:200] or None
