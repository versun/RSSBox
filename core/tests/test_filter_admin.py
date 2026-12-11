from django.test import TestCase, RequestFactory
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import User

from core.admin.filter_admin import FilterAdmin
from core.models import Filter
from core.forms import FilterForm
from core.actions import clean_filter_results


class FilterAdminTestCase(TestCase):
    """Test cases for FilterAdmin"""

    def setUp(self):
        self.factory = RequestFactory()
        self.admin_site = AdminSite()
        self.admin = FilterAdmin(Filter, self.admin_site)
        self.user = User.objects.create_superuser("admin", "admin@test.com", "password")

        # 创建测试用的标签名称（字符串）
        self.tag1_name = "keyword1"
        self.tag2_name = "keyword2"
        self.tag3_name = "keyword3"

        self.filter = Filter.objects.create(
            name="Test Filter", filter_method=Filter.KEYWORD_ONLY, total_tokens=1500
        )

    def test_tokens_info_small_numbers(self):
        """Test tokens_info for numbers less than 1000 (covers lines 64-65)."""
        test_cases = [0, 500, 999]

        for tokens in test_cases:
            with self.subTest(tokens=tokens):
                self.filter.total_tokens = tokens
                result = self.admin.tokens_info(self.filter)
                expected = f"<span>{tokens}</span>"
                self.assertEqual(result, expected)

    def test_tokens_info_thousands_formatting(self):
        """Test tokens_info for numbers in thousands (covers lines 66-68)."""
        test_cases = [
            (1000, "1K"),
            (1500, "1.5K"),
            (9999, "10K"),
            (10000, "10K"),
            (999999, "1000K"),
        ]

        for tokens, expected in test_cases:
            with self.subTest(tokens=tokens):
                self.filter.total_tokens = tokens
                result = self.admin.tokens_info(self.filter)
                self.assertIn(expected, result)

    def test_tokens_info_millions_formatting(self):
        """Test tokens_info for numbers in millions (covers lines 69-71)."""
        test_cases = [
            (1000000, "1M"),
            (1500000, "1.5M"),
            (9999999, "10M"),
            (10000000, "10M"),
        ]

        for tokens, expected in test_cases:
            with self.subTest(tokens=tokens):
                self.filter.total_tokens = tokens
                result = self.admin.tokens_info(self.filter)
                self.assertIn(expected, result)

    def test_tokens_info_edge_cases(self):
        """Test tokens_info for edge cases (covers all branches)."""
        # 测试边界值
        edge_cases = [
            (999, "999"),  # 小于1000
            (1000, "1K"),  # 等于1000
            (999999, "1000K"),  # 小于1000000
            (1000000, "1M"),  # 等于1000000
        ]

        for tokens, expected in edge_cases:
            with self.subTest(tokens=tokens):
                self.filter.total_tokens = tokens
                result = self.admin.tokens_info(self.filter)
                self.assertIn(expected, result)

    def test_admin_configuration(self):
        """Test FilterAdmin configuration attributes."""
        self.assertEqual(
            self.admin.change_form_template, "admin/change_form_with_tabs.html"
        )
        self.assertIn("tokens_info", self.admin.list_display)
        self.assertIn("name", self.admin.search_fields)
        self.assertIn("keywords__name", self.admin.search_fields)
        self.assertIn("tokens_info", self.admin.readonly_fields)
        self.assertEqual(self.admin.form, FilterForm)
        self.assertIn(clean_filter_results, self.admin.actions)

    def test_fieldsets_structure(self):
        """Test FilterAdmin fieldsets configuration."""
        expected_fieldsets = 4
        self.assertEqual(len(self.admin.fieldsets), expected_fieldsets)

        # 验证第一个fieldset
        first_fieldset = self.admin.fieldsets[0]
        self.assertEqual(first_fieldset[0], "Filter Information")
        self.assertIn("name", first_fieldset[1]["fields"])
        self.assertIn("filter_method", first_fieldset[1]["fields"])
        self.assertIn("target_field", first_fieldset[1]["fields"])

        # 验证第二个fieldset
        second_fieldset = self.admin.fieldsets[1]
        self.assertEqual(second_fieldset[0], "Keywords")
        self.assertIn("keywords", second_fieldset[1]["fields"])
        self.assertIn("operation", second_fieldset[1]["fields"])

        # 验证第三个fieldset
        third_fieldset = self.admin.fieldsets[2]
        self.assertEqual(third_fieldset[0], "AI")
        self.assertIn("agent", third_fieldset[1]["fields"])
        self.assertIn("filter_prompt", third_fieldset[1]["fields"])
        self.assertIn("tokens_info", third_fieldset[1]["fields"])

        # 验证第四个fieldset
        fourth_fieldset = self.admin.fieldsets[3]
        self.assertEqual(fourth_fieldset[0], "Decisions")
        self.assertIn("decision_question_type", fourth_fieldset[1]["fields"])
        self.assertIn("decision_threshold", fourth_fieldset[1]["fields"])
