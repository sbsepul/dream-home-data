import importlib.util
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build_amenity_places_sql.py"
SPEC = importlib.util.spec_from_file_location("build_amenity_places_sql", SCRIPT)
loader = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(loader)


def feature(lng, lat, **properties):
    return {"type": "Feature", "properties": properties, "geometry": {"type": "Point", "coordinates": [lng, lat]}}


class AmenityPlacesSqlTests(unittest.TestCase):
    def test_uses_the_fixed_category_and_a_stable_identity_per_source(self):
        metro, _ = loader.rows_for(
            "metro_estaciones.geojson", {"features": [feature(-70.65, -33.44, nombre="Baquedano")]}, "v1"
        )
        health, _ = loader.rows_for(
            "salud.geojson",
            {
                "features": [
                    feature(-70.6, -33.4, nombre="CESFAM", codigo_establecimiento="109011"),
                    feature(-70.61, -33.41, nombre="Farmacia", osm_type="node", osm_id=7),
                ]
            },
            "v2",
        )
        self.assertEqual(
            metro, [("metro", "Baquedano", "metro_estaciones.geojson", "v1", "gtfs_dtpm", "Baquedano", -70.65, -33.44)]
        )
        self.assertEqual([row[4:6] for row in health], [("minsal_deis", "109011"), ("osm", "node/7")])

    def test_skips_invalid_points_unknown_categories_and_repeats(self):
        rows, skipped = loader.rows_for(
            "educacion.geojson",
            {
                "features": [
                    feature(-70.6, -33.4, categoria="colegio", nombre="Liceo", osm_type="node", osm_id=1),
                    feature(-70.6, -33.4, categoria="colegio", nombre="Liceo", osm_type="node", osm_id=1),
                    feature(-70.6, -33.4, categoria="biblioteca", osm_type="node", osm_id=2),
                    feature(-70.6, -33.4, categoria="colegio"),
                    {"properties": {"categoria": "colegio", "osm_type": "way", "osm_id": 3}, "geometry": None},
                    feature(-70.6, 123, categoria="universidad", osm_type="node", osm_id=4),
                ]
            },
            "v",
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(skipped, 5)

    def test_version_comes_from_the_manifest_or_the_file_hash(self):
        manifest = {"datasets": {"salud.geojson": {"version": "minsal:2026-08-14"}}}
        self.assertEqual(loader.dataset_version("salud.geojson", manifest, b"{}"), "minsal:2026-08-14")
        self.assertTrue(loader.dataset_version("malls.geojson", manifest, b"{}").startswith("sha256:"))

    def test_sql_replaces_each_dataset_in_one_transaction(self):
        rows = [("parque", None, "areas_verdes.geojson", "v", "osm", "way/1", -70.6, -33.4)]
        sql = loader.build_sql(rows, ["areas_verdes.geojson"], dry_run=False)
        self.assertIn("begin;", sql)
        self.assertIn("parque,,areas_verdes.geojson,v,osm,way/1,-70.6,-33.4\n\\.", sql)
        self.assertIn("delete from public.amenity_places where dataset in ('areas_verdes.geojson');", sql)
        self.assertTrue(sql.rstrip().endswith("commit;"))
        self.assertTrue(loader.build_sql(rows, ["areas_verdes.geojson"], dry_run=True).rstrip().endswith("rollback;"))


if __name__ == "__main__":
    unittest.main()
