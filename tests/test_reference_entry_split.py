"""Entry boundaries in author-year bibliographies: wrapped article numbers and collective authors."""
import unittest

from paperassist.references import extract

BODY = 'Earlier work (Adhikari et al. 2020; Archer et al. 2013) and (NASA (2006)) disagree.\n'


class EntrySplitTests(unittest.TestCase):
    def test_wrapped_article_number_continues_the_open_entry(self):
        refs = extract([BODY + 'References\n'
                        'Adhikari, L., Zank, G. P., and Zhao, L. L. (2020). A coronal hole turbulence model. ApJ901,\n'
                        '102. doi:10.3847/1538-4357/abb132\n'
                        'Archer, M. O., Hartinger, M. D., and Horbury, T. S. (2013). Magic frequencies. '
                        'Geophys. Res. Lett.40, 5003–5008. doi:10.1002/grl.50979\n'])
        self.assertEqual([ref['label'] for ref in refs], ['Adhikari 2020', 'Archer 2013'])
        self.assertTrue(refs[0]['raw'].endswith('ApJ901, 102. doi:10.3847/1538-4357/abb132'))
        self.assertTrue(refs[1]['raw'].startswith('Archer, M. O.'))
        self.assertEqual([ref['citation_count'] for ref in refs], [1, 1])

    def test_numbered_bibliography_still_splits_on_numbers(self):
        refs = extract(['See [1, 2].\nReferences\n1. Smith, A. First work. ApJ 1, 2. doi:10.1/a\n'
                        '2. Brown, B. Second work. ApJ 3, 4. doi:10.1/b\n'])
        self.assertEqual([ref['label'] for ref in refs], ['1', '2'])

    def test_wrapped_year_before_the_first_year_is_not_mistaken_for_an_article_number(self):
        refs = extract(['See [1, 2].\nReferences\n[1] Alice Author. First work. arXiv:2101.00001,\n'
                        '2021. 6\n[2] Bob Writer. Second work. TMLR,\n2026. 1, 3, 18\n'])
        self.assertEqual([ref['label'] for ref in refs], ['1', '2'])

    def test_collective_author_with_parenthesized_year_is_its_own_entry(self):
        refs = extract([BODY + 'References\n'
                        'Moore, T. W., Nykyri, K., and Dimmock, A. P. (2017). Ion-scale wave instability. '
                        'J. Geophys. Res. Space Phys.122, 11,128–11,153. doi:10.1002/2017JA024591\n'
                        'NASA (2006). Solar Sentinels: Report of the science and Technology definition\n'
                        'team. Technical memorandum (TM) NASA/TM-2006-214137, 2006-01518-0. Greenbelt,\n'
                        'Maryland 20771: Goddard Space Flight Center.\n'
                        'Nykyri, K., Bengtson, M., and Angelopoulos, V. (2019). Enhanced flux loading. '
                        'J. Geophys. Res. Space Phys.124, 1, 2.\n'])
        self.assertEqual([ref['label'] for ref in refs], ['Moore 2017', 'NASA 2006', 'Nykyri 2019'])
        self.assertTrue(refs[1]['raw'].endswith('Goddard Space Flight Center.'))
        self.assertEqual(refs[1]['citation_count'], 1)
        self.assertTrue(refs[0]['raw'].endswith('doi:10.1002/2017JA024591'))

    def test_wrapped_capitalized_line_with_a_year_does_not_start_a_collective_entry(self):
        refs = extract(['Smith et al. (2000) is cited.\nReferences\n'
                        'Smith, A., Brown, B., and Jones, C. (2000). A study of the corona in the quiet Sun,\n'
                        'Solar Physics (2001). Vol. 4, 1.\n'])
        self.assertEqual([ref['label'] for ref in refs], ['Smith 2000'])

    def test_wrapped_year_before_url_or_doi_continues_open_entry(self):
        refs = extract(['See Ou et al. (2025), Pannatier et al. (2024), and Kaiser et al. (2008).\nReferences\n'
                        'Ou, J., Nie, S., and Li, C. Your absorbing discrete diffusion secretly models\n'
                        'the conditional distributions of clean data. In ICLR,\n'
                        '2025. URL https://openreview.net/forum?id=sMyXP8Tanm.\n'
                        'Pannatier, A., Courdier, E., and Fleuret, F. Sigma-gpts: A new approach to\n'
                        'autoregressive models. In ECML PKDD, 2024.\n'
                        'Kaiser, M. L., Kucera, T. A., and Davila, J. M. The STEREO Mission: An\n'
                        'Introduction, Space Sci. Rev., 136(1-4), 5-16,\n'
                        '2008. DOI: 10.1007/s11214-007-9277-0.\n'])
        self.assertEqual([ref['label'] for ref in refs], ['Ou 2025', 'Pannatier 2024', 'Kaiser 2008'])
        self.assertEqual([ref['citation_count'] for ref in refs], [1, 1, 1])
        self.assertEqual(refs[2]['doi'], '10.1007/s11214-007-9277-0')

    def test_agu_wrapped_year_alone_continues_open_entry(self):
        refs = extract(['Earlier work (Gonzalez et al., 1994; Gonzalez and Tsurutani, 1987).\nReferences\n'
                        'Gonzalez, W. D., Joselyn, J. A., Kamide, Y., and Vasyliunas, V. M.,\n'
                        '1994. What is a geomagnetic storm? J. Geophys. Res., 99(A4), 5771-5792.\n'
                        'Gonzalez, W. D., and Tsurutani, B. T., 1987. Criteria of interplanetary parameters.\n'])
        self.assertEqual([ref['label'] for ref in refs], ['Gonzalez 1994', 'Gonzalez 1987'])
        self.assertEqual([ref['citation_count'] for ref in refs], [1, 1])

    def test_wrapped_year_inside_numbered_list_continues_entry(self):
        refs = extract(['See [1, 2].\nReferences\n'
                        '[1] Tri Dao, Dan Fu, and Christopher Re.\n'
                        '2022. Flashattention: Fast and memory-efficient exact attention. NeurIPS 35 (2022).\n'
                        '[2] Daan Roos, Oscar Davis, and Max Welling. Categorical flow maps. arXiv:2602.12233,\n'
                        '2026. (page 4)\n'])
        self.assertEqual([ref['label'] for ref in refs], ['1', '2'])
        self.assertEqual([ref['year'] for ref in refs], ['2022', '2026'])

    def test_no_comma_initials_et_al_and_trailing_page_thesis_url_endings(self):
        refs = extract([
            'Earlier work (Defise et al. 2003; DeForest et al. 2022; Eyles et al. 2003; '
            'Halain 2012; Howard et al. 2013; Jackson 1985; Koutchmy & Lamy 1985; '
            'Kraft et al. 2017; Krist 2018; Middleton et al. 2015; Thernisien et al. 2018).\nReferences\n'
            'Defise J.-M. et al., 2003, Proc. SPIE Conf. Ser. Vol. 4853, Innovative Telescopes. SPIE, Bellingham,\n'
            'p. 12\n'
            'DeForest C. et al., 2022, Proc. IEEE Aerosp. Conf. (AERO), PUNCH. IEEE, USA, p. 1\n'
            'Eyles C. J. et al., 2003, Sol. Phys., 217, 319\n'
            'Halain J. P., 2012, PhD thesis, Univ. Liege\n'
            'Howard R. A. et al., 2013, Proc. SPIE Conf. Ser. Vol. 8862, Space Weather V. SPIE, Bellingham, p. 88620H\n'
            'Jackson B. V., 1985, Sol. Phys., 100, 563\n'
            'Koutchmy S., Lamy P. L., 1985, IAU Colloq. 85: Interplanetary Dust. D. Reidel Publishing Co., Dordrecht, p. 63\n'
            'Kraft S., Puschmann K. G., Luntama J. P., 2017, Proc. SPIE Conf. Ser. Vol.\n'
            '10562, ICSO 2016. SPIE, Bellingham, p. 105620F\n'
            'Krist J. E., 2018, PROPER: an optical propagation library for IDL, Python,\n'
            '& Matlab. Available at: https://sourceforge.net/projects/proper-library/\n'
            'Middleton K. F. et al., 2015, Proc. SPIE Conf. Ser. Vol. 9604, Space Weather VI. SPIE, Bellingham, p. 96040R\n'
            'Thernisien A. F. R., Howard R. A., Korendyke C., Carter T., Chua D.,\n'
            'Plunkett S., 2018, Proc. SPIE Conf. Ser. Vol. 10698, Space Telescopes. SPIE,\n'
            'Bellingham, p. 106980E\n'
        ])
        self.assertEqual(
            [ref['label'] for ref in refs],
            ['Defise 2003', 'DeForest 2022', 'Eyles 2003', 'Halain 2012', 'Howard 2013', 'Jackson 1985',
             'Koutchmy 1985', 'Kraft 2017', 'Krist 2018', 'Middleton 2015', 'Thernisien 2018'],
        )
        self.assertIn('Plunkett S.', refs[-1]['raw'])
        self.assertEqual([ref['citation_count'] for ref in refs], [1] * 11)

    def test_comma_after_single_page_and_space_wrapped_url_stay_open(self):
        refs = extract([
            'See Boris et al. (1981), An et al. (2025), and Arriola et al. (2025).\nReferences\n'
            'Boris, J. P., Book, D. L. & Zalesak, S., 1981. Finite-Difference Calculations, p. 29,\n'
            'ed. Book, D. L., New York.\n'
            'An, Z., Bai, H., and Barsoum, E. Pard: Accelerating inference, 2025. URL https://arxiv.org/abs/2504.\n'
            '18583. 2, 4\n'
            'Arriola, M., Gokaslan, A., and Kuleshov, V. Block diffusion, 2025. URL https://arxiv.org/abs/2503.09573.\n'
        ])
        self.assertEqual([ref['label'] for ref in refs], ['Boris 1981', 'An 2025', 'Arriola 2025'])
        self.assertIn('Book, D. L., New York.', refs[0]['raw'])
        self.assertIn('18583.', refs[1]['raw'])
        self.assertEqual([ref['citation_count'] for ref in refs], [1, 1, 1])

    def test_agu_elocators_parenthesized_journals_and_mixed_initials_first(self):
        refs = extract([
            'J.A. Davies et al.: Overview of solar wind\n'
            'Earlier work (Agarwal et al. 2026; Barnard & Owens 2022; Gopalswamy et al. 2015; '
            'Maddox et al. 2014; Reiss et al. 2019).\n',
            'J.A. Davies et al.: Overview of solar wind\nReferences\n'
            'Agarwal A., Mishra W., Owens M. J., 2026, Space Weather, 24, e2025SW004911\n'
            'Barnard L., Owens M., 2022, Frontiers in Physics, 10, 1005621\n'
            'Gopalswamy N., Yashiro S., Xie H., 2015, Journal of Geophysical Research (Space Physics), 120, 9221\n'
            'Maddox M. M., Wiegand C., 2014, in AGU Fall Meeting Abstracts. pp SM31A–4183\n'
            'Reiss M. A., MacNeice P. J., 2019, ApJS, 240, 35\n',
        ])
        self.assertEqual(
            [ref['label'] for ref in refs],
            ['Agarwal 2026', 'Barnard 2022', 'Gopalswamy 2015', 'Maddox 2014', 'Reiss 2019'],
        )
        self.assertNotIn('J.A. Davies', refs[3]['raw'])

        mixed = extract([
            'J.A. Davies et al.: Overview of solar wind\n'
            'Compare Smith (2015) and Kwon & Vourlidas (2017).\n',
            'J.A. Davies et al.: Overview of solar wind\nReferences\n'
            'Smith, A. B. (2015). Coronal shocks. J. Geophys. Res., 120, 100–110.\n',
            'J.A. Davies et al.: Overview of solar wind\n'
            'R.-Y. Kwon, A. Vourlidas, Density ratio, J. Space Weather Space Clim., 7, A1, 2017.\n',
        ])
        self.assertEqual([ref['label'] for ref in mixed], ['Smith 2015', 'Kwon 2017'])
        self.assertNotIn('J.A. Davies', mixed[0]['raw'])
        self.assertNotIn('J.A. Davies', mixed[1]['raw'])

    def test_unnumbered_full_first_name_ml_and_acl_lists_exclude_appendix(self):
        iclr = extract([
            'See Albergo & Vanden-Eijnden (2023), Austin et al. (2021), Ben Allal et al. (2025), '
            'Chang et al. (2022), Chen & Lipman (2024), Fritsch & Butland (1984), and T5x (2021).\n'
            'References\n'
            'T5x, 2021. URL https://github.com/googleresearch/t5x.\n'
            'Michael S. Albergo and Eric Vanden-Eijnden. Building normalizing flows with stochastic interpolants.\n'
            'In International Conference on Learning Representations, 2023. URL https://arxiv.org/abs/2209.15571.\n'
            'Jacob Austin, Daniel D. Johnson, and Rianne van den Berg. Structured denoising diffusion models.\n'
            'Advances in Neural Information Processing Systems, 34:17981–17993, 2021.\n'
            'Loubna Ben Allal, Anton Lozhkov, Elie Bakouch, and Thomas Wolf. SmolLM2: When smol goes big.\n'
            'In Second Conference on Language Modeling, 2025. URL https://arxiv.org/abs/2502.02737.\n'
            'Huiwen Chang, Han Zhang, Lu Jiang, Ce Liu, and William T. Freeman. Maskgit.\n'
            'In Proceedings of the IEEE/CVF conference on computer vision, 2022.\n'
            'Ricky T. Q. Chen and Yaron Lipman. Flow matching on general geometries. In ICLR, 2024.\n'
            'F. N. Fritsch and J. Butland. A method for constructing piecewise cubic interpolants.\n'
            'SIAM Journal on Scientific Computing, 5(2):300–304, 1984.\n'
            'A Background on Flow Matching\n'
            'We review the continuity equation in detail.\n'
        ])
        self.assertEqual(
            [ref['label'] for ref in iclr],
            ['T5x 2021', 'Albergo 2023', 'Austin 2021', 'Allal 2025', 'Chang 2022', 'Chen 2024', 'Fritsch 1984'],
        )
        self.assertNotIn('continuity equation', iclr[-1]['raw'])
        self.assertEqual([ref['citation_count'] for ref in iclr], [1] * 7)

        acl = extract([
            'Following Bahdanau et al. (2015), Blei et al. (2003), and Tan & Wan (2017).\nReferences\n'
            'Dzmitry Bahdanau, Kyunghyun Cho, and Yoshua Bengio. 2015. Neural machine translation. In ICLR.\n'
            'David M. Blei, Andrew Y. Ng, and Michael I. Jordan. 2003. Latent dirichlet allocation.\n'
            'Journal of Machine Learning Research, 3:993–1022.\n'
            'Jan-Willem van de Meent,Brooks Paige, and Frank Wood. 2015. Black-box inference. In AISTATS.\n'
            'Adji B. Dieng, Chong Wang, Jianfeng Gao, and John Paisley. 2017. TopicRNN. In ICLR.\n'
            'Jiwei Tan and Xiaojun Wan. 2017. Abstractive document summarization.\n'
            'In Proceedings of the 55th Annual Meeting of the ACL, pages 1171–1181.\n'
        ])
        self.assertEqual(
            [ref['label'] for ref in acl],
            ['Bahdanau 2015', 'Blei 2003', 'van de Meent 2015', 'Dieng 2017', 'Tan 2017'],
        )
        self.assertEqual(acl[0]['citation_count'], 1)
        self.assertEqual(acl[1]['citation_count'], 1)
        self.assertEqual(acl[4]['citation_count'], 1)


if __name__ == '__main__':
    unittest.main()
