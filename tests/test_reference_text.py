"""Bibliography boundaries and text-only citations, including unlinked appendices."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from paperassist import references
from paperassist.library import Library
from paperassist.references import extract


class BibliographyTextTests(unittest.TestCase):
    def test_printed_backreferences_join_page_spanning_entries_and_keep_author_year(self):
        refs = extract([
            'Review of physics 1\nAlpha (2003).\nExample Journal',
            'Review of physics 2\nOther body text.\nExample Journal',
            'Review of physics 3\nReferences\nAlpha, A., 2003, A monograph. University\n'
            'Example Journal',
            'Review of physics 4\nPress, Cambridge, MA. (Cited on page 1.)\n'
            'Beta, B., Cole, C. and North, T., 2011, Flows at 2000 km/s. (Cited on\n'
            'pages 1, 2, and 5.)\nEast, E., 2010b, Observations. (Cited on page 5.)\n'
            'Appendix A\nEast (2010b).',
        ])
        self.assertEqual([r['label'] for r in refs], ['Alpha 2003', 'Beta 2011', 'East 2010b'])
        self.assertEqual(refs[0]['raw'],
                         'Alpha, A., 2003, A monograph. University Press, Cambridge, MA. (Cited on page 1.)')
        self.assertTrue(refs[1]['raw'].endswith('(Cited on pages 1, 2, and 5.)'))
        self.assertEqual([r['citation_count'] for r in refs], [1, 0, 1])

    def test_missing_printed_backreference_preserves_each_independently_dated_work(self):
        for missing in (1, 3):
            with self.subTest(missing=missing):
                lines = [f'{name}, A., 2001, A study in Example Journal.' for name in ('Alpha', 'Beta', 'Cole', 'East')]
                lines = [line if i == missing else line + ' (Cited on page 1.)' for i, line in enumerate(lines)]
                refs = extract(['References\n' + '\n'.join(lines)])
                self.assertEqual([r['authors'] for r in refs], ['Alpha', 'Beta', 'Cole', 'East'])

    def test_starred_section_link_with_numeric_text_keeps_its_page_navigation(self):
        from paperassist.citations import citation_matches
        self.assertEqual(citation_matches([{'label': '1'}], '[1]', 'section*.26'), [])

    def test_explicit_given_names_and_initials_survive_a_style_switch(self):
        refs = extract(['References\nAlpha, A. (2010). Title. Example Journal.\n'
                        'Brown, George B. (1965). First book.\n'
                        'Cole, James A. and Mary Doe (2019). Second book.\n'
                        'Müller, Daniel A. N., Viggo North, and Jane East (2003). Paper.'])
        self.assertEqual([r['label'] for r in refs], ['Alpha 2010', 'Brown 1965', 'Cole 2019', 'Müller 2003'])

    def test_initials_list_separates_two_dated_entries_after_a_short_venue(self):
        refs = extract(['References\nGreen G., Brown D., 2023, Advances in Space Research\n'
                        'White A., 2011, ApJS, 194, 33\n'
                        'North H., Smith G., 2008, ApJ, 31, 4'])
        self.assertEqual([r['label'] for r in refs], ['Green 2023', 'White 2011', 'North 2008'])

    def test_period_in_surname_preserves_the_full_name(self):
        refs = extract(['References\nSt. Cyr, O. C., A. North, and B. East, 2000. Solar wind.\n'
                        'Cicalò, S., E. North, et al., 2025. Mission analysis.'])
        self.assertEqual([r['label'] for r in refs], ['St. Cyr 2000', 'Cicalò 2025'])

    def test_wrapped_web_software_citations_preserve_unknown_publication_years(self):
        lines = ['Alice Alpha and Bob Brown. First work. Journal, 2001.',
                 'FastTool. A software guide. https:', '//example.org/guide. [Online; accessed October-2022].',
                 'TPUv4. A hardware guide.', 'https://example.org/hardware.', 'XLA. Compiler documentation. https:',
                 '//example.org/compiler, 2019. [Online; accessed September-2023].',
                 'Clara Cole and Dan Dove. Another paper. Journal, 2003.']
        parsed, _, _ = references._split_entries(lines, full_names=True)
        self.assertEqual([row['label'] for row in parsed], ['Alpha', 'FastTool', 'TPUv4', 'XLA', 'Cole'])
        refs = extract(['References\n' + '\n'.join(lines + [
            'Eva East and Fred Fox. Paper. Journal, 2004.', 'Grace Green and Hank Hill. Paper. Journal, 2005.',
            'Ivan Ice and Jack Jones. Paper. Journal, 2006.'])])
        self.assertEqual({r['authors']:r['year'] for r in refs if r.get('lead_org')},
                         {'FastTool': '', 'TPUv4': '', 'XLA': '2019'})

    def test_printed_keys_keep_the_citation_year_separate_from_publication(self):
        from paperassist.citations import citation_matches
        refs = extract(['Alpha, et al., 1995. Beta (2001).\nReferences\n'
                        '[Alpha et al.1995] A. Alpha, B. Brown and C. Cole. 1987. First title.\n'
                        'A wrapped journal name.\n[Beta2001] B. Beta. 2001. Second title.\n'
                        'Appendix A\nThe experiment.'])
        self.assertEqual([(r['label'], r['year'], r['citation_count']) for r in refs],
                         [('Alpha 1995', '1987', 1), ('Beta 2001', '2001', 1)])
        self.assertTrue(refs[0]['raw'].endswith('A wrapped journal name.'))
        self.assertNotIn('Appendix', refs[1]['raw'])
        self.assertEqual(citation_matches(refs, 'Alpha, et al., 1995'), refs[:1])

    def test_repeated_author_parentheses_and_roman_aliases(self):
        from paperassist.citations import citation_matches
        refs = extract(['Paper II and vol. II. Hill (1886).\nReferences\n'
                        'Alpha, A. (2007). First title.\n— (2014). Second title.\n'
                        'II = Beta,B. 1965a, Ann. Astr. 28, 499.\n'
                        'Hill,G.W. 1886, Acta math. 8, 1.\n'
                        'Lord Kelvin, 1892, Collected Papers, vol. IV, p. 516.\n'
                        'Jackson,J. 1913, M.N.R.A.S. 74, 62.'])
        self.assertEqual([r['label'] for r in refs],
                         ['Alpha 2007', 'Alpha 2014', 'Beta 1965a', 'Hill 1886', 'Lord Kelvin 1892', 'Jackson 1913'])
        self.assertTrue(refs[1]['raw'].startswith('Alpha, A. (2014)'))
        self.assertEqual(refs[2]['citation_count'], 1)
        self.assertEqual(citation_matches(refs, 'Paper II'), refs[2:3])
        self.assertEqual(citation_matches(refs, 'II'), [])
        self.assertEqual(citation_matches(refs, 'Hill (1886)'), refs[3:4])

    def test_year_last_journal_entry_and_historical_page_number(self):
        refs = extract(['References\nAlpha, A., B. Brown, Observations during 1996–2000, J. Phys., 582, 520–533, 2003.\n'
                        'Beta, B. 1973, Phys. Fluids, 16,1894.'])
        self.assertEqual([r['year'] for r in refs], ['2003', '1973'])

    def test_three_named_authors_before_colon_and_two_cited_years(self):
        from paperassist.citations import citation_matches
        refs = extract(['Alpha, Brown, and Cole (2001, 2003).\nReferences\n'
                        'Alpha, A., Brown, B., and Cole, C.: 2001, ApJ, 31, 5.\n'
                        'Alpha, A., Brown, B., and Cole, C.: 2003, ApJ, 32, 6.'])
        self.assertEqual([r['citation_count'] for r in refs], [1, 1])
        self.assertEqual(citation_matches(refs, 'Alpha, Brown, and Cole (2001)'), refs[:1])
        self.assertEqual(citation_matches(refs, 'Alpha, Brown, and Cole (2001, 2003)'), refs)

    def test_missing_dots_and_omitted_initials_in_colon_delimited_author_lists(self):
        refs = extract(['Alpha, Brown, and Cole (2005). Green, West, and North (1994).\nReferences\n'
                        'Alpha, A., Brown, and Cole, C.: 2005, J., 10, 5.\n'
                        'Green, L, West, B., and North, C.: 1994, J., 8, 2.'])
        self.assertEqual([r['citation_count'] for r in refs], [1, 1])

    def test_wrapped_journal_stays_with_its_article(self):
        refs = extract(['References\nAlpha, A., 2001. Study of orbital mechanics.\n'
                        'Journal of Guidance, Control, and Dynamics. v.30(5), pp.1261-1267.\n'
                        'Beta, N. et al., 2023. A different paper.'])
        self.assertEqual([r['label'] for r in refs], ['Alpha 2001', 'Beta 2023'])
        self.assertIn('pp.1261-1267.', refs[0]['raw'])

    def test_mixed_page_switches_to_initials_after_a_series_of_complete_entries(self):
        refs = extract(['References\nAlpha, A. (2000). First title, J., 1, 10.\n'
                        'Beta, B. (2001). Second title, J., 2, 20.',
                        'Gamma, G. (2002). Third title, J., 3, 30.\n'
                        'A. White, B. Black, Methods. Journal, 10, 4, 2011.\n'
                        'C. Green, D. Gray, Results. Journal, 12, 6, 2013.\n'
                        'E. Brown, F. West, Survey. Journal, 13, 7, 2014.\n'
                        'G. East, H. North, Summary. Journal, 14, 8, 2015.'])
        self.assertEqual([r['authors'] for r in refs], ['Alpha', 'Beta', 'Gamma', 'White', 'Green', 'Brown', 'East'])

    def test_numbered_text_order_requires_more_author_starts_and_keeps_existing_ones(self):
        def rows(raws):
            return [dict(label=str(i), raw=raw, year='2000', authors='', doi='') for i, raw in enumerate(raws, 1)]
        damaged = rows(['A. Alpha, First.', 'vol. 12, 2000. B. Beta, Second.', 'Lab., 1999. C. Cole, Third.'])
        fixed = rows(['A. Alpha, First. vol. 12, 2000.', 'B. Beta, Second. Lab., 1999.', 'C. Cole, Third.'])
        self.assertTrue(references._better_bibliography(damaged, fixed))
        self.assertFalse(references._better_bibliography(fixed, damaged))

    def test_unheaded_author_list_crosses_pages_and_excludes_numbered_prose(self):
        body = 'Alpha (2001) and Beta (2002) observed the transition.'
        pages = [body, 'Conclusions\n  Alpha, A. 2001, ApJ, 10, 11.',
                 'Beta, B. 2002, ApJ, 20, 21.\nGamma, C. 2003, ApJ, 30, 31.\n'
                 '3. The second column continues the conclusions.\nDelta, D. 2004, ApJ, 40, 41.']
        refs = extract(pages)
        self.assertEqual([(r['label'], r['citation_count']) for r in refs],
                         [('Alpha 2001', 1), ('Beta 2002', 1), ('Gamma 2003', 0), ('Delta 2004', 0)])
        self.assertEqual(extract(['Only Alpha (2001) is mentioned.', *pages[1:]]), [])

    def test_dated_organization_report_in_a_mixed_bibliography(self):
        refs = extract(['The survey (Example Space Agency 2022) confirms Smith (2020).\nReferences\n'
                        'Smith, A. 2020, ApJ, 1, 2.\nExample Space Agency. 2022, Revised mission\n'
                        'specification, technical note 21.\nJones, B. 2019, ApJ, 3, 4.'])
        self.assertEqual([(r['label'], r['citation_count']) for r in refs],
                         [('Smith 2020', 1), ('Example Space Agency 2022', 1), ('Jones 2019', 0)])
        self.assertTrue(refs[1]['raw'].endswith('technical note 21.'))
        numbered = extract(['References\n[1] Example, A. A report from the\n'
                            'Example Space Agency. 2022, Mission series.\n[2] Smith, A. 2023, ApJ, 3, 4.'])
        self.assertEqual([r['label'] for r in numbered], ['1', '2'])

    def test_two_reports_by_the_same_organization_and_year_remain_ambiguous(self):
        refs = extract(['Example Agency (2022).\nReferences\nExample Agency. 2022, First report, ApJ, 4, 5.\n'
                        'Example Agency. 2022, Second report, ApJ, 6, 7.'])
        self.assertEqual([r['count_status'] for r in refs], ['ambiguous', 'ambiguous'])

    def test_flattened_bibliography_splits_after_terminal_periods_and_statuses(self):
        refs = extract(['Smith (2000); Brown (2001); Jones (2002); Jones (2003).\nReferences\n'
                        'Smith, A. 2000, ApJ, 1, 2. Brown, B. 2001, private communication. '
                        'Jones, C. 2002, Book of Waves (New York: Academic Press), Chap. 5. '
                        '. 2003, ApJ, 3, 4.'])
        self.assertEqual([ref['label'] for ref in refs], ['Smith 2000', 'Brown 2001', 'Jones 2002', 'Jones 2003'])
        self.assertEqual([ref['citation_count'] for ref in refs], [1, 1, 1, 1])

    def test_flattened_initials_do_not_split_an_unfinished_author_list(self):
        refs = extract(['References\nSmith, A. Brown, B. 2000, ApJ, 1, 2. Jones, C. 2001, ApJ, 3, 4.'])
        self.assertEqual(len(refs), 2)
        self.assertIn('Brown, B.', refs[0]['raw'])

    def test_editors_after_dotted_initials_do_not_start_a_spurious_entry(self):
        refs = extract(['References\nSmith, A. 2008, in Conference Series, Vol. 3, Book Title, ed. R. Howe, '
                        'R. W. Jones, K. S. Brown, & G. J. White, 235–+\n'
                        'Smith, A., Green, B., et al. 2009, ApJ, 4, 5'])
        self.assertEqual([ref['label'] for ref in refs], ['Smith 2008', 'Smith 2009'])
        self.assertIn('R. W. Jones', refs[0]['raw'])

    def test_wrapped_years_with_backreference_pages_do_not_become_entries(self):
        pages = ['See [1, 2].\nReferences\n'
                 '[1] Alice Author. First work. arXiv:2101.00001,\n2021. 6\n'
                 '[2] Bob Writer. Second work. TMLR,\n2026. 1, 3, 18\n']
        refs = extract(pages)
        self.assertEqual([ref['label'] for ref in refs], ['1', '2'])
        self.assertTrue(refs[0]['raw'].endswith('2021. 6'))
        self.assertTrue(refs[1]['raw'].endswith('2026. 1, 3, 18'))
        self.assertEqual([ref['citation_count'] for ref in refs], [1, 1])

    def test_numeric_labels_are_not_confused_with_publication_years(self):
        refs = extract(['References\n[2021] Alice Author. A genuine entry. 2020.\n'
                        '2022. Bob Writer. Another genuine entry. 2019.'])
        self.assertEqual([ref['label'] for ref in refs], ['2021', '2022'])

    def test_venue_in_a_numbered_entry_is_not_a_new_author(self):
        refs = extract(['References\n[1] Alice Author. A conference paper. In Proceedings, pages 12–20,\n'
                        'Brussels, Belgium, October 2018. Association for Computational Linguistics.\n'
                        'doi: 10.1234/example.\n[2] Bob Writer. Another paper. 2020.'])
        self.assertEqual(len(refs), 2)
        self.assertIn('Brussels, Belgium', refs[0]['raw'])
        self.assertIn('10.1234/example', refs[0]['raw'])

    def test_lettered_appendix_ends_the_bibliography_and_preserves_page_numbers(self):
        for heading in ('A Additional Results', 'A. Additional Results', 'A.1 Additional Results',
                        'B Ablations', 'Appendix A: Additional Results', 'Supplementary material'):
            with self.subTest(heading=heading):
                pages = ['Body cites [1].', 'References\n[1] Alice Author. A paper. Journal 4, 2020.\n'
                         + heading + '\nThe appendix cites [1].', 'Later text also cites [1].']
                refs = extract(pages)
                self.assertEqual(len(refs), 1)
                self.assertNotIn(heading, refs[0]['raw'])
                self.assertEqual([o['page'] for o in refs[0]['occurrences']], [1, 2, 3])

    def test_appendix_figure_pages_still_contribute_citations(self):
        refs = extract(['References\n[1] Alice Author. A paper. Journal 4, 2020.\nA Additional Results',
                        '0\n1\n2\n3\n4\n5\n6\n[1]\nTime\nValue'])
        self.assertEqual([o['page'] for o in refs[0]['occurrences']], [2])

    def test_article_starting_with_a_is_not_an_appendix_inside_an_open_entry(self):
        refs = extract(['References\n[1] Alice Author. 2020.\nA Survey of Important Methods.\n'
                        'Journal, 4, 12\n[2] Bob Writer. A second paper. 2021.'])
        self.assertEqual(len(refs), 2)
        self.assertIn('A Survey', refs[0]['raw'])

    def test_lettered_page_heading_after_a_numbered_conference_entry(self):
        refs = extract(['References\n[1] Alice Author and Bob Writer. A study of language models. In ICML, 2026. 3\n16',
                        'A Continuous Language Model Survey\nCompare [1] for this model.'])
        self.assertEqual(len(refs), 1)
        self.assertNotIn('Survey', refs[0]['raw'])
        self.assertEqual([o['page'] for o in refs[0]['occurrences']], [2])

    def test_running_author_headers_are_not_lettered_appendices(self):
        header = 'P. Researcher and E. Scientist: A study of waves'
        refs = extract([header + ' 1\nSmith (2000).',
                        'References\nSmith, A. 2000, ApJ, 1, 2',
                        header + ' 3\nBrown, B. 2001, ApJ, 3, 4'])
        self.assertEqual([ref['label'] for ref in refs], ['Smith 2000', 'Brown 2001'])


    def test_wrapped_author_initials_and_years_are_not_appendix_headings(self):
        refs = extract(['References\nSmith, A., Jones, B.,\nA. Brown, C. Writer. 2020, ApJ, 1, 2\n'
                        'White, D. 2019, ApJ, 3, 4'])
        self.assertEqual(len(refs), 2)
        self.assertIn('A. Brown', refs[0]['raw'])

    def test_removing_backreference_rows_preserves_entry_ids_and_retrieval(self):
        text = ('References\n[1] Alice Author. First work. arXiv:2101.00001,\n2021. 6\n'
                '[2] Bob Writer. Second work. Journal 4, 2020.\n[3] Carol Researcher. A new work. 2022.')
        with TemporaryDirectory() as directory, Library(Path(directory) / 'library') as library:
            references._save(library, 1, {'status': 'partial', 'references': [
                {'id': '0', 'label': '1', 'raw': 'Alice Author. First work. arXiv:2101.00001,',
                 'retrieval': {'status': 'not_found'}},
                {'id': '1', 'label': '2021', 'raw': '6'},
                {'id': '2', 'label': '2', 'raw': 'Bob Writer. Second work. Journal 4, 2020.'}]})
            class FakePdf:
                def __init__(self, _data=b''):
                    self.pages = [SimpleNamespace(extract_text=lambda: text)]
                    self.named_destinations = {}

                def close(self):
                    pass

            with patch.object(library, 'read_pdf', return_value=(b'', 0)), \
                 patch('paperassist.references.Pdf', FakePdf):
                refs = references.analyze(library, 1)['references']
            self.assertEqual({ref['label']: ref['id'] for ref in refs}, {'1': '0', '2': '2', '3': '3'})
            self.assertEqual(refs[0]['retrieval']['status'], 'not_found')


class CitationGrammarTests(unittest.TestCase):
    def test_bracketed_years_share_the_author_and_require_a_closed_year_list(self):
        from paperassist.citations import citation_matches

        marker = 'Smith et al. [2001, 2003]'
        refs = extract([f'{marker}. Smith et al. [2001 km]. Smith et al. [2003.\nReferences\n'
                        'Smith, A., et al. 2001, ApJ, 10, 11.\nSmith, A., et al. 2003, ApJ, 12, 13.'])
        self.assertEqual([[o['marker'] for o in r['occurrences']] for r in refs], [[marker], [marker]])
        self.assertEqual(citation_matches(refs, marker), refs)
        self.assertEqual(citation_matches(refs, 'Smith [2003]'), refs[1:])
        self.assertEqual(citation_matches(refs, 'Smith [2001 km]'), [])

    def test_uncertain_bracketed_year_keeps_independently_identified_citations(self):
        refs = extract(['Smith and Brown (2000). Smith et al. [2000].\nReferences\n'
                        'Smith, A., & Brown, B. 2000, ApJ, 1, 2.\n'
                        'Smith, A., & Jones, C. 2000, ApJ, 3, 4.'])
        self.assertEqual([r['citation_count'] for r in refs], [1, 0])

    def test_possessive_author_citations_require_a_year_immediately_after_the_name(self):
        refs = extract(["Smith's (2000) and Smith’s 2000 agree. Smith's model was measured in 2000.\n"
                        'References\nSmith, A. 2000, J, 1, 2'])
        self.assertEqual(refs[0]['citation_count'], 2)

    def test_cross_page_text_is_one_event_with_each_page_retained(self):
        refs = extract(['Earlier Smith et al. are mentioned. At the bottom Smith et al.',
                        '(2000) supports the result.\nReferences\nSmith, A., Jones, B., & Brown, C. 2000, J, 1, 2'])
        self.assertEqual(refs[0]['citation_count'], 1)
        parts = refs[0]['occurrences'][0]['marker_parts']
        self.assertEqual([(part['page'], part['marker'], part['ordinal']) for part in parts],
                         [(1, 'Smith et al.', 1), (2, '(2000', 0)])

    def test_cross_page_matching_does_not_jump_over_blank_bibliography_pages(self):
        refs = extract(['Smith et al.', 'References\nSmith, A., Jones, B., & Brown, C. 2000, J, 1, 2',
                        'Uncited bibliography continuation', 'Appendix A\n(2000) is a measurement.'])
        self.assertEqual(refs[0]['citation_count'], 0)

    def test_explicit_three_author_list_uses_the_known_names(self):
        refs = extract(['Fang, Xia, and Keppens (2013); Fang, Xia & Keppens, 2013. '
                        'Fang discussed Xia and Keppens in 2013.\nReferences\n'
                        'Fang, C., Xia, C., & Keppens, R. 2013, ApJ, 1, 2'])
        self.assertEqual(refs[0]['citation_count'], 2)

    def test_explicit_author_lists_disambiguate_same_first_author_and_year(self):
        refs = extract(['Fang, Xia, and Keppens (2013). Fang, Xia, and Smith (2013).\nReferences\n'
                        'Fang, C., Xia, C., & Keppens, R. 2013, ApJ, 1, 2\n'
                        'Fang, C., Xia, C., & Smith, A. 2013, ApJ, 3, 4'])
        self.assertEqual([ref['citation_count'] for ref in refs], [1, 1])

    def test_known_compound_second_surname_and_second_author_exclusion(self):
        refs = extract(['Landini & Monsignori Fossi (1970).\nReferences\n'
                        'Landini, M., & Monsignori Fossi, B. C. 1970, A&A, 1, 2\n'
                        'Monsignori Fossi, B. C. 1970, A&A, 3, 4'])
        self.assertEqual([ref['citation_count'] for ref in refs], [1, 0])

    def test_compressed_semicolon_year_lists(self):
        refs = extract(['Chou (1999; 2001); Chou 1999; 2001.\nReferences\n'
                        'Chou, A. 1999, J, 1, 2\nChou, A. 2001, J, 3, 4'])
        self.assertEqual([ref['citation_count'] for ref in refs], [2, 2])

    def test_kerning_broken_year_and_et_al(self):
        refs = extract(['Smith et a l. (20 05), Smith et al. 2 0 0 5.\nReferences\n'
                        'Smith, A., Jones, B., & Brown, C. 2005, J, 1, 2'])
        self.assertEqual(refs[0]['citation_count'], 2)

    def test_explicit_three_author_oxford_comma_and_without_comma(self):
        refs = extract(['Smith, Jones, & Brown 2020; Smith, Jones, and Brown (2020); Smith, Jones & Brown 2020.\n'
                        'References\n'
                        'Smith, A., Jones, B., & Brown, C. 2020, ApJ, 1, 2\n'
                        'Brown, C. 2020, ApJ, 3, 4'])
        self.assertEqual([r['citation_count'] for r in refs], [3, 0])

    def test_numeric_superscript_and_parenthesized_citations_in_text(self):
        refs = extract([
            'Observed earlier¹˒²⁻³ and confirmed (1, 3). Ignore Eq. (2), Fig. (1), 10³, cm⁻², (2020).\n'
            'References\n'
            '[1] First Author. 2020, J, 1, 1\n'
            '[2] Second Author. 2021, J, 2, 2\n'
            '[3] Third Author. 2022, J, 3, 3\n'
        ])
        self.assertEqual([r['citation_count'] for r in refs], [2, 1, 2])

    def test_grouped_numeric_ranges_in_prose_split_brackets_prefixed_and_unicode_dashes(self):
        bib = '\nReferences\n' + '\n'.join(f'[{i}] Author{i}, A. 2020, ApJ, 1, {i}' for i in range(1, 20))
        cases = [
            'Refer to papers 10-17.',
            'See Refs. 10–17.',
            'See References 10 to 17.',
            'See papers 10, 11–16, and 17.',
            'See [10]–[17].',
            'See [10]-[17].',
            'See [10] to [17].',
            'See (10)–(17).',
            'See (10) to (17).',
            'See [see 10–17].',
            'See [e.g., 10–17].',
            'See [Refs. 10–17].',
            'See [10–17, and references therein].',
            'See [10\u201017].',
            'See [10\u201217].',
            'See [10--17].',
            'Work¹⁰\u2010¹⁷ shows this.',
        ]
        for body in cases:
            with self.subTest(body=body):
                refs = {r['label']: r['citation_count'] for r in extract([body + bib])}
                self.assertEqual([refs[str(i)] for i in range(10, 18)], [1] * 8)

        # Comma + split range and single Ref.
        refs = {r['label']: r['citation_count'] for r in extract(['See [10], [11]–[17] and Ref. 10.' + bib])}
        self.assertEqual(refs['10'], 2)
        self.assertEqual([refs[str(i)] for i in range(11, 18)], [1] * 7)

        # Negative controls must not falsely count numbers.
        negatives = [
            'In this paper 10 galaxies were observed.',
            'In this paper 10-17 galaxies were observed.',
            'Eqs. (10)–(17) and Figs. (1)–(3) and Section 10-17.',
            'Values [10-17 km] and [Figure 1-3] and papers 10-17 km.',
        ]
        for body in negatives:
            with self.subTest(negative=body):
                refs = {r['label']: r['citation_count'] for r in extract([body + bib])}
                self.assertEqual([refs[str(i)] for i in range(1, 20)], [0] * 19)

        # "papers 10-17 and 3 figures" must count 10..17, not 3.
        refs = {r['label']: r['citation_count'] for r in extract(['Refer to papers 10-17 and 3 figures.' + bib])}
        self.assertEqual(refs['3'], 0)
        self.assertEqual([refs[str(i)] for i in range(10, 18)], [1] * 8)


if __name__ == '__main__':
    unittest.main()
