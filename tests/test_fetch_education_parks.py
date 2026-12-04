import importlib.util
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "fetch_education_parks.py"
SPEC = importlib.util.spec_from_file_location("fetch_education_parks", SCRIPT)
edu = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(edu)


def element(osm_type, osm_id, lat, lon, **tags):
    el = {"type": osm_type, "id": osm_id, "tags": tags}
    if osm_type == "node":
        el.update(lat=lat, lon=lon)
    else:
        el["center"] = {"lat": lat, "lon": lon}
    return el


class EducationParksTests(unittest.TestCase):
    def test_maps_osm_tags_to_categories(self):
        result = {
            "elements": [
                element("node", 1, -33.44, -70.65, amenity="school", name="Liceo 1"),
                element("way", 2, -33.45, -70.66, amenity="university", name="U. de Chile"),
                element("node", 3, -33.46, -70.67, amenity="college", name="Inacap"),
                element("node", 4, -33.47, -70.68, amenity="kindergarten"),
                element("node", 5, -33.48, -70.69, amenity="library", name="Biblioteca"),
                {"type": "way", "id": 6, "tags": {"amenity": "school"}},
            ]
        }
        features = edu.collect(result, "amenity", edu.EDUCATION_CATEGORIES)
        self.assertEqual(
            [f["properties"]["categoria"] for f in features],
            ["colegio", "instituto", "jardin_infantil", "universidad"],
        )
        self.assertEqual(features[0]["geometry"]["coordinates"], [-70.65, -33.44])
        self.assertIsNone(features[2]["properties"]["nombre"])

    def test_deduplicates_the_same_named_place_nearby_preferring_polygons(self):
        result = {
            "elements": [
                element("node", 10, -33.4400, -70.6500, leisure="park", name="Parque Forestal"),
                element("way", 11, -33.4405, -70.6505, leisure="park", name="Parque Forestal"),
                # Same name, another comuna: kept.
                element("way", 12, -33.6000, -70.5800, leisure="park", name="Parque Forestal"),
            ]
        }
        features = edu.collect(result, "leisure", edu.PARK_CATEGORIES)
        self.assertEqual(sorted(f["properties"]["osm_id"] for f in features), [11, 12])

    def test_does_not_merge_unnamed_places(self):
        result = {
            "elements": [
                element("node", 20, -33.44, -70.65, amenity="kindergarten"),
                element("node", 21, -33.44, -70.65, amenity="kindergarten"),
            ]
        }
        self.assertEqual(len(edu.collect(result, "amenity", edu.EDUCATION_CATEGORIES)), 2)

    def test_distance(self):
        # 0.001° of latitude is about 111 m.
        self.assertAlmostEqual(edu.distance_meters((-70.65, -33.44), (-70.65, -33.441)), 111, delta=1)


if __name__ == "__main__":
    unittest.main()
