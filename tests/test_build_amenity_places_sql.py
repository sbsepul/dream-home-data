import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build_amenity_places_sql.py"
SPEC = importlib.util.spec_from_file_location("build_amenity_places_sql", SCRIPT)
loader = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(loader)

CATEGORIES = {"metro", "salud", "colegio", "farmacia"}


def point(lng, lat, **properties):
    return (properties, lng, lat)


class RegistryTests(unittest.TestCase):
    def test_the_shipped_registry_is_consistent(self):
        registry = loader.load_registry()
        self.assertEqual({k["code"] for k in registry["kinds"]} >= {"metro", "school", "park"}, True)
        for dataset in registry["datasets"]:
            self.assertTrue((loader.ROOT / dataset["path"]).exists(), dataset["path"])

    def test_rejects_categories_of_unknown_kinds(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.json"
            path.write_text(
                json.dumps(
                    {
                        "kinds": [{"code": "metro", "label": "Metro"}],
                        "categories": [{"code": "gym", "kind": "sport", "label": "Gimnasio"}],
                        "datasets": [],
                    }
                )
            )
            with self.assertRaises(ValueError):
                loader.load_registry(path)


class RowsTests(unittest.TestCase):
    def test_identity_rules_apply_in_order_and_keep_listed_attributes(self):
        dataset = {
            "name": "salud.geojson",
            "category": "salud",
            "identity": [
                {"source": "minsal_deis", "property": "codigo_establecimiento"},
                {"source": "osm", "osm": True},
            ],
            "attributes": ["tiene_urgencia", "comuna"],
        }
        rows, skipped = loader.rows_for(
            dataset,
            [
                point(-70.6, -33.4, nombre="CESFAM", codigo_establecimiento="109011", tiene_urgencia=False, x=1),
                point(-70.61, -33.41, nombre="Farmacia", osm_type="node", osm_id=7),
            ],
            CATEGORIES,
        )
        self.assertEqual([row[4:6] for row in rows], [("minsal_deis", "109011"), ("osm", "node/7")])
        self.assertEqual(json.loads(rows[0][6]), {"tiene_urgencia": False})
        self.assertEqual(rows[0][3], "CL")
        self.assertEqual(sum(skipped.values()), 0)

    def test_counts_why_points_are_skipped(self):
        dataset = {
            "name": "educacion.geojson",
            "category_property": "categoria",
            "identity": [{"source": "osm", "osm": True}],
        }
        rows, skipped = loader.rows_for(
            dataset,
            [
                point(-70.6, -33.4, categoria="colegio", osm_type="node", osm_id=1),
                point(-70.6, -33.4, categoria="colegio", osm_type="node", osm_id=1),
                point(-70.6, -33.4, categoria="biblioteca", osm_type="node", osm_id=2),
                point(-70.6, -33.4, categoria="colegio"),
                point(float("nan"), float("nan"), categoria="colegio", osm_type="way", osm_id=3),
            ],
            CATEGORIES,
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            skipped, {"sin_punto": 1, "sin_categoria": 1, "sin_identidad": 1, "repetido": 1}
        )

    def test_reads_csv_with_lat_lng_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "farmacias.csv"
            path.write_text("ref,nombre,lat,lng\nF1,Cruz Verde,-33.44,-70.65\nF2,Sin punto,,\n")
            points = loader.read_points(path)
        dataset = {
            "name": "farmacias.csv",
            "category": "farmacia",
            "identity": [{"source": "propio", "property": "ref"}],
        }
        rows, skipped = loader.rows_for(dataset, points, CATEGORIES)
        self.assertEqual(rows[0][:6], ("farmacias.csv", "farmacia", "Cruz Verde", "CL", "propio", "F1"))
        self.assertEqual(skipped["sin_punto"], 1)


class SqlTests(unittest.TestCase):
    registry = {
        "kinds": [{"code": "park", "label": "Área verde", "count_radius_m": 800}],
        "categories": [{"code": "parque", "kind": "park", "label": "Parque"}],
    }
    load = {
        "name": "areas_verdes.geojson",
        "source": "OpenStreetMap",
        "license": "ODbL 1.0",
        "version": "v1",
        "checksum": "abc",
        "rows": [("areas_verdes.geojson", "parque", "O'Higgins", "CL", "osm", "way/1", "{}", -70.6, -33.4)],
    }

    def test_replace_removes_what_the_new_file_no_longer_has(self):
        sql = loader.build_sql(self.registry, [self.load], "replace", dry_run=False)
        self.assertIn("('park', 'Área verde', 800)", sql)
        self.assertIn("on conflict (code) do update set kind = excluded.kind", sql)
        self.assertIn("areas_verdes.geojson,parque,O'Higgins,CL,osm,way/1,{},-70.6,-33.4\n\\.", sql)
        self.assertIn("delete from public.amenity_places p", sql)
        self.assertIn("on conflict (dataset, source, source_ref, category) do update", sql)
        self.assertTrue(sql.rstrip().endswith("commit;"))

    def test_plain_sql_uses_batched_inserts_without_psql_commands(self):
        sql = loader.build_sql(self.registry, [self.load], "replace", dry_run=False, plain=True)
        self.assertNotIn("\\set", sql)
        self.assertNotIn("from stdin", sql)
        self.assertIn(
            "insert into amenity_places_staging (dataset, category, name, country_code, source, "
            "source_ref, attributes, lng, lat) values\n  ('areas_verdes.geojson', 'parque', "
            "'O''Higgins', 'CL', 'osm', 'way/1', '{}', -70.6, -33.4);",
            sql,
        )

    def test_upsert_never_deletes_and_dry_run_rolls_back(self):
        sql = loader.build_sql(self.registry, [self.load], "upsert", dry_run=True)
        self.assertNotIn("delete from public.amenity_places", sql)
        self.assertTrue(sql.rstrip().endswith("rollback;"))


if __name__ == "__main__":
    unittest.main()
