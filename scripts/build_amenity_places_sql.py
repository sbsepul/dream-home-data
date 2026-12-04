#!/usr/bin/env python3
"""Genera el SQL que carga puntos de entorno en `public.amenity_places` de
Supabase (migración `20261201120000_create_amenity_places.sql` del repo web).

Qué se carga lo declara `sources/amenity_places.json`: tipos (`kinds`),
categorías y datasets. Un tipo o dataset nuevo es una entrada más en ese
archivo; el SQL crea o actualiza tipos y categorías antes de cargar puntos.

Formatos: GeoJSON de puntos o CSV con columnas `lat`, `lng` y las que nombre
el registro (`--file` permite cargar un archivo distinto al del registro, por
ejemplo una versión nueva bajada aparte).

Modos, por dataset y dentro de una sola transacción:
- `replace` (por defecto): el archivo es la foto completa. Se actualiza lo que
  cambió, se agrega lo nuevo y se borra lo que ya no viene. Los ids de las
  filas que siguen se conservan.
- `upsert`: el archivo trae sólo novedades. Se agrega o actualiza y no se borra
  nada.

`--dry-run` termina en ROLLBACK. Sin dependencias: el SQL lleva los datos en un
`COPY ... FROM STDIN` para `psql`.

Uso:
    python3 scripts/build_amenity_places_sql.py --dry-run > /tmp/amenity.sql
    psql "$SUPABASE_DB_URL" -v ON_ERROR_STOP=1 -f /tmp/amenity.sql
    python3 scripts/build_amenity_places_sql.py --only educacion.geojson \\
        --file educacion.geojson=/descargas/educacion-2027.geojson --mode replace
"""
import argparse
import csv
import hashlib
import io
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REGISTRY = ROOT / "sources" / "amenity_places.json"
CODE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
STAGING_COLUMNS = (
    "dataset",
    "category",
    "name",
    "country_code",
    "source",
    "source_ref",
    "attributes",
    "lng",
    "lat",
)


def sql_literal(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def load_registry(path: Path = REGISTRY) -> dict:
    registry = json.loads(path.read_text())
    kinds = {kind["code"] for kind in registry.get("kinds", [])}
    for item in registry.get("kinds", []) + registry.get("categories", []):
        if not CODE.match(item["code"]):
            raise ValueError(f"código inválido: {item['code']!r}")
    for category in registry.get("categories", []):
        if category["kind"] not in kinds:
            raise ValueError(f"la categoría {category['code']} apunta a un tipo desconocido")
    names = [dataset["name"] for dataset in registry.get("datasets", [])]
    if len(names) != len(set(names)):
        raise ValueError("hay datasets repetidos en el registro")
    return registry


def read_points(path: Path) -> list[tuple[dict, float, float]]:
    """(propiedades, lng, lat) de un GeoJSON de puntos o de un CSV con lat/lng."""
    if path.suffix.lower() == ".csv":
        points = []
        with path.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                try:
                    lng, lat = float(row.pop("lng")), float(row.pop("lat"))
                except (KeyError, TypeError, ValueError):
                    lng = lat = float("nan")
                points.append((row, lng, lat))
        return points
    payload = json.loads(path.read_text())
    points = []
    for feature in payload.get("features", []):
        geometry = feature.get("geometry") or {}
        coordinates = geometry.get("coordinates")
        if geometry.get("type") == "Point" and isinstance(coordinates, list) and len(coordinates) >= 2:
            try:
                points.append((feature.get("properties") or {}, float(coordinates[0]), float(coordinates[1])))
                continue
            except (TypeError, ValueError):
                pass
        points.append((feature.get("properties") or {}, float("nan"), float("nan")))
    return points


def identity(properties: dict, rules: list[dict]) -> tuple[str, str] | None:
    """Primera regla que da una identidad estable dentro de su fuente."""
    for rule in rules:
        if rule.get("osm"):
            if properties.get("osm_type") and properties.get("osm_id") not in (None, ""):
                return rule["source"], f"{properties['osm_type']}/{properties['osm_id']}"
        elif properties.get(rule["property"]) not in (None, ""):
            return rule["source"], str(properties[rule["property"]])
    return None


def rows_for(dataset: dict, points, categories: set[str]) -> tuple[list[tuple], dict[str, int]]:
    rows: list[tuple] = []
    seen: set[tuple[str, str, str]] = set()
    skipped = {"sin_punto": 0, "sin_categoria": 0, "sin_identidad": 0, "repetido": 0}
    for properties, lng, lat in points:
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            skipped["sin_punto"] += 1
            continue
        category = dataset.get("category") or properties.get(dataset.get("category_property", ""))
        if category not in categories:
            skipped["sin_categoria"] += 1
            continue
        ident = identity(properties, dataset["identity"])
        if ident is None:
            skipped["sin_identidad"] += 1
            continue
        key = (*ident, category)
        if key in seen:
            skipped["repetido"] += 1
            continue
        seen.add(key)
        name = str(properties.get(dataset.get("name_property", "nombre")) or "").strip() or None
        attributes = {
            key: properties[key]
            for key in dataset.get("attributes", [])
            if properties.get(key) not in (None, "")
        }
        rows.append(
            (
                dataset["name"],
                category,
                name,
                dataset.get("country_code", "CL"),
                *ident,
                json.dumps(attributes, ensure_ascii=False, sort_keys=True),
                lng,
                lat,
            )
        )
    return rows, skipped


def dataset_version(dataset: dict, manifest: dict, content: bytes) -> str:
    entry = manifest.get("datasets", {}).get(dataset["name"], {})
    return dataset.get("version") or entry.get("version") or f"sha256:{hashlib.sha256(content).hexdigest()[:12]}"


INSERT_BATCH = 500


def staging_rows_sql(rows: list[tuple], plain: bool) -> list[str]:
    """Staging data: a `COPY ... FROM STDIN` block for psql, or batched INSERTs for clients
    that only run plain SQL (e.g. `supabase db query --linked`)."""
    columns = ", ".join(STAGING_COLUMNS)
    if not plain:
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        for row in rows:
            writer.writerow(["" if value is None else value for value in row])
        return [
            f"copy amenity_places_staging ({columns}) from stdin with (format csv);",
            buffer.getvalue() + "\\.",
        ]
    statements = []
    for start in range(0, len(rows), INSERT_BATCH):
        values = ",\n  ".join(
            "(" + ", ".join(sql_literal(value) for value in row) + ")"
            for row in rows[start : start + INSERT_BATCH]
        )
        statements.append(f"insert into amenity_places_staging ({columns}) values\n  {values};")
    return statements


def build_sql(
    registry: dict, loads: list[dict], mode: str, dry_run: bool, plain: bool = False
) -> str:
    rows = [row for load in loads for row in load["rows"]]

    kinds = ",\n  ".join(
        f"({sql_literal(k['code'])}, {sql_literal(k['label'])}, {int(k.get('count_radius_m', 1000))})"
        for k in registry["kinds"]
    )
    categories = ",\n  ".join(
        f"({sql_literal(c['code'])}, {sql_literal(c['kind'])}, {sql_literal(c['label'])})"
        for c in registry["categories"]
    )
    datasets = ",\n  ".join(
        "("
        + ", ".join(
            sql_literal(v)
            for v in (
                load["name"],
                load["source"],
                load.get("license"),
                load["version"],
                load["checksum"],
            )
        )
        + ")"
        for load in loads
    )
    names = ", ".join(sql_literal(load["name"]) for load in loads)

    lines = [
        *([] if plain else ["\\set ON_ERROR_STOP on"]),
        "begin;",
        "insert into public.amenity_kinds (code, label, count_radius_m) values",
        f"  {kinds}",
        "on conflict (code) do update set label = excluded.label, count_radius_m = excluded.count_radius_m;",
        "insert into public.amenity_categories (code, kind, label) values",
        f"  {categories}",
        "on conflict (code) do update set kind = excluded.kind, label = excluded.label;",
        "create temp table amenity_places_staging (",
        "  dataset text, category text, name text, country_code text, source text,",
        "  source_ref text, attributes jsonb, lng double precision, lat double precision",
        ") on commit drop;",
        *staging_rows_sql(rows, plain),
        "insert into public.amenity_datasets (name, source, license, version, checksum_sha256) values",
        f"  {datasets}",
        "on conflict (name) do update set source = excluded.source, license = excluded.license,",
        "  version = excluded.version, checksum_sha256 = excluded.checksum_sha256, loaded_at = now();",
    ]
    if mode == "replace":
        lines += [
            "delete from public.amenity_places p",
            f"where p.dataset in ({names}) and not exists (",
            "  select 1 from amenity_places_staging s",
            "  where s.dataset = p.dataset and s.source = p.source",
            "    and s.source_ref = p.source_ref and s.category = p.category);",
        ]
    lines += [
        "insert into public.amenity_places",
        "  (dataset, category, kind, name, country_code, source, source_ref, attributes, location)",
        "select s.dataset, s.category, c.kind, nullif(s.name, ''), s.country_code, s.source,",
        "  s.source_ref, s.attributes,",
        "  extensions.st_setsrid(extensions.st_makepoint(s.lng, s.lat), 4326)::extensions.geography",
        "from amenity_places_staging s join public.amenity_categories c on c.code = s.category",
        "on conflict (dataset, source, source_ref, category) do update set",
        "  kind = excluded.kind, name = excluded.name, country_code = excluded.country_code,",
        "  attributes = excluded.attributes, location = excluded.location, updated_at = now()",
        "where (amenity_places.name, amenity_places.attributes, amenity_places.location::text,",
        "       amenity_places.kind, amenity_places.country_code)",
        "  is distinct from (excluded.name, excluded.attributes, excluded.location::text,",
        "       excluded.kind, excluded.country_code);",
        "update public.amenity_datasets d set row_count = (",
        "  select count(*) from public.amenity_places p where p.dataset = d.name)",
        f"where d.name in ({names});",
        "select d.name, d.version, d.row_count from public.amenity_datasets d",
        f"where d.name in ({names}) order by d.name;",
        "rollback;" if dry_run else "commit;",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--registry", type=Path, default=REGISTRY)
    parser.add_argument("--only", nargs="*", help="cargar sólo estos datasets del registro")
    parser.add_argument(
        "--file",
        action="append",
        default=[],
        metavar="DATASET=RUTA",
        help="leer un dataset desde otra ruta (p. ej. una versión nueva)",
    )
    parser.add_argument("--mode", choices=("replace", "upsert"), default="replace")
    parser.add_argument("--dry-run", action="store_true", help="terminar en ROLLBACK")
    parser.add_argument(
        "--plain",
        action="store_true",
        help="SQL sin comandos de psql (INSERT por lotes), p. ej. para supabase db query",
    )
    args = parser.parse_args()

    registry = load_registry(args.registry)
    overrides = dict(item.split("=", 1) for item in args.file)
    known = {dataset["name"] for dataset in registry["datasets"]}
    unknown = (set(args.only or []) | set(overrides)) - known
    if unknown:
        parser.error(f"datasets fuera del registro: {', '.join(sorted(unknown))}")

    manifest_path = ROOT / "data" / "processed" / "dataset-manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    categories = {category["code"] for category in registry["categories"]}

    loads = []
    for dataset in registry["datasets"]:
        if args.only and dataset["name"] not in args.only:
            continue
        path = Path(overrides.get(dataset["name"], ROOT / dataset["path"]))
        content = path.read_bytes()
        rows, skipped = rows_for(dataset, read_points(path), categories)
        version = dataset_version(dataset, manifest, content)
        loads.append(
            {
                **dataset,
                "rows": rows,
                "version": version,
                "checksum": hashlib.sha256(content).hexdigest(),
            }
        )
        dropped = ", ".join(f"{k} {v}" for k, v in skipped.items() if v) or "ninguno descartado"
        print(f"{dataset['name']}: {len(rows)} puntos ({dropped}) · {version}", file=sys.stderr)

    sys.stdout.write(build_sql(registry, loads, args.mode, args.dry_run, args.plain))


if __name__ == "__main__":
    main()
