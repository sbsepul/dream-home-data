#!/usr/bin/env python3
"""Descarga establecimientos educacionales y áreas verdes con nombre de la
Región Metropolitana desde OpenStreetMap (Overpass API) y los guarda como
GeoJSON de puntos en data/processed/.

- educacion.geojson: colegios, jardines infantiles, universidades e
  institutos (amenity=school|kindergarten|university|college).
- areas_verdes.geojson: parques y jardines con nombre (leisure=park|garden).
  Sin nombre suelen ser áreas comunes de condominios o bandejones.

Los polígonos se representan por su centro. OSM mapea a menudo el mismo
lugar dos veces (un punto y el polígono, o un campus y sus edificios); se
deduplican por categoría y nombre dentro de un radio corto.

Uso:
    python3 scripts/fetch_education_parks.py
"""
import hashlib
import importlib.util
import json
import math
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_POIS_SPEC = importlib.util.spec_from_file_location(
    "fetch_overpass_pois", Path(__file__).with_name("fetch_overpass_pois.py")
)
pois = importlib.util.module_from_spec(_POIS_SPEC)
assert _POIS_SPEC.loader is not None
_POIS_SPEC.loader.exec_module(pois)

RM_BBOX = pois.RM_BBOX
OVERPASS_URL = pois.OVERPASS_URL

EDUCATION_CATEGORIES = {
    "school": "colegio",
    "kindergarten": "jardin_infantil",
    "university": "universidad",
    "college": "instituto",
}
PARK_CATEGORIES = {"park": "parque", "garden": "jardin"}

# Un campus mapeado como polígono y además como edificios sueltos queda a
# pocos cientos de metros; dos colegios homónimos en comunas distintas, no.
DEDUP_RADIUS_METERS = {
    "colegio": 150,
    "jardin_infantil": 150,
    "universidad": 400,
    "instituto": 250,
    "parque": 300,
    "jardin": 150,
}

EDUCATION_QUERY = f"""
[out:json][timeout:120];
nwr["amenity"~"^(school|kindergarten|university|college)$"]{RM_BBOX};
out center tags;
"""

PARKS_QUERY = f"""
[out:json][timeout:120];
nwr["leisure"~"^(park|garden)$"]["name"]{RM_BBOX};
out center tags;
"""


def distance_meters(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Distancia haversine entre dos (lon, lat)."""
    lon1, lat1, lon2, lat2 = map(math.radians, (*a, *b))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * 6_371_000 * math.asin(min(1.0, math.sqrt(h)))


def element_to_point(el: dict, tag: str, categories: dict[str, str]) -> dict | None:
    tags = el.get("tags", {})
    categoria = categories.get(tags.get(tag, ""))
    center = pois.element_center(el)
    if not categoria or center is None:
        return None
    lon, lat = center
    properties = {
        "categoria": categoria,
        "nombre": (tags.get("name") or "").strip() or None,
        "osm_type": el.get("type"),
        "osm_id": el.get("id"),
    }
    if tags.get("operator"):
        properties["operador"] = tags["operator"]
    return {
        "type": "Feature",
        "properties": properties,
        "geometry": {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]},
    }


def _osm_rank(feature: dict) -> int:
    # Prefiere el polígono o la relación (centro real del recinto) sobre el pin.
    return {"relation": 0, "way": 1, "node": 2}.get(feature["properties"]["osm_type"], 3)


def deduplicate(features: list[dict]) -> list[dict]:
    """Deja un punto por (categoría, nombre) dentro del radio de su categoría.

    Los lugares sin nombre no se fusionan: no hay cómo saber si son el mismo.
    """
    kept: list[dict] = []
    by_key: dict[tuple[str, str], list[dict]] = {}
    for feature in sorted(features, key=_osm_rank):
        props = feature["properties"]
        name = props["nombre"]
        if not name:
            kept.append(feature)
            continue
        key = (props["categoria"], name.casefold())
        point = tuple(feature["geometry"]["coordinates"])
        radius = DEDUP_RADIUS_METERS[props["categoria"]]
        siblings = by_key.setdefault(key, [])
        if any(
            distance_meters(point, tuple(other["geometry"]["coordinates"])) <= radius
            for other in siblings
        ):
            continue
        siblings.append(feature)
        kept.append(feature)
    return sorted(kept, key=lambda f: (f["properties"]["categoria"], f["properties"]["osm_id"] or 0))


def collect(result: dict, tag: str, categories: dict[str, str]) -> list[dict]:
    features = [
        feature
        for el in result.get("elements", [])
        if (feature := element_to_point(el, tag, categories)) is not None
    ]
    return deduplicate(features)


def write_geojson(path: Path, features: list[dict]) -> None:
    fc = {"type": "FeatureCollection", "features": features}
    path.write_text(json.dumps(fc, ensure_ascii=False, separators=(",", ":")))


def update_manifest(out_dir: Path, filename: str, cobertura: str, limitaciones: list[str]) -> None:
    manifest_path = out_dir / "dataset-manifest.json"
    manifest: dict = {}
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text())
        except json.JSONDecodeError:
            manifest = {}
    manifest.setdefault("datasets", {})
    now = datetime.now(timezone.utc)
    manifest["datasets"][filename] = {
        "fuentes": [
            {
                "nombre": "OpenStreetMap (Overpass API)",
                "url_api": OVERPASS_URL,
                "licencia": "ODbL 1.0",
                "atribucion": "© OpenStreetMap contributors",
                "cobertura": cobertura,
            }
        ],
        "version": f"osm-overpass:{now.strftime('%Y-%m-%d')}",
        "checksum_sha256": hashlib.sha256((out_dir / filename).read_bytes()).hexdigest(),
        "generado_en": now.isoformat(),
        "limitaciones": limitaciones,
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")


def main() -> None:
    out_dir = ROOT / "data" / "processed"
    out_dir.mkdir(parents=True, exist_ok=True)

    print("consultando Overpass API (RM: establecimientos educacionales)...")
    education = collect(pois.fetch_overpass(EDUCATION_QUERY), "amenity", EDUCATION_CATEGORIES)
    write_geojson(out_dir / "educacion.geojson", education)
    update_manifest(
        out_dir,
        "educacion.geojson",
        "Región Metropolitana (bbox fijo, ver RM_BBOX en fetch_overpass_pois.py)",
        [
            "OpenStreetMap no distingue dependencia, matrícula ni resultados: para eso está el perfil escolar de MINEDUC (DH-040).",
            "Las sedes universitarias pueden aparecer como varios puntos si OSM las mapea con nombres distintos.",
        ],
    )
    print(f"data/processed/educacion.geojson: {len(education)} features")

    print("consultando Overpass API (RM: parques y jardines con nombre)...")
    parks = collect(pois.fetch_overpass(PARKS_QUERY), "leisure", PARK_CATEGORIES)
    write_geojson(out_dir / "areas_verdes.geojson", parks)
    update_manifest(
        out_dir,
        "areas_verdes.geojson",
        "Región Metropolitana (bbox fijo, ver RM_BBOX en fetch_overpass_pois.py)",
        [
            "Sólo áreas con nombre: las plazas sin nombre en OSM quedan fuera.",
            "Un parque grande se representa por su centro; la distancia a su borde puede ser menor.",
        ],
    )
    print(f"data/processed/areas_verdes.geojson: {len(parks)} features")


if __name__ == "__main__":
    main()
