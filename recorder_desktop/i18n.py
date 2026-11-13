"""界面多语言：US English / 简体中文 / 日本語。

不依赖 Qt Linguist 的 .ts/.qm 构建链（本项目界面字符串用代码内字典维护，
便于 CI 校验三种语言 key 完整）。标准对话框按钮由 app.py 加载 Qt 自带 qtbase 翻译。
"""

from __future__ import annotations

LANGUAGES = ("zh_CN", "en_US", "ja_JP")
LANGUAGE_LABELS = {"zh_CN": "简体中文", "en_US": "English (US)", "ja_JP": "日本語"}
DEFAULT_LANGUAGE = "zh_CN"

_current = DEFAULT_LANGUAGE

T: dict[str, dict[str, str]] = {
    "zh_CN": {
        "window_title": "录音卡桌面助手",
        "tab_auto": "自动导入",
        "tab_settings": "设置",
        "tab_log": "日志",
        "btn_scan_now": "立即扫描",
        "btn_open_archive": "打开档案目录",
        "chk_auto_delete": "转写成功后删除卡内文件（谨慎）",
        "chk_dry_run": "干跑（只识别不动作）",
        "label_detecting": "检测中…",
        "hint_auto": "插入录音卡（数据线，USB 大容量存储）后自动发现 record 目录；复制→校验→本地转写（同名 .txt）。默认保留卡内文件，勾选后才会在转写成功后删除。",
        "col_file": "文件",
        "col_size": "大小",
        "col_duration": "时长",
        "col_status": "状态",
        "col_message": "说明",
        "col_preview": "文本预览",
        "set_archive": "档案目录（音频 + .txt）",
        "set_model": "本地模型缓存目录",
        "set_language": "界面语言",
        "set_poll": "轮询间隔（秒）",
        "btn_browse": "浏览…",
        "btn_save": "保存设置",
        "saved": "设置已保存（轮询间隔/语言在下次启动生效）",
        "save_failed": "保存失败",
        "btn_clear": "清空显示",
        "btn_open_log": "打开日志文件",
        "status_detected": "已检测",
        "status_copied": "已复制",
        "status_transcribed": "已转写",
        "status_deleted": "已删卡",
        "status_failed": "失败",
        "status_dry_run": "干跑",
        "status_skipped": "已跳过",
        "msg_detected": "检测到文件",
        "msg_dry_run": "干跑：只识别，不复制/不转写/不删除",
        "msg_copied": "复制并校验通过",
        "msg_transcribed_keep": "转写完成，保留卡内文件",
        "msg_deleted": "转写完成，已删除卡内文件",
        "msg_copy_failed": "复制/校验失败：{detail}",
        "msg_transcribe_failed": "本地转写不可用：{detail}",
        "msg_delete_failed": "转写完成，但删除失败：{detail}",
        "msg_skipped": "已转写，跳过",
        "msg_duplicate": "同名同内容已存在，跳过复制",
        "confirm_delete_title": "确认启用自动删除",
        "confirm_delete_body": "启用后：仅在音频复制并校验成功、且本地转写成功（文本非空）后，才删除卡内对应文件。\n建议先用干跑模式验证。是否启用？",
        "tray_show": "显示主窗口",
        "tray_quit": "退出",
        "tray_tooltip": "录音卡桌面助手",
        "sb_starting": "启动中…",
        "sb_updated": "最近更新：{name} → {status}",
        "sb_scan_requested": "已请求后台扫描（下一轮轮询处理）",
        "sb_no_card": "未检测到录音卡（USB 大容量存储）",
        "sb_card": "已连接：{detail}",
        "worker_started": "后台线程启动，轮询间隔 {seconds}s",
        "worker_round": "本轮处理 {count} 个文件",
        "worker_error": "流水线异常：{detail}",
        "error_wrong_locale": "不支持的语言",
    },
    "en_US": {
        "window_title": "Recorder Card Desktop",
        "tab_auto": "Auto Import",
        "tab_settings": "Settings",
        "tab_log": "Logs",
        "btn_scan_now": "Scan now",
        "btn_open_archive": "Open archive folder",
        "chk_auto_delete": "Delete card files after transcription (careful)",
        "chk_dry_run": "Dry run (detect only)",
        "label_detecting": "Detecting…",
        "hint_auto": "Plug in the recorder card via USB mass storage; the record folder is found automatically, then copy → verify → local transcription (same-name .txt). Card files are kept by default; deletion happens only when enabled and transcription succeeded.",
        "col_file": "File",
        "col_size": "Size",
        "col_duration": "Duration",
        "col_status": "Status",
        "col_message": "Detail",
        "col_preview": "Transcript preview",
        "set_archive": "Archive folder (audio + .txt)",
        "set_model": "Local model cache folder",
        "set_language": "UI language",
        "set_poll": "Poll interval (seconds)",
        "btn_browse": "Browse…",
        "btn_save": "Save settings",
        "saved": "Settings saved (poll interval/language take effect on restart)",
        "save_failed": "Save failed",
        "btn_clear": "Clear view",
        "btn_open_log": "Open log file",
        "status_detected": "Detected",
        "status_copied": "Copied",
        "status_transcribed": "Transcribed",
        "status_deleted": "Deleted from card",
        "status_failed": "Failed",
        "status_dry_run": "Dry run",
        "status_skipped": "Skipped",
        "msg_detected": "File detected",
        "msg_dry_run": "Dry run: detect only; no copy/transcribe/delete",
        "msg_copied": "Copied and verified",
        "msg_transcribed_keep": "Transcribed; card file kept",
        "msg_deleted": "Transcribed; card file deleted",
        "msg_copy_failed": "Copy/verify failed: {detail}",
        "msg_transcribe_failed": "Local transcription unavailable: {detail}",
        "msg_delete_failed": "Transcribed but delete failed: {detail}",
        "msg_skipped": "Already transcribed; skipped",
        "msg_duplicate": "Same name and content already archived; copy skipped",
        "confirm_delete_title": "Enable auto-delete?",
        "confirm_delete_body": "When enabled, a card file is deleted only after it was copied, verified, and transcribed with a non-empty text.\nTry dry run first. Enable now?",
        "tray_show": "Show main window",
        "tray_quit": "Quit",
        "tray_tooltip": "Recorder Card Desktop",
        "sb_starting": "Starting…",
        "sb_updated": "Latest: {name} → {status}",
        "sb_scan_requested": "Background scan requested (handled in the next poll)",
        "sb_no_card": "No recorder card found (USB mass storage)",
        "sb_card": "Connected: {detail}",
        "worker_started": "Worker started, poll interval {seconds}s",
        "worker_round": "Processed {count} file(s) this round",
        "worker_error": "Pipeline error: {detail}",
        "error_wrong_locale": "Unsupported language",
    },
    "ja_JP": {
        "window_title": "レコーダーカード デスクトップ",
        "tab_auto": "自動インポート",
        "tab_settings": "設定",
        "tab_log": "ログ",
        "btn_scan_now": "今すぐスキャン",
        "btn_open_archive": "保存先を開く",
        "chk_auto_delete": "文字起こし成功後にカード内ファイルを削除（注意）",
        "chk_dry_run": "ドライラン（検出のみ）",
        "label_detecting": "検出中…",
        "hint_auto": "USB 大容量ストレージとして接続すると record フォルダを自動検出し、コピー → 検証 → ローカル文字起こし（同名 .txt）を行います。カード内ファイルは既定で保持し、有効化して文字起こし成功時のみ削除します。",
        "col_file": "ファイル",
        "col_size": "サイズ",
        "col_duration": "長さ",
        "col_status": "状態",
        "col_message": "内容",
        "col_preview": "テキスト抜粋",
        "set_archive": "保存先フォルダ（音声 + .txt）",
        "set_model": "ローカルモデルのキャッシュ",
        "set_language": "表示言語",
        "set_poll": "ポーリング間隔（秒）",
        "btn_browse": "参照…",
        "btn_save": "設定を保存",
        "saved": "設定を保存しました（ポーリング間隔/言語は次回起動時に反映）",
        "save_failed": "保存に失敗しました",
        "btn_clear": "表示をクリア",
        "btn_open_log": "ログファイルを開く",
        "status_detected": "検出済み",
        "status_copied": "コピー済み",
        "status_transcribed": "文字起こし済み",
        "status_deleted": "カードから削除済み",
        "status_failed": "失敗",
        "status_dry_run": "ドライラン",
        "status_skipped": "スキップ",
        "msg_detected": "ファイルを検出しました",
        "msg_dry_run": "ドライラン：検出のみ（コピー/文字起こし/削除なし）",
        "msg_copied": "コピーと検証が完了しました",
        "msg_transcribed_keep": "文字起こし完了（カード内ファイルは保持）",
        "msg_deleted": "文字起こし完了（カード内ファイルを削除）",
        "msg_copy_failed": "コピー/検証に失敗：{detail}",
        "msg_transcribe_failed": "ローカル文字起こしを利用できません：{detail}",
        "msg_delete_failed": "文字起こし完了、ただし削除に失敗：{detail}",
        "msg_skipped": "文字起こし済みのためスキップ",
        "msg_duplicate": "同名同内容が既にあるためコピーをスキップ",
        "confirm_delete_title": "自動削除を有効にしますか？",
        "confirm_delete_body": "有効にすると、コピーと検証が成功し、文字起こしが成功（本文が空でない）した場合のみカード内ファイルを削除します。\nまずドライランでの確認をおすすめします。有効にしますか？",
        "tray_show": "メインウィンドウを表示",
        "tray_quit": "終了",
        "tray_tooltip": "レコーダーカード デスクトップ",
        "sb_starting": "起動中…",
        "sb_updated": "最新：{name} → {status}",
        "sb_scan_requested": "バックグラウンドスキャンを要求しました（次回ポーリングで処理）",
        "sb_no_card": "レコーダーカードが見つかりません（USB 大容量ストレージ）",
        "sb_card": "接続中：{detail}",
        "worker_started": "ワーカー開始、ポーリング間隔 {seconds} 秒",
        "worker_round": "今回 {count} 件を処理しました",
        "worker_error": "パイプライン例外：{detail}",
        "error_wrong_locale": "未対応の言語です",
    },
}

_PLACEHOLDER_RE = __import__("re").compile(r"\{(\w+)\}")


def set_language(lang: str) -> None:
    global _current
    if lang not in LANGUAGES:
        raise ValueError(f"unsupported language: {lang}")
    _current = lang


def current_language() -> str:
    return _current


def language_labels() -> list[tuple[str, str]]:
    return [(code, LANGUAGE_LABELS[code]) for code in LANGUAGES]


def tr(key: str, **kwargs) -> str:
    text = T[_current].get(key) or T[DEFAULT_LANGUAGE].get(key) or key
    if kwargs:
        try:
            return text.format(**kwargs)
        except (KeyError, IndexError):
            return text
    return text
