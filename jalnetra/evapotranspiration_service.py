"""Modelled reference and open-water ET for water points inside a KML polygon."""
from __future__ import annotations

import io
import math
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from html import escape
from statistics import fmean
from typing import Any

import ee
import requests
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter
from shapely.geometry import Point, Polygon
from shapely.prepared import prep

from .scene_dates import S2_COLLECTION, recent_window

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
ET0_VARIABLE = "et0_fao_evapotranspiration"
WATER_ET_FACTOR = 1.05
PAST_DAYS = 7
FORECAST_DAYS = 3  # Includes today.
SPACING_KM = 1.0
WATER_MASK_SCALE_M = 10
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_GRID_CANDIDATES = 20_000
MAX_WATER_POINTS = 1_000
BATCH_SIZE = 100

SamplePoint = tuple[str, float, float]  # Area name, longitude, latitude.


class NoWaterSamplesError(Exception):
    """The uploaded area has no water samples in the current mask."""


class EvapotranspirationSourceError(Exception):
    """An external provider could not supply usable data."""


def _read_polygons(upload: bytes) -> list[tuple[str, Polygon]]:
    if zipfile.is_zipfile(io.BytesIO(upload)):
        try:
            with zipfile.ZipFile(io.BytesIO(upload)) as archive:
                entries = [entry for entry in archive.infolist() if entry.filename.lower().endswith(".kml")]
                if not entries:
                    raise ValueError("The KMZ file does not contain a KML document.")
                entry = next((item for item in entries if item.filename.lower() == "doc.kml"), entries[0])
                if entry.file_size > MAX_UPLOAD_BYTES:
                    raise ValueError("The KML document inside the KMZ exceeds 10 MiB.")
                upload = archive.read(entry)
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
            raise ValueError("Could not read the KMZ file.") from exc

    try:
        root = ET.fromstring(upload)
    except ET.ParseError as exc:
        raise ValueError("Invalid KML document.") from exc

    def ring(boundary: ET.Element) -> list[tuple[float, float]]:
        text = boundary.findtext(".//{*}coordinates") or ""
        coordinates = []
        for token in text.split():
            fields = token.split(",")
            if len(fields) < 2:
                raise ValueError("Invalid longitude or latitude in KML polygon.")
            try:
                lon, lat = float(fields[0]), float(fields[1])
            except ValueError as exc:
                raise ValueError("Invalid longitude or latitude in KML polygon.") from exc
            if not (-180 <= lon <= 180 and -90 <= lat <= 90):
                raise ValueError("Longitude or latitude is outside the WGS84 bounds.")
            coordinates.append((lon, lat))
        if len(set(coordinates)) < 3:
            raise ValueError("Each KML polygon ring needs at least three distinct coordinates.")
        return coordinates

    polygons = []
    for placemark in root.iter():
        if placemark.tag.rsplit("}", 1)[-1] != "Placemark":
            continue
        name = (placemark.findtext("{*}name") or "").strip() or "ROI"
        for element in placemark.iterfind(".//{*}Polygon"):
            outer = element.find("{*}outerBoundaryIs")
            if outer is None:
                raise ValueError("A KML polygon is missing its outer boundary.")
            holes = [ring(inner) for inner in element.findall("{*}innerBoundaryIs")]
            polygon = Polygon(ring(outer), holes)
            if not polygon.is_valid:
                raise ValueError(f"Invalid KML polygon in {name}.")
            polygons.append((f"{name}_{len(polygons) + 1}", polygon))
    if not polygons:
        raise ValueError("No polygons found in the KML or KMZ file.")
    return polygons


def _sampling_grid(polygons: list[tuple[str, Polygon]]) -> list[SamplePoint]:
    samples = []
    grid_candidates = 0
    lat_step = SPACING_KM / 111.32
    for name, polygon in polygons:
        min_lon, min_lat, max_lon, max_lat = polygon.bounds
        vertices = polygon.exterior.coords
        mean_lat = fmean(lat for _, lat in vertices)
        lon_step = lat_step / math.cos(math.radians(mean_lat))
        columns = max(0, math.ceil((max_lon - min_lon) / lon_step - 0.5))
        rows = max(0, math.ceil((max_lat - min_lat) / lat_step - 0.5))
        grid_candidates += max(1, columns * rows)
        if grid_candidates > MAX_GRID_CANDIDATES:
            raise ValueError("The area is too large for the 1 km grid. Upload a smaller boundary.")

        prepared = prep(polygon)
        first_index = len(samples)
        if columns and rows:
            for row in range(rows):
                lat = round(min_lat + (row + 0.5) * lat_step, 6)
                for column in range(columns):
                    lon = round(min_lon + (column + 0.5) * lon_step, 6)
                    if prepared.contains(Point(lon, lat)):
                        samples.append((name, lon, lat))
        if len(samples) == first_index:
            center = Point(round(fmean(lon for lon, _ in vertices), 6), round(mean_lat, 6))
            if not prepared.contains(center):
                center = polygon.representative_point()
            samples.append((name, center.x, center.y))
    return samples


def _select_water_points(
    polygons: list[tuple[str, Polygon]], samples: list[SamplePoint], start: str, end: str
) -> list[SamplePoint]:
    rings = [
        [list(polygon.exterior.coords), *(list(hole.coords) for hole in polygon.interiors)]
        for _, polygon in polygons
    ]
    aoi = ee.Geometry.MultiPolygon(rings, geodesic=False)
    scenes = (
        ee.ImageCollection(S2_COLLECTION)
        .filterBounds(aoi)
        .filterDate(start, end)
        .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", 60))
    )
    if not scenes.limit(1).size().getInfo():
        raise NoWaterSamplesError("No qualifying Sentinel-2 scenes found in the water mask window.")

    def mask_clouds(image):
        scl = image.select("SCL")
        clear = scl.neq(3).And(scl.neq(8)).And(scl.neq(9)).And(scl.neq(10))
        return image.select(["B3", "B8"]).updateMask(clear)

    median = scenes.map(mask_clouds).median()
    water = median.normalizedDifference(["B3", "B8"]).gt(0).rename("water").clip(aoi)
    features = ee.FeatureCollection([
        ee.Feature(ee.Geometry.Point([lon, lat]), {"sample_index": index})
        for index, (_, lon, lat) in enumerate(samples)
    ])
    first_lon, first_lat = polygons[0][1].exterior.coords[0]
    zone = min(60, int((first_lon + 180) // 6) + 1)
    epsg = (32600 if first_lat >= 0 else 32700) + zone
    measured = water.reduceRegions(
        collection=features,
        reducer=ee.Reducer.first().setOutputs(["water"]),
        crs=f"EPSG:{epsg}",
        scale=WATER_MASK_SCALE_M,
    )
    indices = set(measured.filter(ee.Filter.eq("water", 1)).aggregate_array("sample_index").getInfo())
    return [point for index, point in enumerate(samples) if index in indices]


def _fetch_weather(session: requests.Session, points: list[SamplePoint]) -> list[dict[str, Any]]:
    params = {
        "latitude": ",".join(str(lat) for _, _, lat in points),
        "longitude": ",".join(str(lon) for _, lon, _ in points),
        "hourly": ET0_VARIABLE,
        "daily": ET0_VARIABLE,
        "past_days": PAST_DAYS,
        "forecast_days": FORECAST_DAYS,
        "timezone": "auto",
    }
    try:
        response = session.get(OPEN_METEO_URL, params=params, timeout=(10, 60))
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise EvapotranspirationSourceError("Could not retrieve ET0 from Open-Meteo.") from exc
    locations = data if isinstance(data, list) else [data]
    if len(locations) != len(points) or any(not isinstance(item, dict) for item in locations):
        raise EvapotranspirationSourceError("Open-Meteo returned an incomplete set of sample locations.")
    return locations


def _weather_rows(
    location: dict[str, Any], point_id: str, now_utc: datetime
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    try:
        offset = timedelta(seconds=location["utc_offset_seconds"])
        now_local = now_utc.astimezone(timezone(offset)).replace(tzinfo=None)
        start = datetime.fromisoformat(location["daily"]["time"][0])
        days = PAST_DAYS + FORECAST_DAYS
        hours = [start + timedelta(hours=index) for index in range(days * 24)]
        dates = [(start.date() + timedelta(days=index)).isoformat() for index in range(days)]
        hourly_times = [hour.isoformat(timespec="minutes") for hour in hours]
        hourly_values = location["hourly"][ET0_VARIABLE]
        daily_values = location["daily"][ET0_VARIABLE]
        if (
            location["daily"]["time"] != dates or location["hourly"]["time"] != hourly_times
            or len(daily_values) != len(dates) or len(hourly_values) != len(hours)
        ):
            raise ValueError("Unexpected ET0 timestamps or series length.")
        for value in (*hourly_values, *daily_values):
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
                raise ValueError("Invalid ET0 value.")
    except (IndexError, KeyError, TypeError, ValueError, OverflowError) as exc:
        raise EvapotranspirationSourceError("Open-Meteo returned invalid or incomplete hourly or daily ET0.") from exc

    hourly = [
        {
            "point": point_id,
            "datetime_local": timestamp,
            "ET0_mm": value,
            "water_ET_mm": None if value is None else value * WATER_ET_FACTOR,
            "type": "past" if hour <= now_local else "forecast",
        }
        for hour, timestamp, value in zip(hours, hourly_times, hourly_values)
    ]
    daily = [
        {
            "point": point_id,
            "date": day,
            "ET0_mm_day": value,
            "water_ET_mm_day": None if value is None else value * WATER_ET_FACTOR,
        }
        for day, value in zip(dates, daily_values)
    ]
    return hourly, daily


def _average_rows(series: list[list[dict[str, Any]]], et0_key: str, water_et_key: str) -> list[dict[str, Any]]:
    averages = []
    for rows in zip(*series):
        values = [row[et0_key] for row in rows if row[et0_key] is not None]
        et0 = fmean(values) if values else None
        average = {key: value for key, value in rows[0].items() if key != "point"}
        average.update({
            et0_key: et0,
            water_et_key: None if et0 is None else et0 * WATER_ET_FACTOR,
            "sample_count": len(values),
        })
        averages.append(average)
    return averages


def _monthly_water_loss(polygons: list[tuple[str, Polygon]]) -> list[dict[str, Any]]:
    """Calculate whole-ROI monthly ET and water-loss volume for the current year."""
    today = datetime.now(timezone.utc).date()
    year = today.year
    first_day = datetime(year, 1, 1).date()
    year_end = datetime(year, 12, 31).date()
    last_archive_day = min(today - timedelta(days=6), year_end)
    coordinates = list(polygons[0][1].exterior.coords)
    lon = fmean(point[0] for point in coordinates)
    lat = fmean(point[1] for point in coordinates)
    daily_et: dict[str, float] = {}

    def fetch_daily(url: str, params: dict[str, Any]) -> None:
        try:
            response = requests.get(url, params=params, timeout=(10, 120))
            response.raise_for_status()
            daily = response.json()["daily"]
            for day, value in zip(daily["time"], daily[ET0_VARIABLE]):
                if value is not None:
                    daily_et[day] = float(value)
        except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
            raise EvapotranspirationSourceError("Could not retrieve monthly ET0 from Open-Meteo.") from exc

    if last_archive_day >= first_day:
        fetch_daily(OPEN_METEO_ARCHIVE_URL, {
            "latitude": lat, "longitude": lon, "daily": ET0_VARIABLE,
            "start_date": first_day.isoformat(), "end_date": last_archive_day.isoformat(),
            "timezone": "auto",
        })
    if today - timedelta(days=7) <= year_end:
        forecast_days = max(1, min(16, (year_end - today).days + 1))
        fetch_daily(OPEN_METEO_URL, {
            "latitude": lat, "longitude": lon, "daily": ET0_VARIABLE,
            "past_days": 7, "forecast_days": forecast_days, "timezone": "auto",
        })

    rings = [
        [list(polygon.exterior.coords), *(list(hole.coords) for hole in polygon.interiors)]
        for _, polygon in polygons
    ]
    aoi = ee.Geometry.MultiPolygon(rings, geodesic=False)
    try:
        total_area = aoi.area(1).getInfo()
        areas: list[float | None] = []
        months: list[tuple[datetime, datetime]] = []
        for month_number in range(1, today.month + 1):
            start = datetime(year, month_number, 1).date()
            end = datetime(year + (month_number == 12), month_number % 12 + 1, 1).date()
            collection = (ee.ImageCollection(S2_COLLECTION).filterBounds(aoi)
                          .filterDate(start.isoformat(), end.isoformat()))
            area = None
            if collection.limit(1).size().getInfo():
                def mask_clouds(image: Any) -> Any:
                    scl = image.select("SCL")
                    clear = scl.neq(3).And(scl.neq(8)).And(scl.neq(9)).And(scl.neq(10))
                    return image.updateMask(clear)

                median = collection.map(mask_clouds).median()
                water = median.normalizedDifference(["B3", "B8"]).gt(0)
                image = (ee.Image.pixelArea().updateMask(water).rename("water")
                         .addBands(ee.Image.pixelArea().updateMask(median.select("B3").mask())
                                   .rename("valid")))
                values = image.reduceRegion(
                    reducer=ee.Reducer.sum(), geometry=aoi, scale=WATER_MASK_SCALE_M,
                    maxPixels=1e9,
                ).getInfo()
                valid = values.get("valid") or 0
                if valid >= 0.8 * total_area:
                    area = values.get("water") or 0.0
            areas.append(area)
            months.append((datetime(year, month_number, 1), datetime.combine(end, datetime.min.time())))
    except ee.EEException as exc:
        raise EvapotranspirationSourceError("Earth Engine could not calculate monthly water area.") from exc

    known = [index for index, area in enumerate(areas) if area is not None]
    if known:
        for index, area in enumerate(areas):
            if area is None:
                nearest = min(known, key=lambda known_index: abs(known_index - index))
                areas[index] = areas[nearest]

    rows = []
    for index, (start, end) in enumerate(months):
        values = [value for day, value in daily_et.items()
                  if start.date().isoformat() <= day < end.date().isoformat()]
        et0 = sum(values)
        water_et = et0 * WATER_ET_FACTOR
        water_area = areas[index]
        rows.append({
            "month": start.strftime("%b-%Y"), "days": len(values),
            "ET0_mm": round(et0, 3), "water_ET_mm": round(water_et, 3),
            "water_area_km2": None if water_area is None else round(water_area / 1_000_000, 3),
            "area_source": "Sentinel-2" if index in known else "ESTIMATED (cloud)",
            "water_loss_m3": None if water_area is None else round(water_et / 1000 * water_area, 3),
            "water_loss_MCM": None if water_area is None else round(water_et / 1000 * water_area / 1_000_000, 3),
        })
    total = {key: sum(row[key] or 0 for row in rows) for key in
             ("days", "ET0_mm", "water_ET_mm", "water_loss_m3", "water_loss_MCM")}
    rows.append({"month": "TOTAL", **{key: round(value, 3) if isinstance(value, float) else value
                                       for key, value in total.items()}})
    return rows


def _kml_with_boundaries(polygons: list[tuple[str, Polygon]]) -> tuple[ET.Element, ET.Element]:
    kml = ET.Element("kml", {"xmlns": "http://www.opengis.net/kml/2.2"})
    document = ET.SubElement(kml, "Document")
    ET.SubElement(document, "name").text = "Modelled evapotranspiration results"
    style = ET.SubElement(document, "Style", {"id": "boundary"})
    line_style = ET.SubElement(style, "LineStyle")
    ET.SubElement(line_style, "color").text = "ffffcc00"
    ET.SubElement(line_style, "width").text = "3"
    ET.SubElement(ET.SubElement(style, "PolyStyle"), "fill").text = "0"

    boundaries = ET.SubElement(document, "Folder")
    ET.SubElement(boundaries, "name").text = "Study area"
    for area, polygon in polygons:
        placemark = ET.SubElement(boundaries, "Placemark")
        ET.SubElement(placemark, "name").text = area
        ET.SubElement(placemark, "styleUrl").text = "#boundary"
        geometry = ET.SubElement(placemark, "Polygon")
        rings = [("outerBoundaryIs", polygon.exterior)]
        rings.extend(("innerBoundaryIs", hole) for hole in polygon.interiors)
        for tag, ring in rings:
            boundary = ET.SubElement(geometry, tag)
            linear_ring = ET.SubElement(boundary, "LinearRing")
            ET.SubElement(linear_ring, "coordinates").text = " ".join(f"{x},{y},0" for x, y in ring.coords)

    pins = ET.SubElement(document, "Folder")
    ET.SubElement(pins, "name").text = "Daily ET0 and WET0 results"
    return kml, pins


def _add_et_pin(
    pins: ET.Element, point: dict[str, Any], hourly: list[dict[str, Any]], today: dict[str, Any]
) -> None:
    def value_text(value: float | None, unit: str) -> str:
        if value is None:
            return "Unavailable"
        return f"{value:.4f}".rstrip("0").rstrip(".") + f" {unit}"

    latest = next((row for row in reversed(hourly) if row["type"] == "past"), {})
    daily_et0 = value_text(today["ET0_mm_day"], "mm/day")
    daily_water_et = value_text(today["water_ET_mm_day"], "mm/day")
    placemark = ET.SubElement(pins, "Placemark")
    ET.SubElement(placemark, "name").text = (
        f"{point['point']} | ET0 {daily_et0} | WET0 {daily_water_et}"
    )
    ET.SubElement(placemark, "description").text = "<br/>".join([
        f"Area: {escape(point['area'])}",
        "Source: Open-Meteo (modelled)",
        f"Time zone: {escape(point['timezone'])}",
        f"Latest hourly period ending: {latest.get('datetime_local', 'Unavailable')}",
        f"Hourly ET0: {value_text(latest.get('ET0_mm'), 'mm')}",
        f"Hourly WET0: {value_text(latest.get('water_ET_mm'), 'mm')}",
        f"Local date: {today['date']}",
        f"Full-day ET0: {daily_et0}",
        f"Full-day WET0: {daily_water_et}",
    ])
    attributes = {
        "point": point["point"],
        "timezone": point["timezone"],
        "datetime_local": latest.get("datetime_local"),
        "ET0_mm": latest.get("ET0_mm"),
        "water_ET_mm": latest.get("water_ET_mm"),
        "date": today["date"],
        "ET0_mm_day": today["ET0_mm_day"],
        "water_ET_mm_day": today["water_ET_mm_day"],
    }
    extended_data = ET.SubElement(placemark, "ExtendedData")
    for name, value in attributes.items():
        data = ET.SubElement(extended_data, "Data", {"name": name})
        ET.SubElement(data, "value").text = "" if value is None else str(value)

    marker = ET.SubElement(placemark, "Point")
    ET.SubElement(marker, "coordinates").text = f"{point['lon']},{point['lat']},0"


def build_evapotranspiration_excel(
    hourly: list[dict[str, Any]], daily: list[dict[str, Any]], monthly: list[dict[str, Any]]
) -> bytes:
    """Write hourly, daily, and whole-ROI monthly water-loss results to Excel."""
    workbook = Workbook(write_only=True)
    sheets = (
        ("Hourly_MODELLED", ("point", "datetime_local", "ET0_mm", "water_ET_mm", "type"), hourly),
        ("Daily_MODELLED", ("point", "date", "ET0_mm_day", "water_ET_mm_day"), daily),
        ("Monthly_Water_Loss", ("month", "days", "ET0_mm", "water_ET_mm", "water_area_km2",
                                "area_source", "water_loss_m3", "water_loss_MCM"), monthly),
    )
    header_font = Font(bold=True)
    header_alignment = Alignment(horizontal="center")
    for name, columns, rows in sheets:
        sheet = workbook.create_sheet(name)
        sheet.freeze_panes = "B2"
        headers = []
        for index, column in enumerate(columns, start=1):
            sheet.column_dimensions[get_column_letter(index)].width = 20
            header = WriteOnlyCell(sheet, value=column)
            header.font = header_font
            header.alignment = header_alignment
            headers.append(header)
        sheet.append(headers)

        has_hourly_timestamps = "datetime_local" in columns
        for row in rows:
            values = [row.get(column) for column in columns]
            if has_hourly_timestamps:
                timestamp = WriteOnlyCell(sheet, value=datetime.fromisoformat(values[1]))
                timestamp.number_format = "yyyy-mm-dd hh:mm:ss"
                values[1] = timestamp
            sheet.append(values)

    with io.BytesIO() as buffer:
        workbook.save(buffer)
        return buffer.getvalue()


def analyze_evapotranspiration(upload: bytes) -> dict[str, Any]:
    polygons = _read_polygons(upload)
    samples = _sampling_grid(polygons)
    start, end = recent_window()
    try:
        water_points = _select_water_points(polygons, samples, start, end)
    except ee.EEException as exc:
        raise EvapotranspirationSourceError("Earth Engine could not calculate the Sentinel-2 water mask.") from exc
    if not water_points:
        raise NoWaterSamplesError("No water was detected at the 1 km sample points inside the uploaded boundary.")
    if len(water_points) > MAX_WATER_POINTS:
        raise ValueError("More than 1,000 water sample points. Upload a smaller boundary.")

    points, hourly, daily = [], [], []
    series_by_window = defaultdict(list)
    kml, pins = _kml_with_boundaries(polygons)
    now_utc = datetime.now(timezone.utc)
    with requests.Session() as session:
        for index in range(0, len(water_points), BATCH_SIZE):
            batch = water_points[index:index + BATCH_SIZE]
            locations = _fetch_weather(session, batch)
            for point_number, ((area, lon, lat), location) in enumerate(zip(batch, locations), index + 1):
                point_id = f"P{point_number:03d}"
                point_hourly, point_daily = _weather_rows(location, point_id, now_utc)
                try:
                    point = {
                        "point": point_id,
                        "area": area,
                        "lat": lat,
                        "lon": lon,
                        "grid_lat": location["latitude"],
                        "grid_lon": location["longitude"],
                        "elevation_m": location.get("elevation"),
                        "timezone": location["timezone"],
                        "utc_offset_seconds": location["utc_offset_seconds"],
                    }
                    window = (point["timezone"], point["utc_offset_seconds"], point_daily[0]["date"])
                    series_by_window[window].append((point_hourly, point_daily))
                except (KeyError, TypeError) as exc:
                    raise EvapotranspirationSourceError("Open-Meteo returned invalid sample metadata.") from exc
                _add_et_pin(pins, point, point_hourly, point_daily[PAST_DAYS])
                points.append(point)
                hourly.extend(point_hourly)
                daily.extend(point_daily)

    area_average = []
    for (zone, offset, _), series in series_by_window.items():
        hourly_series, daily_series = zip(*series)
        days = daily_series[0]
        area_average.append({
            "timezone": zone,
            "utc_offset_seconds": offset,
            "start_date": days[0]["date"],
            "today": days[PAST_DAYS]["date"],
            "end_date": days[-1]["date"],
            "point_count": len(series),
            "hourly": _average_rows(hourly_series, "ET0_mm", "water_ET_mm"),
            "daily": _average_rows(daily_series, "ET0_mm_day", "water_ET_mm_day"),
        })

    monthly = _monthly_water_loss(polygons)

    return {
        "data_type": "modelled",
        "source": "Open-Meteo FAO-56 reference evapotranspiration",
        "water_et_factor": WATER_ET_FACTOR,
        "as_of_utc": now_utc.isoformat(),
        "sampling_spacing_km": SPACING_KM,
        "water_mask": {
            "source": S2_COLLECTION,
            "scale_m": WATER_MASK_SCALE_M,
            "start_date": start,
            "end_date_exclusive": end,
        },
        "point_count": len(points),
        "points": points,
        "hourly": hourly,
        "daily": daily,
        "monthly": monthly,
        "area_average": area_average,
        "kml_bytes": ET.tostring(kml, encoding="utf-8", xml_declaration=True),
    }
