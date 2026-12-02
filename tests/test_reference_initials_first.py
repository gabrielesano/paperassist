"""Bibliographies whose unnumbered entries start with initials, with or without a comma-led author list."""
import unittest

from paperassist.citation import surnames
from paperassist.citations import citation_matches
from paperassist.references import extract

SPACE = (
    'The mission is described by Acuña et al. (2007) and Biesecker, Webb and St. Cyr (2007). Earlier plans '
    '(Bothmer and Foing 1996; Davila 1994a, 1994b) were revised.\n'
    'References\n'
    'M.H. Acuña et al., Space Sci. Rev. (2007, this issue). doi:10.1007/s11214-007-9259-2\n'
    'D. Biesecker, D. Webb, O.C. St. Cyr, Space Sci. Rev. (2007, this issue). doi:10.1007/s11214-007-9165-7\n'
    '16 M.L. Kaiser et al.\n'
    'V. Bothmer, B.H. Foing (Conveners), European Geophysical Soc. Symp. ST 8A, The Hague, Netherlands,\n'
    '1996\n'
    'J.-L. Bougeret et al., Space Sci. Rev. (2007, this issue)\n'
    'J.M. Davila, Goddard Space Flight Center Report, 1994a\n'
    'J.M. Davila, Astrophys. J. 423, 871 (1994b)\n'
    'J.M. Davila, D.M. Rust, V. Pizzo, P.C. Liewer, Missions to the Sun. SPIE Proceedings, 2804 (1996)\n')

ML = (
    'Transformers (Vaswani et al., 2017) beat recurrent models (Hochreiter and Schmidhuber, 1997) '
    'and GPT-4 (OpenAI, 2023).\n'
    'References\n'
    'S. Hochreiter and J. Schmidhuber. Long short-term memory. Neural Computation, 9(8):1735–1780,\n'
    '1997.\n'
    'A. Vaswani, N. Shazeer, N. Parmar, J. Uszkoreit, L. Jones, A. N. Gomez, L. Kaiser, and\n'
    'I. Polosukhin. Attention is all you need. In Advances in Neural Information Processing Systems,\n'
    '2017.\n'
    'OpenAI. GPT-4 technical report. https://openai.com/research/gpt-4, 2023.\n'
    'T. Wolf, L. Debut, V. Sanh, J. Chaumond, C. Delangue, A. Moi, P. Cistac, T. Rault, R. Louf, M. Funtowicz,\n'
    'J. Davison, S. Shleifer, P. von Platen, C. Ma, Y. Jernite, J. Plu, C. Xu, T. Le Scao, S. Gugger, M. Drame, Q. Lhoest,\n'
    'and A. M. Rush. Transformers: State-of-the-art natural language processing. arXiv:2001.00001, 2020.\n')


class InitialsFirstTests(unittest.TestCase):
    def test_entries_split_at_the_initials_of_the_next_entry(self):
        refs = extract([SPACE])
        self.assertEqual([ref['label'] for ref in refs],
                         ['Acuña 2007', 'Biesecker 2007', 'Bothmer 1996', 'Bougeret 2007',
                          'Davila 1994a', 'Davila 1994b', 'Davila 1996'])
        self.assertTrue(refs[2]['raw'].endswith('Netherlands, 1996'))

    def test_wrapped_author_list_stays_in_one_entry(self):
        refs = extract([ML])
        self.assertEqual([ref['label'] for ref in refs],
                         ['Hochreiter 1997', 'Vaswani 2017', 'OpenAI 2023', 'Wolf 2020'])
        self.assertTrue(refs[1]['raw'].endswith('Processing Systems, 2017.'))

    def test_year_comes_from_the_end_not_from_an_arxiv_number(self):
        self.assertEqual(extract([ML])[3]['year'], '2020')

    def test_citations_are_counted_with_first_author_and_year(self):
        refs = {ref['label']: ref for ref in extract([SPACE])}
        self.assertEqual(refs['Acuña 2007']['citation_count'], 1)
        self.assertEqual(refs['Biesecker 2007']['citation_count'], 1)
        self.assertEqual(refs['Bothmer 1996']['citation_count'], 1)
        self.assertEqual(refs['Davila 1994a']['citation_count'], 1)
        self.assertEqual(refs['Davila 1994b']['citation_count'], 1)
        ml = {ref['label']: ref for ref in extract([ML])}
        self.assertEqual([ml['Vaswani 2017']['citation_count'], ml['Hochreiter 1997']['citation_count']], [1, 1])

    def test_surnames_of_initials_first_authors(self):
        self.assertEqual(surnames('D. Biesecker, D. Webb, O.C. St. Cyr, Space Sci. Rev. (2007, this issue)'),
                         ['Biesecker', 'Webb', 'St. Cyr'])
        self.assertEqual(surnames('J.-L. Bougeret et al., Space Sci. Rev. (2007, this issue)'), ['Bougeret'])
        self.assertEqual(surnames('A. Babu, C. Wang, P. von Platen, and Y. Saraf. Title. In Proc. X, 2022.'),
                         ['Babu', 'Wang', 'von Platen', 'Saraf'])

    def test_clicked_citation_finds_the_reference(self):
        refs = extract([SPACE])
        found = citation_matches(refs, '(Bothmer and Foing 1996)')
        self.assertEqual([ref['label'] for ref in found], ['Bothmer 1996'])
        found = citation_matches(refs, 'Acuña et al. 2007')
        self.assertEqual([ref['label'] for ref in found], ['Acuña 2007'])
        found = citation_matches(refs, 'Davila 1994b')
        self.assertEqual([ref['label'] for ref in found], ['Davila 1994b'])

    def test_surname_first_list_with_stray_initials_lines_keeps_its_split(self):
        refs = extract(['See Smith and Lee (2001) and Brown (2003).\nReferences\n'
                        'Smith, A., and Lee, B. (2001). First work. ApJ 1, 2.\n'
                        'Brown, C. (2003). Second work. ApJ 3, 4.\n'
                        'J. Davis and K. Moore, Third work. ApJ 5, 6 (2005)\n'])
        self.assertEqual([ref['label'] for ref in refs[:2]], ['Smith 2001', 'Brown 2003'])

    def test_organization_and_mixed_entries_in_initials_first_lists(self):
        text = (
            'Models include (Google DeepMind, 2025), (Gemma Team et al., 2026), (Inception Labs, 2026), '
            '(The vLLM Team and Google DeepMind Team, 2026), and (The Llama3 team, 2024).\n'
            'References\n'
            'S. Hochreiter and J. Schmidhuber. Long short-term memory. Neural Computation, 9(8):1735-1780, 1997.\n'
            'A. Vaswani, N. Shazeer, and I. Polosukhin. Attention is all you need. In NeurIPS, 2017.\n'
            'J. Dekoninck, N. Jovanovic, and M. Vechev. Beyond bounds. In NeurIPS, 2024.\n'
            'Google DeepMind. Gemini diffusion, 2025. URL https://deepmind.google/models/gemini-diffusion/.\n'
            'Gemma Team, S. E. Abd, V. Aggarwal, and C. Brick. Gemma 4 technical report. arXiv:2607.02770, 2026.\n'
            'Inception Labs. Introducing Mercury 2. https://www.inceptionlabs.ai/blog/mercury-2, February 2026. '
            'Accessed: 2026-07-22.\n'
            'The vLLM Team and Google DeepMind Team. DiffusionGemma in vLLM. https://vllm.ai/blog/dg, June 2026. '
            'vLLM Blog.\n'
            'The Llama3 team. The Llama 3 herd of models. ArXiv, abs/2407.21783, 2024.\n'
            'A Technical consideration for data preparation\n'
            'Since our modeling approach uses a fixed encoder, we store embeddings.\n'
        )
        refs = extract([text])
        self.assertEqual(
            [ref['label'] for ref in refs],
            ['Hochreiter 1997', 'Vaswani 2017', 'Dekoninck 2024', 'Google DeepMind 2025',
             'Gemma Team 2026', 'Inception Labs 2026', 'The vLLM Team and Google DeepMind Team 2026',
             'The Llama3 team 2024'],
        )
        self.assertEqual([ref['citation_count'] for ref in refs[3:]], [1, 1, 1, 1, 1])
        self.assertEqual([ref['label'] for ref in citation_matches(refs, '(Gemma Team et al., 2026)')],
                         ['Gemma Team 2026'])
        self.assertEqual([ref['label'] for ref in citation_matches(refs, '(Google DeepMind, 2025)')],
                         ['Google DeepMind 2025'])
        self.assertEqual([ref['label'] for ref in citation_matches(refs, '(The Llama3 team, 2024)')],
                         ['The Llama3 team 2024'])

    def test_full_first_name_and_split_grave_accent_in_initials_first_lists(self):
        text = (
            'See (Sharma, 2017) and (Gardès et al., 2013).\n'
            'References\n'
            'A. F. R. Thernisien, R. A. Howard, and A. Vourlidas. Modeling. ApJ, 652:763-773, 2006.\n'
            'Sanjib Sharma. Markov Chain Monte Carlo Methods. Ann. Rev. Astron. Astrophys, 55(1):213-259, '
            'August 2017. doi: 10.1146/annurev-astro-082214-122339.\n'
            'B. Gard`es, P. Lamy, A. Llebaria, Photometric Calibration. Solar Phys. 283(2), 667-690 (2013).\n'
            'R. H. Giese, B. Kneissel, Zodiacal dust. Icarus 82(2), 369-378 (1989).\n'
        )
        refs = extract([text])
        self.assertEqual([ref['label'] for ref in refs],
                         ['Thernisien 2006', 'Sanjib Sharma 2017', 'Gardès 2013', 'Giese 1989'])
        self.assertEqual([ref['label'] for ref in citation_matches(refs, '(Sharma, 2017)')],
                         ['Sanjib Sharma 2017'])
        self.assertEqual([ref['label'] for ref in citation_matches(refs, '(Gardès et al., 2013)')],
                         ['Gardès 2013'])


if __name__ == '__main__':
    unittest.main()
