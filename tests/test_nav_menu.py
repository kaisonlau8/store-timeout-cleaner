"""共享主导航：DS 结构（.menu/.mi/.on），移动端由 cards.js 自动汉堡 + 统一抽屉承接。"""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGES = (
    "templates/index.html",
    "templates/timeout.html",
    "templates/groups.html",
    "templates/score.html",
    "templates/score_detail.html",
    "templates/coverage_store.html",
    "templates/group.html",
)


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


class NavMenuTests(unittest.TestCase):
    def test_pages_include_shared_nav(self):
        expected = {
            "templates/index.html": "coverage",
            "templates/timeout.html": "timeout",
            "templates/groups.html": "groups",
            "templates/score.html": "score",
            "templates/score_detail.html": "score",
            "templates/coverage_store.html": "coverage",
            "templates/group.html": "coverage",
        }
        for name in PAGES:
            html = read(name)
            self.assertIn("_nav.html", html)
            self.assertIn("nav_active = '%s'" % expected[name], html)
            self.assertNotIn('class="page-nav"', html)

    def test_partial_uses_ds_menu_hooks(self):
        html = read("templates/_nav.html")
        for href, label in (
            ('href="/"', "拉群覆盖"),
            ('href="/timeout"', "超时提醒"),
            ('href="/groups"', "群管理"),
            ('href="/group-assignments"', "客户群归属"),
            ('href="/score"', "超时评分"),
            ('href="/notifications"', "通知管理"),
            ('href="/admin/rules"', "统计规则"),
        ):
            self.assertIn(href, html)
            self.assertIn(label, html)
        self.assertNotIn(">规则管理<", html)
        # DS 结构：.menu + .mi，当前页 .on（桌面下划线 / 抽屉 #e6f4ff+#1677ff 都由 DS 提供）
        self.assertIn('class="menu"', html)
        self.assertIn('aria-label="主导航"', html)
        self.assertIn("{% if nav_active == 'coverage' %} on{% endif %}", html)
        # 页面不再自带第二只汉堡 / 遮罩 / 开合脚本（cards.js 统一处理，中文文案也在 DS）
        self.assertNotIn("nav-burger", html)
        self.assertNotIn("nav-mask", html)
        self.assertNotIn("<script>", html)

    def test_css_drops_legacy_nav_and_uses_single_breakpoint(self):
        css = read("static/css/style.css")
        # 旧的自定义汉堡/抽屉规则整体下线，交给 antd-lite.css 4.5/4.6
        for legacy in ("button.nav-burger", ".nav-mask", ".page-nav", ".nav-drawer-title",
                       "is-nav-open", "nav-scroll-lock", "cubic-bezier(0.7, 0.3, 0.1, 1)"):
            self.assertNotIn(legacy, css)
        # 唯一导航断点 860px：.cl-meta 隐藏与 DS 汉堡同断点
        self.assertIn("@media (max-width: 860px) { .cl-meta { display: none; } }", css)
        self.assertNotIn("max-width: 768px) { .cl-meta", css)

    def test_ds_assets_provide_drawer_contract(self):
        """抽屉契约来自设计系统副本：断点 / 曲线 / 宽度 / 遮罩。"""
        css = read("ds/antd-lite.css")
        js = read("ds/cards.js")
        self.assertIn("@media (max-width: 860px)", css)
        self.assertIn("cubic-bezier(.23, 1, .32, 1)", css)
        self.assertIn("min(300px, 82vw)", css)
        self.assertIn("rgba(0, 0, 0, .45)", css)
        self.assertIn("打开菜单", js)
        self.assertIn("关闭菜单", js)

    def test_topbar_sticky_and_userbar_docking_on_all_pages(self):
        """所有整页模板支持顶栏冻结与 userbar 服务端直注进 .ant-header > .in。"""
        from types import SimpleNamespace
        from mhero_auth import userbar

        ds_css = read("ds/antd-lite.css")
        self.assertIn(".ant-header, .topbar, body > .nav", ds_css)
        self.assertIn("position: sticky;", ds_css)
        self.assertIn(":where(input[type=\"checkbox\"], input[type=\"radio\"])", ds_css)

        sess = SimpleNamespace(display="测试用户", name="测试用户", role="admin", ga=True, via="session")
        cfg = SimpleNamespace(account_url="/account")
        bar = userbar.userbar_html(sess, cfg, mode="enforce", accounts_url="/accounts")
        self.assertIn('id="mhero-userbar"', bar)

        nav = read("templates/_nav.html")
        full_pages = sorted(p for p in (ROOT / "templates").glob("*.html") if not p.name.startswith("_"))
        self.assertGreaterEqual(len(full_pages), 11)
        for p in full_pages:
            raw = p.read_text(encoding="utf-8")
            html = raw.replace("{% include '_nav.html' %}", nav).replace('{% include "_nav.html" %}', nav)
            injected = userbar.inject(html, bar)
            h_start = injected.find('<header class="ant-header">')
            h_end = injected.find("</header>", h_start) if h_start != -1 else -1
            ub_pos = injected.find('id="mhero-userbar" class="ub-docked"')
            self.assertNotEqual(h_start, -1, f"{p.name} missing .ant-header")
            self.assertTrue(h_start < ub_pos < h_end, f"{p.name} userbar not docked inside .ant-header")

    def test_rules_vs_notifications_boundary_and_confirm_modals(self):
        """所有页面无解释性副标题、弹窗具备滚动锁与内部滚动链、停用与删除均有确认弹窗。"""
        for path in sorted((ROOT / "templates").glob("*.html")):
            html = path.read_text(encoding="utf-8")
            self.assertNotIn("ant-page-header-sub", html, f"{path.name} still has ant-page-header-sub")
        rules_html = read("templates/admin_rules.html")
        notif_html = read("templates/notifications.html")
        rules_js = read("static/js/admin-rules.js")
        rules_css = read("static/css/admin-rules.css")
        self.assertIn("<h1>统计判定规则</h1>", rules_html)
        self.assertIn('class="rule-form-body"', rules_html)
        self.assertIn('id="toggle-confirm"', rules_html)
        self.assertIn("openToggleConfirm", rules_js)
        self.assertIn("syncModalScrollLock", rules_js)
        self.assertIn("更新人：", rules_js)
        self.assertIn("overscroll-behavior:contain", rules_css)
        self.assertIn("html.rule-modal-lock,body.rule-modal-lock", rules_css)
        self.assertNotIn("data-ds-back", notif_html)
        self.assertNotIn("scope-guide", notif_html)

    def test_checkbox_and_radio_vertical_alignment(self):
        """页面所有可见复选框均走 flex 垂直居中，且不出现孤立无对齐复选框。"""
        groups_html = read("templates/groups.html")
        self.assertIn('<label class="ant-checkbox robot-checkbox"><input type="checkbox" id="robot-only"><span>仅已拉机器人群</span></label>', groups_html)
        rules_html = read("templates/admin_rules.html")
        self.assertEqual(rules_html.count('class="ant-checkbox rule-check"'), 2)
        rules_css = read("static/css/admin-rules.css")
        self.assertIn(".rule-check{display:inline-flex!important;flex-direction:row!important;align-items:center;", rules_css)
        self.assertIn(".rule-check input[type=checkbox]{width:16px;height:16px;margin:0;flex:none;vertical-align:middle;", rules_css)


if __name__ == "__main__":
    unittest.main()
