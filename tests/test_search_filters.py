"""
DC-6: user-supplied `fq` strings are a bounded Lucene subset.

Every filter the UI, FoodChat, FoodScholar and this API's own visibility rules
send must keep working; the constructs with unbounded cost (regex, leading or
infix wildcards, fuzzy matching, field wildcards) and unbounded sizes are
refused with a 422 instead of reaching Elasticsearch.

Run with:  PYTHONPATH=src python -m pytest tests/test_search_filters.py
"""

import unittest
from unittest import mock

from pydantic import ValidationError

import search_filters
from search_filters import FilterQueryError, validate_filter_query

# What real callers send today (grepped from wisefood-ui, foodchat,
# foodscholar and this repository on 2026-12-24).
ACCEPTED = [
    # this API's visibility filters (catalog_access.py)
    "(review_status:verified OR status:active)",
    "(visibility:public AND (review_status:verified OR status:active))",
    "NOT status:deleted",
    "NOT reader_visibility:(expert_only OR hidden)",
    "NOT reader_visibility:hidden",
    # internal lookups (entity.py, guidelines.py, textbook_passages.py)
    "id:3f0c1b6e-8a51-4d6e-9a0b-2c1f4f3f9e10",
    "parent_urn:urn:guide:ireland-2019",
    "urn:urn:artifact:abc",
    'guide_urn:"urn:guide:ireland-2019"',
    "sequence_no:12",
    "is_latest:true",
    'textbook_urn:"urn:textbook:x"',
    # FoodChat GuidelineScope.fq()
    "status:active",
    "guide_region:(IE OR HU OR SI)",
    'id:("a1" OR "b2")',
    "life_stage:(adulthood) OR (*:* -life_stage:*)",
    "target_populations:(general_population OR pregnant_women) OR (*:* -target_populations:*)",
    "-guideline_type:(meta OR disclaimer)",
    "-frequency:(weekly OR monthly)",
    # FoodScholar guideline_corpus
    "review_status:verified",
    # UI
    'region:"Republic of Ireland"',
    '(category:"Nutrition" OR ai_category:"Nutrition")',
    'study_type:"Meta-analysis"',
    "publication_year:[2018 TO 2023]",
    "publication_year:[2018-01-01 TO 2023-12-31]",
    '(topics:"Gut health" OR topics:"Obesity")',
    "page_no:3",
    "NOT status:(deleted OR archived OR deprecated)",
    "category:Nutrition",
    "license:CC BY 4.0",  # FacetFilters sends multi-word values unquoted
    r"recipe_id:abc\-123",
    "source:allrecipes",
    "authors:Smith",
    # other harmless forms
    "_exists_:embedding",
    "title:avoc*",
    "count:{1 TO *]",
    "a:b && c:d || !e:f",
    "+status:active +visibility:public",
]

REJECTED = {
    "title:/.*a.*b.*c.*/": "regular expressions",
    "/joh?n/": "regular expressions",
    "title:*avocado": "leading wildcards",
    "*avocado": "leading wildcards",
    "title:avo*ado": "only allowed at the end",
    "title:a*": "at least 2 characters",
    "title:avoc?do": "single-character wildcards",
    "title:avocado~2": "fuzzy",
    '"avocado toast"~5': "fuzzy",
    "title:avocado^10": "boosts",
    "*:avocado": "wildcard field",
    "tit*:avocado": "invalid field name",
    "(status:active": "unbalanced",
    "status:active)": "unbalanced",
    'title:"unterminated': "unterminated",
    "year:[2000 TO": "unterminated range",
    "year:[2000 2010]": "range must read",
    "year:[20* TO 2010]": "plain values",
    "year:2000]": "closed without being opened",
    "   ": "empty",
    "(" * 9 + "a:b" + ")" * 9: "nest deeper",
}


class AcceptedFiltersTest(unittest.TestCase):
    def test_every_filter_real_callers_send_is_accepted(self):
        for fq in ACCEPTED:
            with self.subTest(fq=fq):
                validate_filter_query(fq)

    def test_clauses_are_counted(self):
        self.assertEqual(validate_filter_query("status:active"), 1)
        self.assertEqual(validate_filter_query("a:(x OR y OR z)"), 3)
        self.assertEqual(validate_filter_query('a:"x y" AND b:[1 TO 2]'), 2)


class RejectedFiltersTest(unittest.TestCase):
    def test_expensive_and_malformed_filters_are_refused_with_a_reason(self):
        for fq, reason in REJECTED.items():
            with self.subTest(fq=fq):
                with self.assertRaises(FilterQueryError) as raised:
                    validate_filter_query(fq)
                self.assertIn(reason, str(raised.exception))

    def test_length_is_bounded(self):
        fq = "title:" + "a" * search_filters.MAX_FILTER_QUERY_LENGTH
        with self.assertRaises(FilterQueryError):
            validate_filter_query(fq)

    def test_clauses_per_filter_are_bounded(self):
        fq = " OR ".join(f"id:{i}" for i in range(search_filters.MAX_CLAUSES_PER_FILTER + 1))
        self.assertLess(len(fq), search_filters.MAX_FILTER_QUERY_LENGTH)
        with self.assertRaises(FilterQueryError):
            validate_filter_query(fq)


class SearchSchemaBoundsTest(unittest.TestCase):
    def test_too_many_filters_are_refused(self):
        from schemas import SearchSchema

        SearchSchema(fq=["status:active"] * search_filters.MAX_FILTER_QUERIES)
        with self.assertRaises(ValidationError):
            SearchSchema(fq=["status:active"] * (search_filters.MAX_FILTER_QUERIES + 1))

    def test_a_regex_filter_is_a_validation_error(self):
        from schemas import SearchSchema

        with self.assertRaises(ValidationError) as raised:
            SearchSchema(fq=["title:/.*a.*/"])
        self.assertIn("regular expressions", str(raised.exception))

    def test_total_clauses_across_filters_are_bounded(self):
        from schemas import SearchSchema

        one = " OR ".join(f"id:{i}" for i in range(200))
        with self.assertRaises(ValidationError):
            SearchSchema(fq=[one] * 6)  # 1200 values > 1024

    def test_other_inputs_are_bounded(self):
        from schemas import SearchSchema

        for kwargs in (
            {"q": "x" * 2001},
            {"fl": ["f"] * 201},
            {"fields": ["f"] * 101},
            {"sort": "x" * 501},
            {"highlight_pre_tag": "<" * 65},
        ):
            with self.subTest(field=next(iter(kwargs))):
                with self.assertRaises(ValidationError):
                    SearchSchema(**kwargs)

    def test_visibility_filters_added_by_the_api_still_validate(self):
        from catalog_access import (
            apply_catalog_visibility_filter,
            apply_public_catalog_filter,
            apply_reader_visibility_filter,
        )
        from schemas import SearchSchema

        query = {"fq": ['guide_urn:"urn:guide:x"', "life_stage:(adulthood)"]}
        for apply in (
            lambda q: apply_catalog_visibility_filter(q, exclude_deleted=True),
            lambda q: apply_public_catalog_filter(q, exclude_deleted=True),
            lambda q: apply_reader_visibility_filter(q, None),
        ):
            SearchSchema.model_validate(apply(query))

    def test_editorial_policy_selectors_use_the_same_rules(self):
        from schemas import ArticleEditorialPolicySchema, GuidelineEditorialPolicySchema

        GuidelineEditorialPolicySchema(fq=['guide_urn:"urn:guide:x"'], status="active")
        with self.assertRaises(ValidationError):
            GuidelineEditorialPolicySchema(fq=["rule_text:/.*/"], status="active")
        with self.assertRaises(ValidationError):
            ArticleEditorialPolicySchema(fq=["title:*x"], reader_visibility="hidden")


class ElasticsearchBodyTest(unittest.TestCase):
    def setUp(self):
        from backend.elastic import ELASTIC_CLIENT

        if not hasattr(ELASTIC_CLIENT, "_client"):
            # Another test module (tests/catalog_fakes.py) installed an in-memory
            # backend.elastic first; these tests need the real wrapper's body.
            import importlib.util
            import pathlib

            path = pathlib.Path(__file__).resolve().parents[1] / "src" / "backend" / "elastic.py"
            spec = importlib.util.spec_from_file_location("backend._elastic_real", path)
            real = importlib.util.module_from_spec(spec)
            # The module builds its singleton (and bootstraps indices) on import:
            # give it a mock client class so nothing connects.
            with mock.patch("elasticsearch.Elasticsearch", mock.MagicMock()):
                spec.loader.exec_module(real)
            ELASTIC_CLIENT = real.ELASTIC_CLIENT
        self.es = ELASTIC_CLIENT
        self.fake = mock.MagicMock()
        self.fake.search.return_value = {
            "hits": {"hits": [], "total": {"value": 0}},
            "timed_out": False,
        }
        patcher = mock.patch.object(self.es, "_client", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _search(self, **query):
        from schemas import SearchSchema

        query.setdefault("fields", ["status"])
        with mock.patch.object(self.es, "resolve_facet_fields", return_value={}):
            return self.es.search_entities("guides", SearchSchema(**query))

    def test_filters_go_out_without_leading_wildcards_and_with_a_timeout(self):
        self._search(fq=["status:active", "life_stage:(adulthood) OR (*:* -life_stage:*)"])

        body = self.fake.search.call_args.kwargs["body"]
        self.assertEqual(
            body["query"]["bool"]["filter"],
            [
                {"query_string": {"query": "status:active", "allow_leading_wildcard": False}},
                {
                    "query_string": {
                        "query": "life_stage:(adulthood) OR (*:* -life_stage:*)",
                        "allow_leading_wildcard": False,
                    }
                },
            ],
        )
        self.assertEqual(body["timeout"], "10s")

    def test_a_timed_out_search_says_so(self):
        self.fake.search.return_value = {
            "hits": {"hits": [], "total": {"value": 0}},
            "timed_out": True,
        }
        self.assertTrue(self._search(fq=["status:active"])["timed_out"])

    def test_a_complete_search_keeps_the_old_shape(self):
        self.assertNotIn("timed_out", self._search(fq=["status:active"]))


if __name__ == "__main__":
    unittest.main()
