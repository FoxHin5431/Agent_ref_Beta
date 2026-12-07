from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, Mock, patch

from core_loader import load_beta_core


core = load_beta_core()

TITLE = "Testing a new approach to document review"
DOI = "10.1234/author-evidence"
METADATA = {
    "DOI": DOI,
    "title": [TITLE],
    "container-title": ["Journal of Examples"],
    "issued": {"date-parts": [[2020]]},
    "author": [{"family": name} for name in ("Smith", "Jones", "Brown", "Taylor")],
    "volume": "3",
    "issue": "1",
    "page": "21-30",
}


def citation(authors, title=TITLE):
    return f"{authors} (2020) '{title}', Journal of Examples, 3(1), pp. 21-30. doi:{DOI}"


class AbbreviatedAuthorTests(unittest.IsolatedAsyncioTestCase):
    async def validate(self, reference, metadata=METADATA):
        response = Mock(status_code=200)
        response.json.return_value = {"message": metadata}
        with (
            patch.object(core, "fetch_crossref_doi", AsyncMock(return_value=response)),
            patch.object(core, "check_doi_org_head", AsyncMock(return_value=True)),
        ):
            return await core.validate_single_ref(None, reference, ads_token="")

    async def test_four_authors_with_only_first_named_earn_full_author_points(self):
        abbreviated = await self.validate(citation("Smith, J. et al."))
        full = await self.validate(citation("Smith, J., Jones, A., Brown, B. and Taylor, C."))
        self.assertTrue(abbreviated["author_ok"])
        self.assertTrue(abbreviated["Uses et al."])
        self.assertEqual(abbreviated["Omitted author count"], 0)
        self.assertEqual(abbreviated["Comparison evidence"]["authors"]["status"], "matched")
        self.assertIn("lists 4 authors", abbreviated["Author style note"])
        self.assertIn("first author's surname and initials", abbreviated["Author style note"])
        self.assertIn("followed immediately by et al.", abbreviated["Author style note"])
        self.assertEqual(abbreviated["Score"], full["Score"])
        self.assertEqual(abbreviated["Validation Result"], core.SUFFICIENT_MATCH_LABEL)
        self.assertTrue(full["author_ok"])
        self.assertFalse(full["Uses et al."])
        self.assertEqual(full["Author match method"], "full author list")
        self.assertEqual(full["Author style note"], "")

    async def test_multiple_correct_names_before_et_al_get_style_guidance(self):
        result = await self.validate(citation("Smith, J. and Jones, A. et al."))
        first_only = await self.validate(citation("Smith, J. et al."))
        self.assertTrue(result["author_ok"])
        self.assertIn("Your entry names 2 authors before et al.", result["Author style note"])
        self.assertEqual(result["Score"], first_only["Score"])

    async def test_wrong_reordered_or_inserted_names_are_conflicts(self):
        cases = [
            ("Jones, J. et al.", "Jones is named as author 1, but is author 2"),
            ("Smith, J., Unknown, A. et al.", "Unknown is named"),
            ("Smith, J. and Brown, B. et al.", "Brown is named as author 2, but is author 3"),
            ("Smith, J., Jones, A., Burns, B. and Brown, B. et al.", "Burns is named"),
            ("Smith, J., Unknown et al.", "Unknown is named"),
        ]
        for authors, explanation in cases:
            with self.subTest(authors=authors):
                result = await self.validate(citation(authors))
                self.assertFalse(result["author_ok"])
                self.assertEqual(result["Comparison evidence"]["authors"]["status"], "conflicting")
                self.assertIn(explanation, result["Comparison evidence"]["authors"]["reason"])
                self.assertEqual(result["Validation Result"], core.CITATION_DETAILS_LABEL)

    async def test_complete_short_byline_is_a_style_issue_only(self):
        metadata = {**METADATA, "author": METADATA["author"][:3]}
        result = await self.validate(citation("Smith, J. et al."), metadata)
        full = await self.validate(citation("Smith, J., Jones, A. and Brown, B."), metadata)
        self.assertTrue(result["author_ok"])
        self.assertIn("The student reference does not meet the four-author minimum", result["Author style note"])
        self.assertIn("lists only 3 authors", result["Notes"])
        self.assertNotIn("No DOI was provided", result["Notes"])
        self.assertEqual(result["Validation Result"], core.SUFFICIENT_MATCH_LABEL)
        self.assertEqual(result["Score"], full["Score"])

    async def test_truncated_metadata_preserves_match_for_available_positions(self):
        for listed in (1, 4):
            with self.subTest(listed=listed):
                metadata = {**METADATA, "author": [*METADATA["author"][:listed], {"name": "et al."}]}
                result = await self.validate(citation("Smith, J. et al."), metadata)
                self.assertTrue(result["author_ok"])
                self.assertIn("style could not be confirmed", result["Author style note"])
        metadata = {**METADATA, "author": [{"family": "Smith"}, {"name": "et al."}]}
        result = await self.validate(citation("Smith, J., Jones, A. et al."), metadata)
        self.assertFalse(result["author_ok"])
        self.assertEqual(result["Wrong author count"], 0)
        self.assertEqual(result["Comparison evidence"]["authors"]["status"], "unknown")
        self.assertIn("every named author position", result["Notes"])

    async def test_missing_first_author_does_not_promote_the_second(self):
        for authors in ([], [{}, {"family": "Jones"}]):
            with self.subTest(authors=authors):
                metadata = {**METADATA, "author": authors}
                result = await self.validate(citation("Jones, A. et al."), metadata)
                self.assertFalse(result["author_ok"])
                self.assertEqual(result["Comparison evidence"]["authors"]["status"], "unknown")
                self.assertIn("first author is unavailable", result["Notes"])

    async def test_punctuation_variants_preserve_original_reference(self):
        for authors in ("Smith, J. et al", "Smith, J. et. al.", "Smith, J. et.al.",
                        "Smith, J. et  al.", "Smith, J. ET. AL.", "Smith., et al."):
            with self.subTest(authors=authors):
                reference = citation(authors)
                result = await self.validate(reference)
                self.assertTrue(result["Uses et al."])
                self.assertTrue(result["author_ok"])
                self.assertEqual(result["Extracted Authors"], "Smith")
                self.assertEqual(result["Reference"], reference)

    async def test_et_al_only_in_title_does_not_abbreviate_authors(self):
        title = "A discussion of et al. in document review"
        reference = citation("Smith, J. and Brown, B.", title)
        result = await self.validate(reference, {**METADATA, "title": [title]})
        self.assertFalse(result["Uses et al."])
        self.assertTrue(result["author_ok"])
        self.assertEqual(result["Author match method"], "incomplete author list")
        self.assertEqual(result["Omitted Authors"], "Jones, Taylor")
        for reference in (
            "Smith J. A discussion of et.al. in document review. J Examples. 2020;3:21-30.",
            "Smith J. Et al. in document review. J Examples. 2020;3:21-30.",
            "Smith, J. 'Examples of et. al. in references'. Journal of Examples (2020).",
            citation("Smith, J.") + " Available at: https://example.org/et.al.",
        ):
            self.assertFalse(core.reference_uses_et_al(reference))

    async def test_pubmed_uses_declared_author_list_completeness(self):
        reference = citation("Smith, J. et al.").removesuffix(f"doi:{DOI}") + "PMID: 1234"
        summary = Mock(status_code=200)
        summary.json.return_value = {"result": {"1234": {
            "fulljournalname": "Journal of Examples", "pubdate": "2020",
            "title": TITLE, "volume": "3", "issue": "1", "pages": "21-30",
            "authors": [{"name": "Smith J"}, {"name": "Jones A"}],
        }}}
        byline = (
            '<PubmedArticleSet><PubmedArticle><MedlineCitation><Article>'
            '<AuthorList CompleteYN="{complete}"><Author><LastName>Smith</LastName></Author>'
            '<Author><LastName>Jones</LastName></Author></AuthorList>'
            '</Article></MedlineCitation></PubmedArticle></PubmedArticleSet>'
        )
        for complete, note in [("Y", "four-author minimum"), ("N", "style could not be confirmed")]:
            with (
                self.subTest(complete=complete),
                patch.object(core, "fetch_pubmed", AsyncMock(return_value=summary)),
                patch.object(core, "fetch_pubmed_efetch_xml", AsyncMock(
                    return_value=Mock(status_code=200, text=byline.format(complete=complete)),
                )),
            ):
                result = await core.validate_single_ref(None, reference, ads_token="")
                self.assertTrue(result["author_ok"])
                self.assertIn(note, result["Author style note"])
