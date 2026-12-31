"""控制台页面接上 Ant Design 交互反馈，且没有改动飞书或环境文件。"""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


class FeedbackSurfaceTests(unittest.TestCase):
    def test_pages_include_feedback_assets(self):
        for name in ("templates/index.html", "templates/timeout.html"):
            html = read(name)
            if "_range_assets.html" in html:
                html += read("templates/_range_assets.html")
            self.assertIn("css/antd-feedback.css", html)
            self.assertIn("js/antd-feedback.js", html)

    def test_export_links_opt_in(self):
        index = read("templates/index.html")
        self.assertEqual(index.count("data-antd-export"), 5)
        timeout = read("templates/timeout.html")
        self.assertIn('id="export-link" data-antd-export', timeout)
        self.assertNotIn('id="import-progress"', timeout)
        self.assertNotIn('source-alert', timeout)
        self.assertIn('id="timeout-results"', timeout)
        self.assertIn('data-loading-text="查询中"', timeout)
        self.assertNotIn('excel-file', timeout)

    def test_feedback_css_uses_antd_patterns(self):
        css = read("static/css/antd-feedback.css")
        for token in (
            ".ant-btn-loading",
            ".ant-spin-dot",
            ".ant-progress",
            ".ant-message",
            ".ant-notification",
            "var(--ant-primary)",
            "var(--gradient-button-primary-default)",
        ):
            self.assertIn(token, css)
        ds = read("ds/antd-lite.css")
        self.assertIn("--color-blue-400: #3392ff", ds)
        self.assertIn("--ant-primary: var(--color-accent-600)", ds)
        self.assertNotIn("antd.min.css", css)

    def test_feedback_script_api(self):
        js = read("static/js/antd-feedback.js")
        for name in ("message", "notification", "setButtonLoading", "setSpin", "upload"):
            self.assertIn(name, js)
        timeout = read("static/js/timeout.js")
        self.assertIn("AntdFeedback.message", timeout)
        self.assertNotIn("AntdFeedback.upload", timeout)
        admin = read("static/js/admin-rules.js")
        self.assertIn("FB.notification", admin)
        self.assertIn("FB.setButtonLoading", admin)
        self.assertIn("ant-progress-status-active", admin)
        self.assertNotIn("feishu", timeout.lower())

    def test_no_login_page_invented(self):
        names = [p.name for p in (ROOT / "templates").glob("*.html")]
        self.assertFalse([n for n in names if "login" in n])

    def test_templates_and_frontend_js_have_no_internal_engineering_copy(self):
        forbidden = (
            "LLM复核",
            "LLM 复核",
            "LLM剔除",
            "DeepSeek",
            "SCRM",
            "群 ID：",
            "<th>群 ID</th>",
            "对不上消息正文",
            "未缓存消息",
            "timeout.db",
            "DEEPSEEK_API_KEY",
            "▼",
            "▾",
            "›",
            "‹",
            "«",
            "»",
            "→",
        )
        for path in sorted((ROOT / "templates").glob("*.html")):
            text = path.read_text(encoding="utf-8")
            for token in forbidden:
                self.assertNotIn(token, text, f"{path.name} leaked {token!r}")
        for path in sorted((ROOT / "static" / "js").glob("*.js")):
            if path.name == "chart.umd.min.js":
                continue
            text = path.read_text(encoding="utf-8")
            for token in ("DeepSeek", "SCRM", "未缓存", "LLM复核已自动", "▼", "▾", "«", "»", "‹", "›"):
                self.assertNotIn(token, text, f"{path.name} leaked {token!r}")


    def test_stage2_rename_no_manual_refresh_and_floating_feedback(self):
        """全局更名猛士售后智能管理、零手动刷新/全部重算 UI 按钮、接入 MheroFeedback 浮层提示。"""
        self.assertIn("猛士售后智能管理", read("README.md"))
        self.assertNotIn("猛士服务运营", read("README.md"))
        footer = read("templates/_footer.html")
        self.assertIn("猛士售后智能管理", footer)
        self.assertNotIn("猛士服务运营", footer)
        self.assertIn("ds_feedback()", footer)

        rules_html = read("templates/admin_rules.html")
        self.assertNotIn('id="btn-recompute"', rules_html)
        self.assertNotIn("全部重算", rules_html)
        rules_js = read("static/js/admin-rules.js")
        self.assertNotIn("btn-recompute", rules_js)
        self.assertNotIn("手动刷新", rules_js)
        self.assertNotIn("全部重算", rules_js)

        ga_html = read("templates/group_assignments.html")
        self.assertNotIn("完成并刷新", ga_html)
        self.assertIn("ant-alert-toast-auto", ga_html)
        self.assertIn("MheroFeedback.toast", read("static/js/antd-feedback.js"))
        self.assertIn("MheroFeedback.toast", read("static/js/groups.js"))
        self.assertIn("MheroFeedback.toast", read("static/js/groups-list.js"))
        self.assertNotIn("手动刷新", read("static/js/score.js"))

        for path in sorted((ROOT / "templates").glob("*.html")):
            html = path.read_text(encoding="utf-8")
            self.assertNotIn("猛士服务运营", html, path.name)
            for forbidden_btn in ("全部重算", "手动同步", "立即同步", "手动刷新"):
                self.assertNotIn(forbidden_btn, html, f"{path.name} still contains {forbidden_btn}")


if __name__ == "__main__":
    unittest.main()
