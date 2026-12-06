import unittest

from utils.workbook_switcher import (
    ORIGINAL,
    UNKNOWN,
    UPDATED,
    available_counterpart,
    counterpart_version,
    identify_workbook,
)


class WorkbookSwitcherTests(unittest.TestCase):
    def test_identifies_supported_versions_from_saved_source_filename(self):
        original = identify_workbook("Packout Analysis - 2026 Crop Year.xlsx", "abc123")
        updated = identify_workbook("Updated - Master - Packout Analysis - 2026 Crop Year.xlsx", "def456")
        self.assertEqual(original.version, ORIGINAL)
        self.assertEqual(updated.version, UPDATED)
        self.assertEqual(original.display_name, "Original Packout Analysis")
        self.assertEqual(updated.display_name, "Updated Master Packout Analysis")
        self.assertEqual(updated.checksum, "def456")

    def test_unknown_filename_does_not_get_assigned_a_version(self):
        identity = identify_workbook("inventory.xlsx", "checksum")
        self.assertEqual(identity.version, UNKNOWN)
        self.assertEqual(identity.display_name, "inventory.xlsx")

    def test_counterpart_mapping_is_symmetric(self):
        self.assertEqual(counterpart_version(ORIGINAL), UPDATED)
        self.assertEqual(counterpart_version(UPDATED), ORIGINAL)
        self.assertEqual(counterpart_version(UNKNOWN), UNKNOWN)

    def test_only_the_opposite_version_is_a_switch_target(self):
        original = identify_workbook("Packout Analysis - 2026 Crop Year.xlsx")
        updated = identify_workbook("Updated - Master - Packout Analysis - 2026 Crop Year.xlsx")
        self.assertIs(
            available_counterpart(
                original,
                current_source="published",
                official=original,
                private=updated,
            ),
            updated,
        )
        self.assertIsNone(
            available_counterpart(
                original,
                current_source="published",
                official=original,
                private=original,
            )
        )


if __name__ == "__main__":
    unittest.main()
