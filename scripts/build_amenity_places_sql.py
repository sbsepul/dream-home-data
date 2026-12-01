#!/usr/bin/env python3
"""Genera el SQL que carga los puntos de entorno en la tabla
`public.amenity_places` de Supabase (migración
`20261201120000_create_amenity_places.sql` del repo web).

Cada dataset se reemplaza completo dentro de una sola transacción: se borran
sus filas y se insertan las nuevas, así una carga a medias nunca deja la tabla
mezclada. Con `--dry-run` la transacción termina en ROLLBACK para ensayar
contra producción sin cambiar nada.

No necesita dependencias: escribe un archivo para `psql`, que trae los datos
en un `COPY ... FROM STDIN`.

Uso:
    python3 scripts/build_amenity_places_sql.py > /tmp/amenity_places.sql
    psql "$SUPABASE_DB_URL" -v ON_ERROR_STOP=1 -f /tmp/amenity_places.sql
"""
import argparse
import csv
import hashlib
import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROCESSED = ROOT / "data" / "processed"

# Archivo -> categoría fija, o None si cada punto trae la suya en `categoria`.
DATASETS: dict[str, str | None] = {
    "metro_estaciones.geojson": "metro",
    "supermercados.geojson": "supermercado",
    "salud.geojson": "salud",
    "educacion.geojson": None,
    "areas_verdes.geojson": None,
}

CATEGORIES = {
    "metro",
    "supermercado",
    "salud",
    "colegio",
    "jardin_infantil",
    "universidad",
    "instituto",
    "parque",
    "jardin",
}

COLUMNS = ("category", "name", "dataset", "dataset_version", "source", "source_ref", "lng", "lat")


def dataset_version(filename: str, manifest: dict, content: bytes) -> str:
    entry = manifest.get("datasets", {}).get(filename, {})
    version = entry.get("version")
    return version or f"sha256:{hashlib.sha256(content).hexdigest()[:12]}"


def source_and_ref(filename: str, properties: dict) -> tuple[str, str] | None:
    """Identidad estable del punto dentro de su fuente."""
    if filename == "metro_estaciones.geojson":
        name = properties.get("nombre")
        return ("gtfs_dtpm", name) if name else None
    if properties.get("codigo_establecimiento"):
        return "minsal_deis", str(properties["codigo_establecimiento"])
    if properties.get("osm_type") and properties.get("osm_id") is not None:
        return "osm", f"{properties['osm_type']}/{properties['osm_id']}"
    return None


def rows_for(filename: str, payload: dict, version: str) -> tuple[list[tuple], int]:
    """Filas válidas y cuántos puntos se descartaron (sin identidad, categoría o punto)."""
    fixed = DATASETS[filename]
    rows: list[tuple] = []
    seen: set[tuple[str, str, str]] = set()
    skipped = 0
    for feature in payload.get("features", []):
        properties = feature.get("properties") or {}
        geometry = feature.get("geometry") or {}
        coordinates = geometry.get("coordinates")
        category = fixed or properties.get("categoria")
        identity = source_and_ref(filename, properties)
        if (
            geometry.get("type") != "Point"
            or not isinstance(coordinates, list)
            or len(coordinates) < 2
            or category not in CATEGORIES
            or identity is None
        ):
            skipped += 1
            continue
        key = (*identity, category)
        if key in seen:
            skipped += 1
            continue
        seen.add(key)
        lng, lat = float(coordinates[0]), float(coordinates[1])
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            skipped += 1
            continue
        name = (properties.get("nombre") or "").strip() or None
        rows.append((category, name, filename, version, *identity, lng, lat))
    return rows, skipped


def build_sql(rows: list[tuple], datasets: list[str], dry_run: bool) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    for row in rows:
        writer.writerow(["" if value is None else value for value in row])
    names = ", ".join(f"'{name}'" for name in datasets)
    return "\n".join(
        [
            "\\set ON_ERROR_STOP on",
            "begin;",
            "create temp table amenity_places_staging (",
            "  category text, name text, dataset text, dataset_version text,",
            "  source text, source_ref text, lng double precision, lat double precision",
            ") on commit drop;",
            f"copy amenity_places_staging ({', '.join(COLUMNS)}) from stdin with (format csv);",
            buffer.getvalue() + "\\.",
            f"delete from public.amenity_places where dataset in ({names});",
            "insert into public.amenity_places",
            "  (category, name, dataset, dataset_version, source, source_ref, location)",
            "select category, nullif(name, ''), dataset, dataset_version, source, source_ref,",
            "  extensions.st_setsrid(extensions.st_makepoint(lng, lat), 4326)::extensions.geography",
            "from amenity_places_staging;",
            "select dataset, category, count(*) from public.amenity_places",
            "  group by dataset, category order by dataset, category;",
            "rollback;" if dry_run else "commit;",
            "",
        ]
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="terminar en ROLLBACK")
    parser.add_argument(
        "--only", nargs="*", choices=sorted(DATASETS), help="cargar sólo estos archivos"
    )
    args = parser.parse_args()

    manifest_path = PROCESSED / "dataset-manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    selected = args.only or list(DATASETS)

    rows: list[tuple] = []
    for filename in selected:
        content = (PROCESSED / filename).read_bytes()
        version = dataset_version(filename, manifest, content)
        dataset_rows, skipped = rows_for(filename, json.loads(content), version)
        rows.extend(dataset_rows)
        print(f"{filename}: {len(dataset_rows)} filas, {skipped} descartadas ({version})", file=sys.stderr)

    sys.stdout.write(build_sql(rows, selected, args.dry_run))


if __name__ == "__main__":
    main()
