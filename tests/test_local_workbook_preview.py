import unittest
from pathlib import Path

from utils.local_workbook_link import should_publish_snapshot


class LocalWorkbookPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app_source = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
        cls.launcher_source = (Path(__file__).resolve().parents[1] / "Start-Dashboard.cmd").read_text(encoding="utf-8")

    def test_ready_card_has_no_removed_local_preview_button(self):
        removed_label = "Preview " + "local " + "workbook"
        removed_key = "preview" + "_local_" + "workbook"
        self.assertNotIn(removed_label, self.app_source)
        self.assertNotIn(f'key="{removed_key}"', self.app_source)

    def test_ready_card_replacement_does_not_rerender_after_refresh(self):
        start = self.app_source.index("# Keep upload state immediately visible above the worksheet selector.")
        end = self.app_source.index("if load_error:", start)
        replacement_block = self.app_source[start:end]
        self.assertIn("and not upload_panel_started_ready", replacement_block)
        self.assertNotIn("or refresh_clicked", replacement_block)

    def test_local_file_controls_require_explicit_testing_mode(self):
        self.assertIn("LOCAL_WORKBOOK_TEST_MODE = ENABLE_LOCAL_WORKBOOK_DEMO", self.app_source)
        self.assertIn("if LOCAL_WORKBOOK_TEST_MODE:", self.app_source)
        self.assertNotIn("if ENABLE_LOCAL_WORKBOOK_DEMO:", self.app_source)

    def test_normal_mode_clears_stale_local_link_before_restore(self):
        self.assertIn(
            'if not LOCAL_WORKBOOK_TEST_MODE and st.session_state.get("active_workbook_source_type") == "local_link":',
            self.app_source,
        )
        self.assertIn('"active_workbook_report"', self.app_source)

    def test_launcher_defaults_local_file_testing_off(self):
        self.assertIn('BAKO_LOCAL_WORKBOOK_TEST_MODE=false', self.launcher_source)

    def test_admin_workbook_control_is_not_rendered_in_sidebar(self):
        self.assertNotIn("in_sidebar", self.app_source)
        self.assertNotIn("st.sidebar.expander(\"Admin Workbook Control\"", self.app_source)
        settings_block = self.app_source[self.app_source.index('if active_page == "Settings":'):]
        self.assertIn("render_admin_workbook_control(firebase_employee)", settings_block)

    def test_group6_thank_you_dialog_is_post_auth_and_session_scoped(self):
        self.assertIn('@st.dialog(', self.app_source)
        self.assertIn('"A Special Thank You to Country Sweet Produce!"', self.app_source)
        self.assertIn('key="group6_thank_you_continue"', self.app_source)
        self.assertIn('GROUP6_THANK_YOU_SEEN_UID_KEY', self.app_source)
        self.assertIn('_maybe_show_group6_thank_you(firebase_employee, workbook_report)', self.app_source)
        self.assertIn('if not FIREBASE_AUTH_CONFIG.enabled or employee is None or workbook_report is None:', self.app_source)

    def test_group6_thank_you_dismissal_marks_seen(self):
        self.assertIn('on_dismiss=_mark_group6_thank_you_seen', self.app_source)
        self.assertIn('_mark_group6_thank_you_seen()\n        st.rerun()', self.app_source)

    def test_local_link_is_never_published(self):
        self.assertFalse(
            should_publish_snapshot(
                snapshots_enabled=True,
                source_type="local_link",
            )
        )

    def test_local_link_remains_preview_when_publish_requested(self):
        self.assertFalse(
            should_publish_snapshot(
                snapshots_enabled=True,
                source_type="local_link",
                publish_requested=True,
            )
        )

    def test_upload_can_publish_when_enabled(self):
        self.assertTrue(
            should_publish_snapshot(
                snapshots_enabled=True,
                source_type="upload",
            )
        )

    def test_no_source_publish_when_snapshots_disabled(self):
        self.assertFalse(
            should_publish_snapshot(
                snapshots_enabled=False,
                source_type="upload",
            )
        )

    def test_explicit_publish_opt_out_blocks_upload(self):
        self.assertFalse(
            should_publish_snapshot(
                snapshots_enabled=True,
                source_type="upload",
                publish_requested=False,
            )
        )


if __name__ == "__main__":
    unittest.main()
