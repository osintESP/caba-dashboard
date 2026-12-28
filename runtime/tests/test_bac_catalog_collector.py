import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bac_catalog_collector as bcc  # noqa: E402


def _award(amount=None, currency='ARS', suppliers=None, status='active'):
    return {'status': status, 'suppliers': suppliers or [],
            'value': ({'amount': amount, 'currency': currency} if amount is not None else None)}


RELEASES = [
    {  # A: tecnología, proveedor con name directo en suppliers
        'date': '2026-02-01T00:00:00-03:00',
        'tender': {'title': 'Adquisición de licencias de software y notebooks para oficinas'},
        'parties': [],
        'awards': [_award(1_000_000, suppliers=[{'id': 'S1', 'name': 'Microsoft SRL'}])],
    },
    {  # B: NO debe clasificar como tecnología pese a contener "redes" (falso positivo ya conocido)
        'date': '2026-02-05T00:00:00-03:00',
        'tender': {'title': 'Ampliación de redes eléctricas en Parque Centenario'},
        'parties': [{'id': 'S2', 'name': 'Constructora Sur SA', 'roles': ['supplier']}],
        'awards': [_award(500_000, suppliers=[{'id': 'S2'}])],  # sin 'name' -> fallback a parties
    },
    {  # C: tecnología ("redes de datos" calificado); un award inválido (amount None) y otro válido
        'date': '2026-02-10T00:00:00-03:00',
        'tender': {'title': 'Servicio de conectividad y redes de datos para escuelas'},
        'parties': [],
        'awards': [
            _award(None, suppliers=[{'id': 'S1', 'name': 'Microsoft SRL'}]),
            _award(250_000, suppliers=[{'id': 'S1', 'name': 'Microsoft SRL'}]),
        ],
    },
]


class BacTenderIdTest(unittest.TestCase):
    """El campo 'id' de cada fila de bac_anual.csv arranca con el número de proceso propio
    de BAC (ej. '416-1192-LPU26-16-0' -> proceso '416-1192-LPU26'), mismo esquema que
    numero_proceso en bac_aperturas.json y que el sumario del Boletín cita como texto libre."""

    def test_extracts_leading_tender_id_dropping_renglon_and_parte(self):
        self.assertEqual(bcc.bac_tender_id('416-1192-LPU26-16-0'), '416-1192-LPU26')

    def test_uppercases_result(self):
        self.assertEqual(bcc.bac_tender_id('416-1192-lpu26-1-0'), '416-1192-LPU26')

    def test_returns_none_for_malformed_id(self):
        self.assertIsNone(bcc.bac_tender_id('not-an-id'))

    def test_returns_none_for_empty_or_none(self):
        self.assertIsNone(bcc.bac_tender_id(''))
        self.assertIsNone(bcc.bac_tender_id(None))

    def test_extracts_id_with_single_digit_organismo_code(self):
        # Bug real: Consejo de la Magistratura (código 2) y Lotería de la Ciudad (código 1)
        # usan un código de organismo de 1 dígito, no sólo 3-4 -verificado contra norms.json
        # real: 58 normas citan procesos con este esquema, todos invisibles antes del fix.
        self.assertEqual(bcc.bac_tender_id('2-0023-LPU26-1-0'), '2-0023-LPU26')


class ClassifyTechnologyTest(unittest.TestCase):
    def test_true_positive_software(self):
        self.assertTrue(bcc.classify_technology(RELEASES[0]['tender']))

    def test_false_positive_redes_electricas(self):
        self.assertFalse(bcc.classify_technology(RELEASES[1]['tender']))

    def test_true_positive_redes_de_datos_calificado(self):
        self.assertTrue(bcc.classify_technology(RELEASES[2]['tender']))

    def test_true_positive_computacion_budget_rubro(self):
        # Bug real: AGC + BINIT S.R.L., $478.5M en 2 contrataciones directas de "Programas de
        # computación-" (rubro presupuestario oficial de bac_anual.csv), invisibles porque
        # sólo se buscaba 'computador\w*' y no 'computación' -+80% sobre tech_ars reportado.
        self.assertTrue(bcc.classify_technology({'description': 'Programas de computación-'}))
        self.assertTrue(bcc.classify_technology({'description': 'Equipo para computación-'}))


class ResolveSupplierNamesTest(unittest.TestCase):
    def test_fallback_to_parties_when_name_missing(self):
        parties = bcc.index_parties(RELEASES[1])
        names = bcc.resolve_supplier_names(RELEASES[1]['awards'][0], parties)
        self.assertEqual(names, ['Constructora Sur SA'])

    def test_uses_direct_name_when_present(self):
        parties = bcc.index_parties(RELEASES[0])
        names = bcc.resolve_supplier_names(RELEASES[0]['awards'][0], parties)
        self.assertEqual(names, ['Microsoft SRL'])


class ProcessReleasesTest(unittest.TestCase):
    def test_aggregates_and_skips_invalid_amounts(self):
        stats = bcc.process_releases(RELEASES)
        self.assertEqual(stats['vendor_totals']['Microsoft SRL'], 1_250_000)
        self.assertEqual(stats['vendor_totals']['Constructora Sur SA'], 500_000)
        self.assertEqual(stats['awards_counted'], 3)  # el award con amount=None no cuenta
        self.assertAlmostEqual(stats['total_ars'], 1_750_000)

    def test_tech_amount_only_counts_tech_releases(self):
        stats = bcc.process_releases(RELEASES)
        self.assertEqual(stats['vendor_tech_totals']['Microsoft SRL'], 1_250_000)
        self.assertNotIn('Constructora Sur SA', stats['vendor_tech_totals'])

    def test_splits_amount_across_cosuppliers(self):
        release = {
            'date': '2026-02-15T00:00:00-03:00',
            'tender': {'title': 'Servicio de nube y ciberseguridad'},
            'parties': [],
            'awards': [_award(300_000, suppliers=[{'id': 'X', 'name': 'Vendor X'},
                                                   {'id': 'Y', 'name': 'Vendor Y'}])],
        }
        stats = bcc.process_releases([release])
        self.assertEqual(stats['vendor_totals']['Vendor X'], 150_000)
        self.assertEqual(stats['vendor_totals']['Vendor Y'], 150_000)

    def test_usd_without_rate_is_excluded_but_counted(self):
        # Sin cotización (o sin conversor) no se inventa un monto: se excluye, pero queda
        # contado en fx_excluded para que la UI y data_health_check lo hagan visible.
        release = {
            'date': '2026-02-20T00:00:00-03:00',
            'tender': {'title': 'Compra de equipamiento'},
            'parties': [],
            'awards': [_award(1000, currency='USD', suppliers=[{'id': 'Z', 'name': 'Vendor Z'}])],
        }
        stats = bcc.process_releases([release])
        self.assertNotIn('Vendor Z', stats['vendor_totals'])
        self.assertEqual(stats['currencies'], {'USD': 1})
        self.assertEqual(stats['total_ars'], 0)
        self.assertEqual(stats['fx_excluded'], {'USD': 1})

    def test_usd_award_converted_at_award_date_rate(self):
        # Caso real: la Agencia de Sistemas de Información adjudica casi todo en USD y antes
        # desaparecía de totales, rankings y señales.
        release = {
            'date': '2026-02-20T00:00:00-03:00',
            'id': '8056-0653-LPU26-1-0',
            'tender': {'id': '8056-0653-LPU26', 'title': 'Licencias de software', 'procuringEntity': {'name': 'AGENCIA SISTEMAS DE INFORMACION'},
                       'procurementMethod': 'open'},
            'parties': [],
            'awards': [_award(1000, currency='USD', suppliers=[{'id': 'Z', 'name': 'Vendor Z'}])],
        }
        stats = bcc.process_releases([release], usd_rate=lambda d: 1500.0 if str(d).startswith('2026-02-20') else None)
        self.assertEqual(stats['vendor_totals']['Vendor Z'], 1_500_000)
        self.assertEqual(stats['tech_ars'], 1_500_000)
        self.assertEqual(stats['fx_converted'], {'awards': 1, 'amount_usd': 1000, 'tech_amount_usd': 1000})
        self.assertEqual(stats['fx_excluded'], {})
        entry = bcc.build_tender_index(stats)['8056-0653-LPU26']
        self.assertEqual(entry['amount_ars'], 1_500_000)
        self.assertEqual(entry['amount_usd'], 1000)

    def test_cancelled_award_excluded(self):
        release = {
            'date': '2026-02-25T00:00:00-03:00',
            'tender': {'title': 'Compra de software'},
            'parties': [],
            'awards': [_award(1000, status='cancelled', suppliers=[{'id': 'W', 'name': 'Vendor W'}])],
        }
        stats = bcc.process_releases([release])
        self.assertEqual(stats['awards_counted'], 0)
        self.assertNotIn('Vendor W', stats['vendor_totals'])


def _tech_release(date, organismo, method, competitive, amount, vendor):
    return {
        'date': date,
        'tender': {'title': 'Adquisición de licencias de software',
                   'procuringEntity': {'name': organismo},
                   'procurementMethod': method, 'competitive': competitive},
        'parties': [],
        'awards': [_award(amount, suppliers=[{'id': vendor, 'name': vendor}])],
    }


class VendorRankingTechTest(unittest.TestCase):
    """Bug real visto en producción: el ranking general (vendor_ranking, ordenado por monto
    TOTAL) no tenía NINGÚN proveedor con gasto en tecnología en su top-20 -los proveedores
    más grandes de BAC son medicamentos/alimentos-, así que el panel "Top proveedores" del
    dashboard (que audita tecnología específicamente) mostraba puro ruido no-tech."""

    def test_tech_ranking_excludes_vendors_with_zero_tech_spend(self):
        releases = [
            _tech_release('2026-01-01T00:00:00-03:00', 'Ministerio X', 'open', True, 100, 'Vendor Tech'),
            {  # proveedor enorme pero sin ninguna compra de tecnología
                'date': '2026-01-02T00:00:00-03:00',
                'tender': {'title': 'Compra de medicamentos', 'procuringEntity': {'name': 'Hospital Y'}},
                'parties': [], 'awards': [_award(999_999_999, suppliers=[{'id': 'V2', 'name': 'Droguería Grande'}])],
            },
        ]
        stats = bcc.process_releases(releases)
        out = bcc.build_output(None, None, stats, 'ok', len(releases))
        tech_names = [v['name'] for v in out['vendor_ranking_tech']]
        general_names = [v['name'] for v in out['vendor_ranking']]
        self.assertIn('Vendor Tech', tech_names)
        self.assertNotIn('Droguería Grande', tech_names)
        # el ranking general sigue existiendo, con el proveedor grande como #1 (no se rompe nada)
        self.assertEqual(general_names[0], 'Droguería Grande')

    def test_tech_ranking_sorted_by_tech_amount_not_total_amount(self):
        releases = [
            _tech_release('2026-01-01T00:00:00-03:00', 'Ministerio X', 'open', True, 1_000, 'Vendor Chico Tech'),
            {
                'date': '2026-01-02T00:00:00-03:00',
                'tender': {'title': 'Compra de medicamentos', 'procuringEntity': {'name': 'Hospital Y'}},
                'parties': [], 'awards': [_award(500_000, suppliers=[{'id': 'V2', 'name': 'Droguería Mediana'}])],
            },
        ]
        stats = bcc.process_releases(releases)
        out = bcc.build_output(None, None, stats, 'ok', len(releases))
        self.assertEqual(out['vendor_ranking_tech'][0]['name'], 'Vendor Chico Tech')
        self.assertEqual(out['vendor_ranking'][0]['name'], 'Droguería Mediana')


class AuditSignalsTest(unittest.TestCase):
    """BAC no publica numberOfTenderers/tenderers (confirmado contra el dataset real:
    0 ocurrencias en 23.298 releases) -> 'competitive' es la única señal de competencia
    real disponible, y la mayoría de los procesos 'open' igual vienen en false."""

    def test_direct_or_limited_share_and_noncompetitive_open(self):
        releases = [
            _tech_release('2026-01-01T00:00:00-03:00', 'Ministerio X', 'direct', False, 100, 'Vendor A'),
            _tech_release('2026-01-02T00:00:00-03:00', 'Ministerio X', 'open', False, 300, 'Vendor A'),
            _tech_release('2026-01-03T00:00:00-03:00', 'Ministerio X', 'open', True, 600, 'Vendor B'),
        ]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        # tech_ars total = 1000; direct=100 -> 10%
        self.assertAlmostEqual(signals['direct_or_limited_share_pct'], 10.0)
        # el release 'open' + competitive=False (monto 300) es el caso de alerta
        self.assertEqual(signals['non_competitive_open_tenders']['count'], 1)
        self.assertAlmostEqual(signals['non_competitive_open_tenders']['amount_ars'], 300)

    def test_vendor_concentration_flags_high_share_above_floor(self):
        releases = [
            _tech_release('2026-01-01T00:00:00-03:00', 'Ministerio Y', 'open', True, 2_000_000, 'Vendor Dominante'),
            _tech_release('2026-01-02T00:00:00-03:00', 'Ministerio Y', 'open', True, 500_000, 'Vendor Chico'),
        ]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        row = next(c for c in signals['vendor_concentration_by_organismo'] if c['organismo'] == 'Ministerio Y')
        self.assertEqual(row['top_vendor'], 'Vendor Dominante')
        self.assertAlmostEqual(row['top_vendor_share_pct'], 80.0)
        self.assertTrue(row['high_concentration'])

    def test_low_volume_organismo_excluded_from_concentration(self):
        releases = [_tech_release('2026-01-01T00:00:00-03:00', 'Organismo Chico', 'direct', False, 5_000, 'Vendor Unico')]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        organismos = [c['organismo'] for c in signals['vendor_concentration_by_organismo']]
        self.assertNotIn('Organismo Chico', organismos)

    def test_no_cap_on_qualifying_organismos(self):
        # El frontend necesita poder buscar cualquier organismo del ranking del Boletín
        # acá (cruce por nombre), no sólo los primeros N por concentración.
        releases = [
            _tech_release(f'2026-01-{i:02d}T00:00:00-03:00', f'Organismo {i}', 'direct', False, 2_000_000, f'Vendor {i}')
            for i in range(1, 26)
        ]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        self.assertEqual(len(signals['vendor_concentration_by_organismo']), 25)


def _tech_release_with_tender_id(tender_id, date, organismo, method, competitive, amount, vendor):
    rel = _tech_release(date, organismo, method, competitive, amount, vendor)
    rel['tender']['id'] = tender_id
    return rel


class TenderIndexTest(unittest.TestCase):
    """Clave de cruce por EXPEDIENTE (no por organismo) entre el Boletín y BAC: el mismo
    número de proceso de BAC (ej. '416-1192-LPU26') puede aparecer en varios releases -uno
    por renglón real de la licitación-, así que el índice debe agregarlos bajo una sola
    entrada, no perderlos como filas sueltas."""

    def test_aggregates_multiple_renglones_of_the_same_tender(self):
        releases = [
            _tech_release_with_tender_id('416-1192-LPU26', '2026-01-01T00:00:00-03:00',
                                          'Ministerio X', 'open', True, 100_000, 'Vendor A'),
            _tech_release_with_tender_id('416-1192-LPU26', '2026-01-01T00:00:00-03:00',
                                          'Ministerio X', 'open', True, 50_000, 'Vendor B'),
        ]
        stats = bcc.process_releases(releases)
        index = bcc.build_tender_index(stats)
        self.assertIn('416-1192-LPU26', index)
        entry = index['416-1192-LPU26']
        self.assertAlmostEqual(entry['amount_ars'], 150_000)
        self.assertEqual(entry['awards_count'], 2)
        self.assertEqual(entry['suppliers'], ['Vendor A', 'Vendor B'])
        self.assertEqual(entry['organismo'], 'Ministerio X')

    def test_non_tech_tenders_are_excluded(self):
        release = {
            'date': '2026-01-01T00:00:00-03:00',
            'tender': {'id': '999-0001-LPU26', 'title': 'Ampliación de redes eléctricas',
                       'procuringEntity': {'name': 'Ministerio Y'}, 'procurementMethod': 'open',
                       'competitive': True},
            'parties': [], 'awards': [_award(1_000_000, suppliers=[{'id': 'V', 'name': 'Vendor Y'}])],
        }
        stats = bcc.process_releases([release])
        index = bcc.build_tender_index(stats)
        self.assertNotIn('999-0001-LPU26', index)

    def test_releases_without_a_tender_id_are_not_indexed(self):
        stats = bcc.process_releases(RELEASES)  # fixture releases have no 'id' set
        index = bcc.build_tender_index(stats)
        self.assertEqual(index, {})


class FractionationTest(unittest.TestCase):
    """Señal nueva: organismo+proveedor con varias adjudicaciones directas/limitadas
    repetidas en una ventana corta, como disparador de revisión de fraccionamiento."""

    def test_flags_repeated_direct_awards_within_window(self):
        releases = [
            _tech_release('2026-01-01T00:00:00-03:00', 'Ministerio Z', 'direct', False, 300_000, 'Vendor Repetido'),
            _tech_release('2026-01-20T00:00:00-03:00', 'Ministerio Z', 'direct', False, 300_000, 'Vendor Repetido'),
            _tech_release('2026-02-10T00:00:00-03:00', 'Ministerio Z', 'limited', False, 300_000, 'Vendor Repetido'),
        ]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        flags = signals['possible_fractionation']['awards']
        row = next(f for f in flags if f['organismo'] == 'Ministerio Z' and f['vendor'] == 'Vendor Repetido')
        self.assertEqual(row['awards_count'], 3)
        self.assertAlmostEqual(row['total_amount_ars'], 900_000)

    def test_does_not_flag_below_minimum_award_count(self):
        releases = [
            _tech_release('2026-01-01T00:00:00-03:00', 'Ministerio W', 'direct', False, 300_000, 'Vendor Unico'),
            _tech_release('2026-01-10T00:00:00-03:00', 'Ministerio W', 'direct', False, 300_000, 'Vendor Unico'),
        ]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        organismos = [f['organismo'] for f in signals['possible_fractionation']['awards']]
        self.assertNotIn('Ministerio W', organismos)

    def test_does_not_flag_awards_spread_beyond_window(self):
        releases = [
            _tech_release('2026-01-01T00:00:00-03:00', 'Ministerio V', 'direct', False, 300_000, 'Vendor Lento'),
            _tech_release('2026-04-01T00:00:00-03:00', 'Ministerio V', 'direct', False, 300_000, 'Vendor Lento'),
            _tech_release('2026-08-01T00:00:00-03:00', 'Ministerio V', 'direct', False, 300_000, 'Vendor Lento'),
        ]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        organismos = [f['organismo'] for f in signals['possible_fractionation']['awards']]
        self.assertNotIn('Ministerio V', organismos)

    def test_open_method_awards_are_not_counted(self):
        releases = [
            _tech_release('2026-01-01T00:00:00-03:00', 'Ministerio U', 'open', True, 300_000, 'Vendor Abierto')
            for _ in range(3)
        ]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        organismos = [f['organismo'] for f in signals['possible_fractionation']['awards']]
        self.assertNotIn('Ministerio U', organismos)

    def test_multiple_line_items_of_the_same_tender_count_as_one_award(self):
        # Bug real visto en producción (Museo de Arte Moderno + AP Supplier Group SA,
        # proceso 9625-0248-CME26): 3 renglones de UN MISMO proceso se contaban como 3
        # adjudicaciones directas distintas -las 4 flags que existían en bac_catalog.json
        # eran todas de este tipo, 0% de precisión-. Deben colapsar a 1 adjudicación real.
        def _rel(amount):
            r = _tech_release('2026-02-04T00:00:00-03:00', 'Museo de Arte Moderno', 'direct',
                               False, amount, 'AP Supplier Group SA')
            r['tender']['id'] = '9625-0248-CME26'
            return r
        releases = [_rel(247_000), _rel(1_371_000), _rel(2_241_000)]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        organismos = [f['organismo'] for f in signals['possible_fractionation']['awards']]
        self.assertNotIn('Museo de Arte Moderno', organismos)

    def test_awards_across_distinct_tenders_still_flag(self):
        # Contraparte del test anterior: 3 renglones de 3 PROCESOS distintos sí deben
        # seguir contando como 3 adjudicaciones (la señal no debe quedar ciega).
        def _rel(tender_id, day):
            r = _tech_release(f'2026-01-{day:02d}T00:00:00-03:00', 'Ministerio T', 'direct',
                               False, 300_000, 'Vendor Repetido')
            r['tender']['id'] = tender_id
            return r
        releases = [_rel('100-0001-CDI26', 1), _rel('100-0002-CDI26', 10), _rel('100-0003-CDI26', 20)]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        row = next(f for f in signals['possible_fractionation']['awards'] if f['organismo'] == 'Ministerio T')
        self.assertEqual(row['awards_count'], 3)


class RepeatWinnerTest(unittest.TestCase):
    """Señal nueva: mismo proveedor con adjudicaciones directas/limitadas en varios
    organismos distintos en poco tiempo — complementa possible_fractionation mirando
    la otra dimensión (mismo proveedor, muchos compradores, en vez de mismo comprador)."""

    def test_flags_vendor_winning_across_multiple_organismos_within_window(self):
        releases = [
            _tech_release('2026-01-01T00:00:00-03:00', 'Ministerio A', 'direct', False, 200_000, 'Vendor Ubicuo'),
            _tech_release('2026-01-15T00:00:00-03:00', 'Ministerio B', 'direct', False, 300_000, 'Vendor Ubicuo'),
            _tech_release('2026-02-01T00:00:00-03:00', 'Ministerio C', 'limited', False, 400_000, 'Vendor Ubicuo'),
        ]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        flags = signals['repeat_winner_across_organismos']['vendors']
        row = next(f for f in flags if f['vendor'] == 'Vendor Ubicuo')
        self.assertEqual(row['organismos_count'], 3)
        self.assertEqual(row['organismos'], ['Ministerio A', 'Ministerio B', 'Ministerio C'])
        self.assertAlmostEqual(row['total_amount_ars'], 900_000)

    def test_does_not_flag_below_minimum_organismo_count(self):
        releases = [
            _tech_release('2026-01-01T00:00:00-03:00', 'Ministerio A', 'direct', False, 200_000, 'Vendor Chico'),
            _tech_release('2026-01-15T00:00:00-03:00', 'Ministerio B', 'direct', False, 300_000, 'Vendor Chico'),
        ]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        vendors = [f['vendor'] for f in signals['repeat_winner_across_organismos']['vendors']]
        self.assertNotIn('Vendor Chico', vendors)

    def test_repeated_organismo_does_not_count_twice(self):
        # 3 adjudicaciones pero sólo 2 organismos distintos -> no debe alcanzar el mínimo.
        releases = [
            _tech_release('2026-01-01T00:00:00-03:00', 'Ministerio A', 'direct', False, 200_000, 'Vendor Repetido'),
            _tech_release('2026-01-10T00:00:00-03:00', 'Ministerio A', 'direct', False, 200_000, 'Vendor Repetido'),
            _tech_release('2026-01-20T00:00:00-03:00', 'Ministerio B', 'direct', False, 200_000, 'Vendor Repetido'),
        ]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        vendors = [f['vendor'] for f in signals['repeat_winner_across_organismos']['vendors']]
        self.assertNotIn('Vendor Repetido', vendors)

    def test_does_not_flag_awards_spread_beyond_window(self):
        releases = [
            _tech_release('2026-01-01T00:00:00-03:00', 'Ministerio A', 'direct', False, 200_000, 'Vendor Lento'),
            _tech_release('2026-04-01T00:00:00-03:00', 'Ministerio B', 'direct', False, 200_000, 'Vendor Lento'),
            _tech_release('2026-08-01T00:00:00-03:00', 'Ministerio C', 'direct', False, 200_000, 'Vendor Lento'),
        ]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        vendors = [f['vendor'] for f in signals['repeat_winner_across_organismos']['vendors']]
        self.assertNotIn('Vendor Lento', vendors)

    def test_open_method_awards_are_not_counted(self):
        releases = [
            _tech_release(f'2026-01-{i:02d}T00:00:00-03:00', f'Ministerio {i}', 'open', True, 200_000, 'Vendor Abierto')
            for i in range(1, 4)
        ]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        vendors = [f['vendor'] for f in signals['repeat_winner_across_organismos']['vendors']]
        self.assertNotIn('Vendor Abierto', vendors)


class RecurringPairsTest(unittest.TestCase):
    """Señal nueva: organismo+proveedor con adjudicaciones directas/limitadas repetidas SIN
    ventana de tiempo -a diferencia de possible_fractionation, que exige una ráfaga de 3+ en
    90 días-, para capturar una relación de largo plazo (posible renovación informal por vía
    directa) que una señal de ráfaga no puede ver."""

    def test_flags_pair_with_awards_spread_across_a_long_period(self):
        # 8 meses de diferencia -possible_fractionation NUNCA lo marcaría (excede 90 días),
        # pero acá sí, porque no hay ventana.
        releases = [
            _tech_release('2026-01-01T00:00:00-03:00', 'Ministerio Largo Plazo', 'direct', False, 200_000, 'Vendor Constante'),
            _tech_release('2026-08-15T00:00:00-03:00', 'Ministerio Largo Plazo', 'direct', False, 300_000, 'Vendor Constante'),
        ]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        pairs = signals['recurring_direct_pairs']['pairs']
        row = next(p for p in pairs if p['organismo'] == 'Ministerio Largo Plazo' and p['vendor'] == 'Vendor Constante')
        self.assertEqual(row['awards_count'], 2)
        self.assertAlmostEqual(row['total_amount_ars'], 500_000)
        self.assertEqual(row['date_from'], '2026-01-01')
        self.assertEqual(row['date_to'], '2026-08-15')

    def test_does_not_flag_single_award(self):
        releases = [_tech_release('2026-01-01T00:00:00-03:00', 'Ministerio Unico', 'direct', False, 200_000, 'Vendor Solitario')]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        organismos = [p['organismo'] for p in signals['recurring_direct_pairs']['pairs']]
        self.assertNotIn('Ministerio Unico', organismos)

    def test_open_method_awards_are_not_counted(self):
        releases = [
            _tech_release('2026-01-01T00:00:00-03:00', 'Ministerio Abierto', 'open', True, 200_000, 'Vendor Publico'),
            _tech_release('2026-03-01T00:00:00-03:00', 'Ministerio Abierto', 'open', True, 200_000, 'Vendor Publico'),
        ]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        organismos = [p['organismo'] for p in signals['recurring_direct_pairs']['pairs']]
        self.assertNotIn('Ministerio Abierto', organismos)

    def test_multiple_line_items_of_the_same_tender_do_not_count_as_recurring(self):
        # Mismo bug que en FractionationTest: 2 renglones de UN proceso no son 2
        # adjudicaciones separadas, no alcanzan RECURRING_PAIR_MIN_AWARDS (2 procesos).
        def _rel(amount):
            r = _tech_release('2026-02-04T00:00:00-03:00', 'Museo de Arte Moderno', 'direct',
                               False, amount, 'AP Supplier Group SA')
            r['tender']['id'] = '9625-0248-CME26'
            return r
        releases = [_rel(247_000), _rel(1_371_000)]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        organismos = [p['organismo'] for p in signals['recurring_direct_pairs']['pairs']]
        self.assertNotIn('Museo de Arte Moderno', organismos)

    def test_sorted_by_awards_count_descending(self):
        releases = [
            _tech_release('2026-01-01T00:00:00-03:00', 'Org A', 'direct', False, 100_000, 'Vendor A'),
            _tech_release('2026-02-01T00:00:00-03:00', 'Org A', 'direct', False, 100_000, 'Vendor A'),
            _tech_release('2026-01-01T00:00:00-03:00', 'Org B', 'direct', False, 100_000, 'Vendor B'),
            _tech_release('2026-02-01T00:00:00-03:00', 'Org B', 'direct', False, 100_000, 'Vendor B'),
            _tech_release('2026-03-01T00:00:00-03:00', 'Org B', 'direct', False, 100_000, 'Vendor B'),
        ]
        stats = bcc.process_releases(releases)
        signals = bcc.build_audit_signals(stats)
        pairs = signals['recurring_direct_pairs']['pairs']
        self.assertEqual(pairs[0]['organismo'], 'Org B')
        self.assertEqual(pairs[0]['awards_count'], 3)


class UnchangedDetectionTest(unittest.TestCase):
    def test_matches_on_etag(self):
        prev = {'url': 'https://cdn/x.json', 'etag': 'abc', 'collector_version': bcc.COLLECTOR_VERSION}
        fp = {'etag': 'abc', 'last_modified': None, 'content_length': None}
        self.assertTrue(bcc.unchanged(prev, 'https://cdn/x.json', fp))

    def test_stale_collector_version_forces_reprocess_even_with_matching_etag(self):
        # Bug: la fuente (bac_anual.csv) sólo cambia cada 2-3 meses -> sin este chequeo,
        # un fix al collector quedaba "mudo" hasta que la fuente externa decidiera cambiar,
        # en vez de aplicarse en la próxima corrida tras el deploy del fix.
        prev = {'url': 'https://cdn/x.json', 'etag': 'abc', 'collector_version': bcc.COLLECTOR_VERSION - 1}
        fp = {'etag': 'abc', 'last_modified': None, 'content_length': None}
        self.assertFalse(bcc.unchanged(prev, 'https://cdn/x.json', fp))

    def test_missing_collector_version_in_prev_state_forces_reprocess(self):
        prev = {'url': 'https://cdn/x.json', 'etag': 'abc'}
        fp = {'etag': 'abc', 'last_modified': None, 'content_length': None}
        self.assertFalse(bcc.unchanged(prev, 'https://cdn/x.json', fp))

    def test_different_etag_means_changed(self):
        prev = {'url': 'https://cdn/x.json', 'etag': 'abc'}
        fp = {'etag': 'def', 'last_modified': None, 'content_length': None}
        self.assertFalse(bcc.unchanged(prev, 'https://cdn/x.json', fp))

    def test_missing_signals_assumes_changed(self):
        prev = {'url': 'https://cdn/x.json'}
        fp = {'etag': None, 'last_modified': None, 'content_length': None}
        self.assertFalse(bcc.unchanged(prev, 'https://cdn/x.json', fp))

    def test_head_failure_assumes_changed(self):
        prev = {'url': 'https://cdn/x.json', 'etag': 'abc'}
        self.assertFalse(bcc.unchanged(prev, 'https://cdn/x.json', None))

    def test_different_url_assumes_changed(self):
        prev = {'url': 'https://cdn/old.json', 'etag': 'abc'}
        fp = {'etag': 'abc', 'last_modified': None, 'content_length': None}
        self.assertFalse(bcc.unchanged(prev, 'https://cdn/new.json', fp))


class FindResourceTest(unittest.TestCase):
    def test_matches_bac_anual_csv_among_decoys(self):
        # El nombre visible en CKAN no identifica el archivo de forma confiable
        # (el CSV real se llama "Buenos Aires Compras - Anual" en 'name'); el match real
        # depende de la URL, no del 'name'. Se prefiere el CSV al JSON homónimo: verificado
        # contra el CDN real que bac_anual.json sólo tiene datos de 2022 (obsoleto).
        result = {'resources': [
            {'id': '1', 'name': 'Buenos Aires Compras General', 'format': 'CSV',
             'url': 'https://cdn/.../bac.csv'},
            {'id': '2', 'name': 'Buenos Aires Compras - Anual', 'format': 'CSV',
             'url': 'https://cdn/.../bac_anual.csv'},
            {'id': '3', 'name': 'Buenos Aires Compras', 'format': 'JSON',
             'url': 'https://cdn/.../bac_anual.json'},
            {'id': '4', 'name': 'Metadatos de Open Contracting Partnership (XLSX)', 'format': 'XLSX',
             'url': 'https://cdn/.../Metadata_OCDS.xlsx'},
        ]}
        res = bcc.find_resource(result)
        self.assertEqual(res['id'], '2')

    def test_no_match_returns_none(self):
        result = {'resources': [{'id': '1', 'name': 'bac.csv', 'format': 'CSV', 'url': 'https://cdn/.../bac.csv'}]}
        self.assertIsNone(bcc.find_resource(result))


class ToFloatToBoolTest(unittest.TestCase):
    def test_to_float_valid(self):
        self.assertEqual(bcc._to_float('1234.5'), 1234.5)

    def test_to_float_empty_or_none(self):
        self.assertIsNone(bcc._to_float(''))
        self.assertIsNone(bcc._to_float(None))

    def test_to_float_invalid(self):
        self.assertIsNone(bcc._to_float('no-es-un-numero'))

    def test_to_bool(self):
        self.assertTrue(bcc._to_bool('True'))
        self.assertFalse(bcc._to_bool('False'))
        self.assertIsNone(bcc._to_bool(''))
        self.assertIsNone(bcc._to_bool(None))

    def test_to_bool_recognizes_other_common_casings(self):
        # Bug: sólo reconocía las cadenas exactas 'True'/'False'; cualquier otra
        # convención de casing/valor (ej. si BAC cambia a lowercase o a '1'/'0') se
        # perdía en silencio como None sin ningún error visible.
        self.assertTrue(bcc._to_bool('true'))
        self.assertTrue(bcc._to_bool('TRUE'))
        self.assertTrue(bcc._to_bool('1'))
        self.assertFalse(bcc._to_bool('false'))
        self.assertFalse(bcc._to_bool('0'))
        self.assertIsNone(bcc._to_bool('unknown'))


class CsvRowToReleaseTest(unittest.TestCase):
    def _row(self, **overrides):
        row = {
            'id': '416-1192-LPU26-1-0',
            'date': '2026-05-07T16:00:00-03:00',
            'tender/title': 'Adquisición de licencias de software',
            'tender/description': '',
            'tender/mainProcurementCategory': 'goods',
            'tender/procuringEntity/name': 'Ministerio de Salud',
            'tender/procurementMethod': 'open',
            'tender/competitive': 'False',
            'parties/0/id': 'CABA-UE-416',
            'parties/0/name': 'Ministerio de Salud',
            'awards/0/status': 'active',
            'awards/0/value/amount': '150000.5',
            'awards/0/value/currency': 'ARS',
            'awards/0/suppliers/0/id': '30-1-2',
            'awards/0/suppliers/0/name': 'Vendor SRL',
        }
        row.update(overrides)
        return row

    def test_full_row_maps_correctly(self):
        rel = bcc.csv_row_to_release(self._row())
        self.assertEqual(rel['date'], '2026-05-07T16:00:00-03:00')
        self.assertEqual(rel['tender']['id'], '416-1192-LPU26')
        self.assertEqual(rel['tender']['title'], 'Adquisición de licencias de software')
        self.assertEqual(rel['tender']['procuringEntity']['name'], 'Ministerio de Salud')
        self.assertIs(rel['tender']['competitive'], False)
        self.assertEqual(rel['awards'][0]['value'], {'amount': 150000.5, 'currency': 'ARS'})
        self.assertEqual(rel['awards'][0]['suppliers'], [{'id': '30-1-2', 'name': 'Vendor SRL'}])
        self.assertEqual(rel['parties'], [{'id': 'CABA-UE-416', 'name': 'Ministerio de Salud'}])

    def test_row_without_award_amount(self):
        rel = bcc.csv_row_to_release(self._row(**{'awards/0/value/amount': ''}))
        self.assertIsNone(rel['awards'][0]['value'])

    def test_row_with_unrecognized_competitive_value(self):
        rel = bcc.csv_row_to_release(self._row(**{'tender/competitive': ''}))
        self.assertIsNone(rel['tender']['competitive'])

    def test_row_feeds_process_releases_without_crashing(self):
        rel = bcc.csv_row_to_release(self._row())
        stats = bcc.process_releases([rel])
        self.assertEqual(stats['awards_counted'], 1)
        self.assertIn('Vendor SRL', stats['vendor_totals'])


def _bac_row(id_, award_id, item_id, amount, roles, name):
    return {
        'id': id_, 'date': '2026-02-04T13:00:00-03:00',
        'tender/title': 'Compra de equipamiento', 'tender/procuringEntity/name': 'Organismo X',
        'awards/0/id': award_id, 'awards/0/items/0/id': item_id, 'awards/0/status': 'active',
        'awards/0/value/amount': amount, 'awards/0/value/currency': 'ARS',
        'awards/0/suppliers/0/name': 'Proveedor Y', 'awards/0/suppliers/0/id': 'S1',
        'parties/0/name': name, 'parties/0/id': 'P1', 'parties/0/roles': roles,
    }


class DedupeCsvRowsTest(unittest.TestCase):
    """bac_anual.csv NO es una fila = una adjudicación: BAC emite una fila por cada
    combinación (renglón/ítem real, parte asociada). Confirmado contra el CSV real
    completo (24.911 filas -> 14.937 grupos reales, 0 inconsistencias de monto dentro
    de cada grupo con la clave usada acá) — estos fixtures replican los 3 patrones
    reales encontrados: duplicado simple comprador/proveedor, sub-ítems agrupados bajo
    un mismo renglón, y una orden de convenio marco con muchos organismos habilitados."""

    def test_simple_buyer_supplier_duplicate_collapses_to_one(self):
        # Caso real: Museo de Arte Moderno + AP Supplier Group SA, ítem único
        # duplicado en 2 filas (comprador + proveedor), mismo monto en ambas.
        rows = [
            _bac_row('9625-0248-CME26-1-0', '9625-0248-CME26', '13.01.002.0001.28-0',
                     '247000.0', 'buyer;procuringEntity', 'Museo de Arte Moderno'),
            _bac_row('9625-0248-CME26-1-1', '9625-0248-CME26', '13.01.002.0001.28-0',
                     '247000.0', 'supplier', 'Proveedor Y'),
        ]
        deduped = bcc.dedupe_csv_rows(rows)
        self.assertEqual(len(deduped), 1)

    def test_item_variants_repeating_the_award_amount_collapse_to_one(self):
        # Antes este caso real se tomaba como "2 ítems reales distintos". Verificado el
        # 31/10/2026 contra el CSV completo: 101-0066-LPU26 renglón 16 tiene variantes -0/-1/-2
        # con cantidades 4,23/4,25/5,55 y el MISMO monto 104.025.600 = 48 (cantidad total del
        # renglón) x 2.167.200: es el valor de la adjudicación repetido en cada entrega parcial.
        rows = [
            _bac_row('101-0066-LPU26-16-0', '101-0066-LPU26', '03.01.009.0001.1-0',
                     '104025600.0', 'supplier', 'Proveedor Y'),
            _bac_row('101-0066-LPU26-16-1', '101-0066-LPU26', '03.01.009.0001.1-0',
                     '104025600.0', 'procuringEntity', 'Organismo X'),
            _bac_row('101-0066-LPU26-16-3', '101-0066-LPU26', '03.01.009.0001.1-1',
                     '104025600.0', 'supplier', 'Proveedor Y'),
            _bac_row('101-0066-LPU26-16-4', '101-0066-LPU26', '03.01.009.0001.1-2',
                     '104025600.0', 'buyer', 'Organismo X'),
        ]
        deduped = bcc.dedupe_csv_rows(rows)
        self.assertEqual(len(deduped), 1)

    def test_sate911_variants_counted_once(self):
        # 3202-2041-LPU25 (SATE911): 6.005,76M repetido en 3 variantes del renglón 1.
        rows = [_bac_row(f'3202-2041-LPU25-1-{i}', '3202-2041-LPU25', f'13.02.004.0001.4-{v}',
                         '6005760000.0', 'supplier', 'SOFLEX SA') for i, v in ((0, 2), (3, 1), (6, 0))]
        self.assertEqual(len(bcc.dedupe_csv_rows(rows)), 1)

    def test_item_variants_with_different_amounts_are_kept(self):
        rows = [
            _bac_row('900-0001-LPU26-1-0', '900-0001-LPU26', '13.02.004.0001.4-0', '1000.0', 'supplier', 'A'),
            _bac_row('900-0001-LPU26-1-1', '900-0001-LPU26', '13.02.004.0001.4-1', '2500.0', 'supplier', 'A'),
        ]
        self.assertEqual(len(bcc.dedupe_csv_rows(rows)), 2)

    def test_same_item_in_different_renglones_is_kept(self):
        rows = [
            _bac_row('900-0001-LPU26-1-0', '900-0001-LPU26', '13.02.004.0001.4-0', '1000.0', 'supplier', 'A'),
            _bac_row('900-0001-LPU26-2-0', '900-0001-LPU26', '13.02.004.0001.4-0', '1000.0', 'supplier', 'A'),
        ]
        self.assertEqual(len(bcc.dedupe_csv_rows(rows)), 2)

    def test_framework_agreement_many_eligible_buyers_collapses_to_one(self):
        # Caso real: convenio marco con ~250 organismos habilitados listados como
        # 'parties/0' individuales, mismo award/ítem/monto en todas las filas.
        rows = [
            _bac_row(f'623-2113-LPU25-17-{i}', '623-2113-LPU25', '03.02.001.0082.6-0',
                     '162000.0', 'buyer', f'Organismo {i}')
            for i in range(20)
        ]
        deduped = bcc.dedupe_csv_rows(rows)
        self.assertEqual(len(deduped), 1)

    def test_rows_without_a_parseable_id_are_never_merged_together(self):
        rows = [
            _bac_row('', 'AwardA', 'ItemA', '1000', 'supplier', 'X'),
            _bac_row('', 'AwardA', 'ItemA', '1000', 'buyer', 'Y'),
        ]
        deduped = bcc.dedupe_csv_rows(rows)
        self.assertEqual(len(deduped), 2)

    def test_end_to_end_total_amount_not_doubled_after_parse(self):
        csv_text = (
            'id,date,tender/title,tender/procuringEntity/name,awards/0/id,'
            'awards/0/items/0/id,awards/0/status,awards/0/value/amount,'
            'awards/0/value/currency,awards/0/suppliers/0/name,awards/0/suppliers/0/id\r\n'
            '9625-1-0,2026-02-04T13:00:00-03:00,Compra de PCs,Museo X,9625,ITEM1,active,'
            '247000.0,ARS,Vendor Y,S1\r\n'
            '9625-1-1,2026-02-04T13:00:00-03:00,Compra de PCs,Museo X,9625,ITEM1,active,'
            '247000.0,ARS,Vendor Y,S1\r\n'
        )
        releases = bcc.parse_csv_releases(csv_text)
        self.assertEqual(len(releases), 1)
        stats = bcc.process_releases(releases)
        self.assertAlmostEqual(stats['total_ars'], 247000.0)


class ParseCsvReleasesTest(unittest.TestCase):
    def test_parses_valid_csv(self):
        csv_text = (
            'date,tender/title,tender/procuringEntity/name,awards/0/value/amount,'
            'awards/0/value/currency,awards/0/status,awards/0/suppliers/0/name\r\n'
            '2026-05-07T16:00:00-03:00,Compra de notebooks,Org A,100000,ARS,active,Vendor X\r\n'
        )
        releases = bcc.parse_csv_releases(csv_text)
        self.assertEqual(len(releases), 1)
        self.assertEqual(releases[0]['tender']['title'], 'Compra de notebooks')

    def test_missing_expected_columns_raises(self):
        with self.assertRaises(RuntimeError):
            bcc.parse_csv_releases('col_a,col_b\r\n1,2\r\n')


class MarkStaleTest(unittest.TestCase):
    """Bug: si ya existía un bac_catalog.json de una corrida OK previa, una falla
    posterior (resource_not_found/download_error) nunca actualizaba su 'status' -
    quedaba congelado en 'ok' para siempre aunque el pipeline siguiera fallando."""

    def setUp(self):
        import tempfile
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_out = bcc.OUT
        bcc.OUT = Path(self._tmpdir.name) / 'bac_catalog.json'

    def tearDown(self):
        bcc.OUT = self._orig_out
        self._tmpdir.cleanup()

    def test_existing_ok_output_status_flips_on_later_failure(self):
        bcc.write(bcc.OUT, {'status': 'ok', 'vendor_ranking': [{'name': 'Vendor A'}], 'audit_signals': {}})
        bcc._mark_stale(None, None, 'download_error', 'boom')
        updated = bcc.read(bcc.OUT)
        self.assertEqual(updated['status'], 'download_error')
        self.assertEqual(updated['last_error'], 'boom')
        # el último dato bueno conocido se conserva, no se pisa con datos vacíos
        self.assertEqual(updated['vendor_ranking'], [{'name': 'Vendor A'}])

    def test_creates_placeholder_when_no_prior_output_exists(self):
        bcc._mark_stale(None, None, 'resource_not_found')
        created = bcc.read(bcc.OUT)
        self.assertEqual(created['status'], 'resource_not_found')


class MarkCurrentTest(unittest.TestCase):
    """Bug real (22-28/12/2026): el CDN devolvió 503 el 22 y el 23/12 (download_error). Del 24/12 en
    adelante el HEAD respondió con la misma huella que la descarga OK del 18/12 (etag
    "501e61-e0f4820-662d5af8be140", bac_sync_state.json status 'unchanged'), pero bac_catalog.json
    siguió en 'download_error' porque la rama 'unchanged' de main() nunca lo tocaba. Ese status
    mostraba 'error' en el sitio y apagaba los controles de montos de data_health_check.py."""

    ETAG = '"501e61-e0f4820-662d5af8be140"'

    def setUp(self):
        import tempfile
        self._tmpdir = tempfile.TemporaryDirectory()
        tmp = Path(self._tmpdir.name)
        self._orig = (bcc.OUT, bcc.STATE, bcc.resolve_source, bcc.head_fingerprint)
        bcc.OUT, bcc.STATE = tmp / 'bac_catalog.json', tmp / 'bac_sync_state.json'
        url = 'https://cdn/bac_anual.csv'
        bcc.resolve_source = lambda prev_state, previous_out: (None, {'url': url}, None)
        bcc.head_fingerprint = lambda u: {'etag': self.ETAG}
        bcc.write(bcc.STATE, {'etag': self.ETAG, 'url': url, 'status': 'download_error', 'collector_version': bcc.COLLECTOR_VERSION,
                              'downloaded_at': '2026-12-18T12:37:53+00:00', 'error': '503 Server Error'})

    def tearDown(self):
        bcc.OUT, bcc.STATE, bcc.resolve_source, bcc.head_fingerprint = self._orig
        self._tmpdir.cleanup()

    def test_unchanged_run_clears_stale_download_error(self):
        bcc.write(bcc.OUT, {'status': 'download_error', 'last_error': '503 Server Error', 'collected_at': '2026-12-18T12:37:53+00:00',
                            'tender_index': {'3202-0526-LPU26': {'amount_ars': 17_503_680_000}}})
        bcc.main()
        out, state = bcc.read(bcc.OUT), bcc.read(bcc.STATE)
        self.assertEqual(out['status'], 'ok')
        self.assertNotIn('last_error', out)
        self.assertIn('last_check_status_at', out)
        self.assertEqual(out['tender_index'], {'3202-0526-LPU26': {'amount_ars': 17_503_680_000}})  # datos intactos
        self.assertEqual(state['status'], 'unchanged')
        self.assertNotIn('error', state)

    def test_unchanged_run_leaves_placeholder_without_data_as_is(self):
        bcc.write(bcc.OUT, {'status': 'download_error', 'tender_index': {}})
        bcc.main()
        self.assertEqual(bcc.read(bcc.OUT)['status'], 'download_error')


class TechCatalogTest(unittest.TestCase):
    # Issue #15: el catálogo de BAC detecta tecnología que las palabras clave no ven.
    def t(self, title, code=None):
        return {'title': title, 'items': [{'classification': {'id': code}}]}

    def test_catalog_only(self):
        # Caso real 2630-0747-CDI26: "Sist." no matchea ninguna regla, el catálogo sí.
        tender = self.t('Serv inst, implem e integración de Legajo Penitenciario, Sist. Mesa Única de Ayuda y SIRHU', '13.01.011.0001.1')
        self.assertEqual(bcc.tech_source(tender), 'catalogo')
        self.assertTrue(bcc.classify_technology(tender))

    def test_both_and_keyword_only(self):
        self.assertEqual(bcc.tech_source(self.t('Licencias de software', '13.02.004.0001.3')), 'palabra_clave+catalogo')
        self.assertEqual(bcc.tech_source(self.t('Licencias de software')), 'palabra_clave')

    def test_excluded_and_unrelated_codes(self):
        self.assertIsNone(bcc.tech_source(self.t('Hemoterapia - insumos', '13.01.003.0005.1')))  # tóner/insumos
        self.assertIsNone(bcc.tech_source(self.t('SIST. P/ESTAB. TRIPLANAR DE COSTILLA', '22.01.001.0001.1')))

    def test_csv_row_carries_catalog_code(self):
        rel = bcc.csv_row_to_release({'id': '2630-0747-CDI26-1-0', 'tender/title': 'x', 'tender/items/0/classification/id': '13.01.011.0001.1'})
        self.assertEqual(bcc.catalog_code(rel['tender']), '13.01.011.0001.1')


class ResolveSourceTest(unittest.TestCase):
    # 31/10/2026: la API de CKAN empezó a responder un desafío JS anti-bots (HTML) en vez de JSON.
    def test_api_blocked_falls_back_to_known_csv_url(self):
        import requests
        def blocked():
            raise requests.exceptions.JSONDecodeError('Expecting value', '<html>', 0)
        prev_state = {'url': 'https://cdn.buenosaires.gob.ar/x/bac_anual.csv'}
        prev_out = {'dataset': {'id': 'd1', 'title': 'BAC', 'organization': 'GCBA'}, 'resource': {'id': 'r1', 'format': 'CSV'}}
        result, resource, err = bcc.resolve_source(prev_state, prev_out, fetch=blocked)
        self.assertEqual(resource['url'], prev_state['url'])
        self.assertEqual(resource['id'], 'r1')
        self.assertEqual(result['organization'], {'title': 'GCBA'})
        self.assertIn('no disponible', err)

    def test_api_blocked_without_known_url_raises(self):
        import requests
        def blocked():
            raise requests.ConnectionError('down')
        with self.assertRaises(requests.ConnectionError):
            bcc.resolve_source({}, None, fetch=blocked)


if __name__ == '__main__':
    unittest.main()
