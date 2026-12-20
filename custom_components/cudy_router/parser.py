"""Helper methods to parse HTML returned by Cudy routers"""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
from datetime import datetime
from typing import Any, Tuple

from dateutil.relativedelta import relativedelta

from .bs4_compat import BeautifulSoup
from .const import SECTION_DETAILED, SECTION_DEVICE_LIST
from .device_tracking import configured_device_values

_LOGGER = logging.getLogger(__name__)

_UP_RE = re.compile(r"up[:\s]+([\d.]+)\s*([kmg]?bps)", re.IGNORECASE)
_DOWN_RE = re.compile(r"down[:\s]+([\d.]+)\s*([kmg]?bps)", re.IGNORECASE)
_MAC_RE = re.compile(r"(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}", re.IGNORECASE)
_IP_RE = re.compile(r"(?:\d{1,3}\.){3}\d{1,3}")
_SMS_MODAL_HEADER_RE = re.compile(r"^(From|To|Von|An):\s*(.*?)\s*\(([^()]*)\)\s*$")


def _clean_cell_strings(element: Any) -> list[str]:
    """Extract normalized text chunks from a table cell."""
    parts: list[str] = []
    for text in element.stripped_strings:
        normalized = text.strip()
        if not normalized or normalized in parts:
            continue
        parts.append(normalized)
    return parts


def _hidden_input_value(element: Any, name_suffix: str) -> str | None:
    """Extract a hidden input value by trailing field name."""
    preferred_hidden = element.find(
        "input",
        attrs={
            "type": "hidden",
            "name": re.compile(rf"^cbid\..*\.{re.escape(name_suffix)}$"),
        },
    )
    if preferred_hidden is not None:
        return preferred_hidden.get("value")

    hidden = element.find(
        "input",
        attrs={
            "type": "hidden",
            "name": re.compile(rf"{re.escape(name_suffix)}$"),
        },
    )
    if hidden is None:
        return None
    return hidden.get("value")


def _parse_device_speed_pair(cell_text: str) -> tuple[float | None, float | None]:
    """Parse upload/download speeds from mixed text."""
    upload = None
    download = None

    upload_match = _UP_RE.search(cell_text)
    if upload_match:
        upload = parse_speed(f"{upload_match.group(1)} {upload_match.group(2)}")

    download_match = _DOWN_RE.search(cell_text)
    if download_match:
        download = parse_speed(f"{download_match.group(1)} {download_match.group(2)}")

    return upload, download


def _hidden_input_bool(columns: list[Any], name_suffix: str) -> bool | None:
    """Read a 0/1 hidden input value from any column in the row."""
    for column in columns:
        value = _hidden_input_value(column, name_suffix)
        if value is not None:
            return value == "1"
    return None


def _normalized_device_key_part(value: str | None) -> str:
    """Normalize a device identifier fragment for dedupe keys."""
    normalized = (value or "").strip().lower()
    candidate_mac = normalized.replace("-", ":")
    if _MAC_RE.fullmatch(candidate_mac):
        return candidate_mac.replace(":", "")
    return normalized


def _device_identity_key(device: dict[str, Any]) -> tuple[str, str]:
    """Build a normalized identity key for a connected-device row."""
    return (
        _normalized_device_key_part(device.get("mac")),
        _normalized_device_key_part(device.get("ip")),
    )


def _device_row_from_modern_columns(columns: list[Any]) -> dict[str, Any] | None:
    """Parse a newer Cudy connected-device table layout."""
    if len(columns) < 6:
        return None
    # The RE1800 places IP/MAC in column four. The legacy pass already read it.
    if columns[3].select_one("div[id$='-ipmac'] p.visible-xs") is not None:
        return None

    host_parts = _clean_cell_strings(columns[1])
    ip_mac_parts = _clean_cell_strings(columns[4])
    speed_text = " ".join(_clean_cell_strings(columns[5]))

    hostname = host_parts[0] if host_parts else None
    connection_type = host_parts[1] if len(host_parts) > 1 else None
    ip_address = next((part for part in ip_mac_parts if _IP_RE.fullmatch(part)), None)
    mac_address = next((part for part in ip_mac_parts if _MAC_RE.fullmatch(part)), None)
    upload_speed, download_speed = _parse_device_speed_pair(speed_text)
    signal = " ".join(_clean_cell_strings(columns[6])) if len(columns) > 6 else None
    online_time = " ".join(_clean_cell_strings(columns[7])) if len(columns) > 7 else None

    if not (hostname or ip_address or mac_address):
        return None

    return {
        "hostname": hostname,
        "ip": ip_address,
        "mac": mac_address,
        "up_speed": upload_speed,
        "down_speed": download_speed,
        "connection_type": connection_type,
        "signal": signal,
        "online_time": online_time,
        "internet": _hidden_input_bool(columns, "internet"),
        "dnsfilter": _hidden_input_bool(columns, "dnsfilter"),
        "vpn": _hidden_input_bool(columns, "vpn"),
    }


def _normalize_device_lookup(value: str | None) -> str:
    """Normalize user/device identifiers for matching."""
    normalized = (value or "").strip().lower()
    if _MAC_RE.fullmatch(normalized.replace("-", ":")):
        return normalized.replace(":", "").replace("-", "")
    return normalized


def add_unique(data: dict[str, Any], key: str, value: Any):
    """Adds a new entry with unique ID"""

    i = 1
    unique_key = key
    while data.get(unique_key):
        i += 1
        unique_key = f"{key}{i}"
    data[unique_key] = value


def parse_tables(input_html: str) -> dict[str, Any]:
    """Parses an HTML table extracting key-value pairs"""

    data: dict[str, str] = {}
    soup = BeautifulSoup(input_html, "html.parser")
    tables = soup.find_all("table")
    for table in tables:
        for row in table.find_all("tr"):
            # Try pattern 1: td p.visible-xs (common in older/some firmware)
            cols = row.css.select("td p.visible-xs")
            row_data: list[str] = []
            for col in cols:
                stripped_text = col.text.strip()
                if stripped_text:
                    row_data.append(stripped_text)

            # Try pattern 2: direct td elements (common in newer firmware)
            if len(row_data) < 2:
                row_data = []
                tds = row.find_all("td")
                for td in tds:
                    # Check for nested p or span elements first
                    inner = td.find("p") or td.find("span")
                    if inner:
                        text = inner.text.strip()
                    else:
                        text = td.text.strip()
                    if text:
                        row_data.append(text)

            # Try pattern 3: th/td pairs (label in th, value in td)
            if len(row_data) < 2:
                th = row.find("th")
                td = row.find("td")
                if th and td:
                    th_text = th.text.strip()
                    td_text = td.text.strip()
                    if th_text:
                        row_data = [th_text, td_text]

            if len(row_data) > 1:
                add_unique(data, row_data[0], re.sub("[\n]", "", row_data[1]))
            elif len(row_data) == 1:
                add_unique(data, row_data[0], "")

    # Also try to parse div-based layouts (some status pages use divs instead of tables)
    for div in soup.find_all("div", class_=re.compile(r"row|item|info")):
        label_elem = div.find(class_=re.compile(r"label|key|name|title"))
        value_elem = div.find(class_=re.compile(r"value|data|content"))
        if label_elem and value_elem:
            label = label_elem.text.strip()
            value = value_elem.text.strip()
            if label and label not in data:
                add_unique(data, label, re.sub("[\n]", "", value))

    if data:
        _LOGGER.debug("Parsed table data keys: %s", list(data.keys()))
    return data


def parse_speed(input_string: str) -> float:
    """Parses transfer speed as megabits per second"""

    if not input_string:
        return None
    if input_string.lower().endswith(" kbps"):
        return round(float(input_string.split(" ")[0]) / 1024, 2)
    if input_string.lower().endswith(" mbps"):
        return float(input_string.split(" ")[0])
    if input_string.lower().endswith(" gbps"):
        return float(input_string.split(" ")[0]) * 1024
    if input_string.lower().endswith(" bps"):
        return round(float(input_string.split(" ")[0]) / 1024 / 1024, 2)
    return 0


def get_all_devices(input_html: str) -> dict[str, Any]:
    """Parses an HTML table extracting key-value pairs"""
    devices: list[dict[str, Any]] = []
    device_index: dict[tuple[str, str], int] = {}
    soup = BeautifulSoup(input_html, "html.parser")
    for br_element in soup.find_all("br"):
        br_element.replace_with("\n" + br_element.text)
    tables = soup.find_all("table")
    for table in tables:
        for row in table.find_all("tr"):
            ip, mac, up_speed, down_speed, hostname = [None, None, None, None, None]
            connection_type, signal, online_time = [None, None, None]
            columns = row.find_all("td")
            cols = row.css.select("td div")
            for col in cols:
                div_id = col.attrs.get("id")
                content_element = col.css.select_one("p.visible-xs")
                if not div_id or not content_element:
                    continue
                content = content_element.text.strip()
                if "\n" in content:
                    if div_id.endswith("ipmac"):
                        ip, mac = [x.strip() for x in content.split("\n")]
                    if div_id.endswith("speed"):
                        up_speed, down_speed = [x.strip() for x in content.split("\n")]
                    if div_id.endswith("hostname"):
                        hostname_parts = [part.strip() for part in content.split("\n") if part.strip()]
                        hostname = hostname_parts[0] if hostname_parts else None
                        connection_type = hostname_parts[1] if len(hostname_parts) > 1 else None
                elif div_id.endswith("hostname"):
                    hostname = content
                elif div_id.endswith("-iface"):
                    connection_type = content
                elif div_id.endswith("signal"):
                    signal = content
                elif div_id.endswith("online"):
                    online_time = content
            if mac or ip:
                device = {
                    "hostname": hostname,
                    "ip": ip,
                    "mac": mac,
                    "up_speed": parse_speed(up_speed),
                    "down_speed": parse_speed(down_speed),
                    "connection_type": connection_type,
                    "signal": signal,
                    "online_time": online_time,
                    "internet": _hidden_input_bool(columns, "internet"),
                    "dnsfilter": _hidden_input_bool(columns, "dnsfilter"),
                    "vpn": _hidden_input_bool(columns, "vpn"),
                }
                device_key = _device_identity_key(device)
                if device_key in device_index:
                    existing = devices[device_index[device_key]]
                    for key, value in device.items():
                        if existing.get(key) in (None, "") and value not in (None, ""):
                            existing[key] = value
                    continue

                device_index[device_key] = len(devices)
                devices.append(device)

    for row in soup.select("tbody tr[id^='cbi-table-']"):
        columns = row.find_all("td")
        device = _device_row_from_modern_columns(columns)
        if not device:
            continue

        device_key = _device_identity_key(device)
        if device_key in device_index:
            existing = devices[device_index[device_key]]
            for key, value in device.items():
                if existing.get(key) in (None, "") and value not in (None, ""):
                    existing[key] = value
            continue

        device_index[device_key] = len(devices)
        devices.append(device)

    return devices


def get_sim_value(input_html: str) -> str:
    """Gets the SIM slot value out of the displayed icon"""

    soup = BeautifulSoup(input_html, "html.parser")
    sim_icon = soup.css.select_one("i.icon[class*='sim']")
    if sim_icon:
        classnames = sim_icon.attrs["class"]
        classname = next(
            iter([match for match in classnames if "sim" in match]),
            "",
        )
        if "sim1" in classname:
            return "Sim 1"
        if "sim2" in classname:
            return "Sim 2"
    return None


def get_signal_strength(rssi: int | None) -> int | None:
    """Gets the signal strength from the RSSI value"""

    if rssi is not None:
        if rssi > 20:
            return 4
        if rssi > 15:
            return 3
        if rssi > 10:
            return 2
        if rssi > 5:
            return 1
        return 0
    return None


def parse_network_signal_indicator(value: str | None) -> tuple[str | None, int | None]:
    """Parse compact Cudy cellular status values such as ``4g2``."""
    if not value:
        return None, None

    match = re.fullmatch(r"\s*(?P<network>[2345])\s*g\s*(?P<strength>[0-4])\s*", value, re.IGNORECASE)
    if match is None:
        return None, None

    return f"{match.group('network')}G", int(match.group("strength"))


def _network_generation_from_text(value: str | None) -> str | None:
    """Read the generation from a label such as ``EE 5G-NSA`` or ``Movistar 4G``."""
    if not value:
        return None
    match = re.search(r"(?<![0-9A-Za-z])([2-5])G(?![0-9A-Za-z])", value, re.IGNORECASE)
    return f"{match.group(1)}G" if match else None


def _parse_modem_network_icon(input_html: str) -> tuple[str | None, int | None]:
    """Read cellular network type and bar strength from Cudy icon classes."""
    soup = BeautifulSoup(input_html, "html.parser")
    for element in soup.find_all(class_=True):
        classes = element.get("class")
        if not isinstance(classes, list):
            continue
        for css_class in classes:
            network, strength = parse_network_signal_indicator(
                css_class.removeprefix("icon-")
            )
            if network is not None and strength is not None:
                return network, strength
    return None, None


def _parse_modem_network_text(input_html: str) -> str | None:
    """Read the rendered Network Type row text from modem status pages."""
    soup = BeautifulSoup(input_html, "html.parser")
    for row in soup.find_all("tr"):
        cells = row.find_all(["th", "td"])
        if len(cells) < 2:
            continue
        label = cells[0].get_text(" ", strip=True)
        if label.lower() != "network type":
            continue
        value = cells[1].get_text(" ", strip=True).replace(" ...", "")
        return value or None
    return None


def as_int(string: str | None):
    """Parses string as integer or returns None"""

    if not string:
        return None
    # Handle cases where value is '-' or other non-numeric
    try:
        return int(string)
    except ValueError:
        return None


def hex_as_int(string: str | None):
    """Parses hexadecimal string as integer or returns None"""

    if not string:
        return None
    # Handle cases where value is '-' or other non-hex values
    try:
        return int(string, 16)
    except ValueError:
        return None


def get_band(raw_band_info: str):
    """Gets band information"""

    if not raw_band_info:
        return None

    # Pattern 1: "BAND 3 / 20 MHz" or "BAND3 / 20MHz"
    match = re.compile(r".*BAND\s*(?P<band>\d+)\s*/\s*(?P<bandwidth>\d+)\s*MHz.*", re.IGNORECASE).match(raw_band_info)
    if match:
        return f"B{match.group('band')}"

    # Pattern 2: "B3", "B7", "n78" etc. (direct band identifier)
    match = re.compile(r"^[Bn](\d+)$", re.IGNORECASE).match(raw_band_info.strip())
    if match:
        return f"B{match.group(1)}"

    # Pattern 3: "LTE Band 3" or "NR Band 78"
    match = re.compile(r"(?:LTE|NR|5G)?\s*Band\s*(\d+)", re.IGNORECASE).search(raw_band_info)
    if match:
        return f"B{match.group(1)}"

    # Pattern 4: Just a number (band number only)
    if raw_band_info.strip().isdigit():
        return f"B{raw_band_info.strip()}"

    return None


def get_seconds_duration(raw_duration: str) -> int:
    """Parses string duration and returns it as seconds"""

    if not raw_duration:
        return None
    duration_parts = raw_duration.lower().split()
    duration = relativedelta()

    for i, part in enumerate(duration_parts):
        if part.count(":") == 2:
            hours, minutes, seconds = part.split(":")
            duration += relativedelta(hours=as_int(hours), minutes=as_int(minutes), seconds=as_int(seconds))
        elif i == 0:
            continue
        elif part.startswith("year"):
            duration += relativedelta(years=as_int(duration_parts[i - 1]))
        elif part.startswith("month"):
            duration += relativedelta(months=as_int(duration_parts[i - 1]))
        elif part.startswith("week"):
            duration += relativedelta(weeks=as_int(duration_parts[i - 1]))
        elif part.startswith("day"):
            duration += relativedelta(days=as_int(duration_parts[i - 1]))

    # Get absolute duration from relative duration (considering different month lengths)
    return (datetime.now() - (datetime.now() - duration)).total_seconds()


def parse_devices(
    input_html: str,
    device_list_value: list[str] | tuple[str, ...] | set[str] | str | None,
) -> dict[str, Any]:
    """Parses devices page"""

    devices = get_all_devices(input_html)
    data = {
        "device_count": {"value": len(devices)},
        SECTION_DEVICE_LIST: devices,
    }
    if devices:
        for rate, prefix in (("down_speed", "top_downloader"), ("up_speed", "top_uploader")):
            measured = [device for device in devices if device.get(rate) is not None]
            if measured:
                fastest = max(measured, key=lambda device: device[rate])
                data[f"{prefix}_speed"] = {"value": fastest[rate]}
                data[f"{prefix}_mac"] = {"value": fastest.get("mac")}
                data[f"{prefix}_hostname"] = {"value": fastest.get("hostname")}

        data[SECTION_DETAILED] = {}
        device_list = configured_device_values(device_list_value)
        for device in devices:
            normalized_mac = _normalize_device_lookup(device.get("mac"))
            normalized_hostname = _normalize_device_lookup(device.get("hostname"))
            for device_id in device_list:
                normalized_device_id = _normalize_device_lookup(device_id)
                if normalized_device_id in (normalized_mac, normalized_hostname):
                    data[SECTION_DETAILED][device_id] = device

        data["total_down_speed"] = {"value": sum(device.get("down_speed") or 0 for device in devices)}
        data["total_up_speed"] = {"value": sum(device.get("up_speed") or 0 for device in devices)}
    return data


def parse_modem_info(input_html: str) -> dict[str, Any]:
    """Parses modem info page"""

    raw_data = parse_tables(input_html)
    cellid = hex_as_int(raw_data.get("Cell ID") or raw_data.get("CellID"))
    raw_network = " ".join(
        (
            (raw_data.get("Network Type") or "").replace(" ...", "")
            or _parse_modem_network_text(input_html)
            or ""
        ).split()
    )
    raw_signal = raw_data.get("Signal Strength") or raw_data.get("Signal")
    icon_network, icon_signal = _parse_modem_network_icon(input_html)
    text_network, text_signal = parse_network_signal_indicator(
        raw_network or raw_signal
    )
    # The icon class only encodes the LTE anchor on 5G-NSA connections (``icon-4g3``
    # next to a "5G-NSA" label), so a generation named in the text wins over the icon.
    indicator_network = _network_generation_from_text(raw_network) or icon_network or text_network
    indicator_signal = icon_signal if icon_signal is not None else text_signal
    rssi = as_int(raw_data.get("RSSI"))
    signal_strength = (
        indicator_signal
        if indicator_signal is not None
        else get_signal_strength(rssi)
    )

    # Try to get band info from various possible keys
    band_value = (
        raw_data.get("Band") or raw_data.get("Current Band") or raw_data.get("LTE Band") or raw_data.get("Active Band")
    )
    dl_bandwidth = raw_data.get("DL Bandwidth") or raw_data.get("Bandwidth") or raw_data.get("DL BW")

    pcc = raw_data.get("PCC") or (
        f"BAND {band_value} / {dl_bandwidth}"
        if (band_value and dl_bandwidth)
        else band_value  # Use band_value directly if no bandwidth
    )
    # Secondary carriers arrive as SCC, SCC2, SCC3... (repeated "SCC" labels are
    # numbered by add_unique). Read every one, so 4+ carrier aggregation is not cut short.
    secondary_carriers = [raw_data.get("SCC") or raw_data.get("SCC1")]
    scc_index = 2
    while f"SCC{scc_index}" in raw_data:
        secondary_carriers.append(raw_data[f"SCC{scc_index}"])
        scc_index += 1
    secondary_carriers.extend([None] * (4 - len(secondary_carriers)))
    secondary_bands = [get_band(carrier) for carrier in secondary_carriers]

    session_upload = None
    session_download = None

    # Parse upload/download from "51.60 MB / 368.07 MB" format
    (session_upload, session_download) = get_upload_download_values(
        raw_data.get("Upload / Download") or raw_data.get("Upload/Download") or ""
    )

    data: dict[str, dict[str, Any]] = {
        "network": {
            "value": indicator_network or raw_network,
            "attributes": {
                "mcc": raw_data.get("MCC"),
                "mnc": raw_data.get("MNC"),
                "raw_network_type": raw_network or None,
            },
        },
        "connected_time": {"value": get_seconds_duration(raw_data.get("Connected Time"))},
        "signal": {"value": signal_strength},
        "rssi": {"value": rssi},
        "rsrp": {"value": as_int(raw_data.get("RSRP"))},
        "rsrq": {"value": as_int(raw_data.get("RSRQ"))},
        "sinr": {"value": as_int(raw_data.get("SINR"))},
        "sim": {"value": get_sim_value(input_html)},
        "band": {
            "value": "+".join(filter(None, (get_band(pcc), *secondary_bands))) or None,
            "attributes": {
                "pcc": get_band(pcc),
                **{
                    f"scc{index}": band
                    for index, band in enumerate(secondary_bands, start=1)
                },
            },
        },
        "cell": {
            "value": raw_data.get("Cell ID"),
            "attributes": {
                "id": cellid,
                "enb": cellid // 256 if cellid else None,
                "sector": cellid % 256 if cellid else None,
                "pcid": as_int(raw_data.get("PCID")),
            },
        },
        # New fields
        "public_ip": {"value": raw_data.get("Public IP")},
        "wan_ip": {"value": (raw_data.get("IP Address") or "").strip()},
        "imsi": {"value": raw_data.get("IMSI")},
        "imei": {"value": raw_data.get("IMEI")},
        "iccid": {"value": raw_data.get("ICCID")},
        "mode": {"value": (raw_data.get("Mode") or "").strip()},
        "bandwidth": {"value": raw_data.get("DL Bandwidth")},
        "session_upload": {"value": session_upload},
        "session_download": {"value": session_download},
    }
    return data


def get_upload_download_values(upload_download: str) -> Tuple[float | None, float | None]:
    """..."""

    # Parse upload/download from "51.60 MB / 368.07 MB" format
    session_upload = None
    session_download = None

    if " / " in upload_download:
        parts = upload_download.split(" / ")
        session_upload = parse_data_size(parts[0].strip())
        session_download = parse_data_size(parts[1].strip())

    return (session_upload, session_download)


def parse_data_size(size_str: str) -> float:
    """Parse data size string like '219.49 GB' to MB as float."""
    if not size_str:
        return None
    size_str = size_str.strip()
    match = re.match(r"([\d.]+)\s*(KB|MB|GB|TB|B)", size_str, re.IGNORECASE)
    if not match:
        return None
    value = float(match.group(1))
    unit = match.group(2).upper()
    if unit == "B":
        return value / 1024 / 1024
    if unit == "KB":
        return value / 1024
    if unit == "MB":
        return value
    if unit == "GB":
        return value * 1024
    if unit == "TB":
        return value * 1024 * 1024
    return value


def _pick_first_value(raw_data: dict[str, Any], *keys: str) -> Any:
    """Return the first non-empty table value for any key."""
    for key in keys:
        value = raw_data.get(key)
        if value not in (None, ""):
            return value
    return None


def _parse_usage_percentage(value: Any) -> float | None:
    """Parse a percent value, or a used/total memory ratio, as a percentage."""
    if value in (None, ""):
        return None

    text = str(value).strip()
    percent_match = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
    if percent_match:
        return round(float(percent_match.group(1)), 2)

    if "/" in text:
        used_text, total_text = (part.strip() for part in text.split("/", 1))
        used = parse_data_size(used_text)
        total = parse_data_size(total_text)
        if used is not None and total:
            return round((used / total) * 100, 2)

    numeric_match = re.fullmatch(r"\d+(?:\.\d+)?", text)
    if numeric_match:
        numeric_value = float(text)
        if 0 <= numeric_value <= 100:
            return numeric_value

    return None


def _usage_labels_from_html(input_html: str) -> tuple[float | None, float | None]:
    """Extract rendered dashboard CPU and RAM labels when present."""
    if not input_html:
        return None, None

    soup = BeautifulSoup(input_html, "html.parser")
    cpu_label = soup.find(id="label_cpu")
    mem_label = soup.find(id="label_mem")
    cpu_usage = _parse_usage_percentage(cpu_label.get_text(" ", strip=True)) if cpu_label else None
    ram_usage = _parse_usage_percentage(mem_label.get_text(" ", strip=True)) if mem_label else None
    return cpu_usage, ram_usage


def _load_status_record(row: Any) -> tuple[float, float, float, float] | None:
    """Normalize one LuCI load status row."""
    if not isinstance(row, list | tuple) or len(row) < 4:
        return None

    try:
        return (
            float(row[0]),
            float(row[1]),
            float(row[2]),
            float(row[3]),
        )
    except (TypeError, ValueError):
        return None


def _round_percentage(value: float | None) -> float | None:
    """Round a percentage and reject impossible values."""
    if value is None or value < 0 or value > 100:
        return None
    return round(value, 2)


def parse_system_load_status(input_data: str) -> dict[str, Any]:
    """Parse LuCI system load samples into CPU and RAM percentages."""
    try:
        raw_records = json.loads(input_data or "[]")
    except (TypeError, json.JSONDecodeError):
        raw_records = []

    records = [
        record
        for row in raw_records
        if (record := _load_status_record(row)) is not None
    ]
    cpu_usage = None
    ram_usage = None

    if len(records) >= 4:
        baseline = records[-4]
        current = records[-1]
        cpu_delta = current[2] - baseline[2]
        if cpu_delta > 0:
            cpu_usage = 100 - (100 * (current[1] - baseline[1]) / cpu_delta)
        ram_usage = sum(row[3] for row in records[-4:]) / 400
    elif len(records) >= 2:
        baseline = records[-2]
        current = records[-1]
        cpu_delta = current[2] - baseline[2]
        if cpu_delta > 0:
            cpu_usage = 100 - (100 * (current[1] - baseline[1]) / cpu_delta)
        ram_usage = (baseline[3] + current[3]) / 200
    elif len(records) == 1:
        ram_usage = records[0][3] / 100

    return {
        "cpu_usage": {"value": _round_percentage(cpu_usage)},
        "ram_usage": {"value": _round_percentage(ram_usage)},
    }


def parse_system_status(input_html: str) -> dict[str, Any]:
    """Parses system status page."""
    raw_data = parse_tables(input_html)

    _LOGGER.debug(
        "System status parsed keys: %s (HTML len: %d)",
        list(raw_data.keys()),
        len(input_html) if input_html else 0,
    )

    # Parse uptime from format like "03:01:16" (HH:MM:SS) or "1 Day 03:01:16"
    uptime_str = raw_data.get("Uptime") or raw_data.get("System Uptime") or ""
    uptime_seconds = get_seconds_duration(uptime_str)

    # Try multiple possible key names for firmware version
    firmware = (
        raw_data.get("Firmware Version")
        or raw_data.get("Firmware")
        or raw_data.get("Software Version")
        or raw_data.get("Version")
        or raw_data.get("FW Version")
        or raw_data.get("Firmware Ver")
        or raw_data.get("Firmware Ver.")
        or raw_data.get("System Version")
        or raw_data.get("Router Firmware")
        or raw_data.get("Current Version")
        or raw_data.get("SW Version")
        or raw_data.get("Build Version")
        or raw_data.get("Release")
    )

    # Try to extract firmware from JavaScript or hidden elements if not found
    if not firmware and input_html:
        # Pattern: firmware version in JS variable or data attribute
        fw_patterns = [
            r'["\']?(?:firmware|fw|version)["\']?\s*[=:]\s*["\']([\d\.]+[^"\']*)["\'\s,]',
            r'data-firmware=["\']([^"\']*)["\'\s]',
            r">\s*([vV]?\d+\.\d+\.\d+[^<]*)\s*<",  # Version number in element
            r"Firmware[:\s]+([vV]?\d+\.\d+\.\d+[^\s<]*)",  # Cudy format
            r"Firmware Version</th><th[^>]*>([^<]+)<",  # Cudy P5 specific format
        ]
        for pattern in fw_patterns:
            match = re.search(pattern, input_html, re.IGNORECASE)
            if match:
                firmware = match.group(1).strip()
                break

    local_time = (
        raw_data.get("Local Time")
        or raw_data.get("System Time")
        or raw_data.get("Time")
        or raw_data.get("Current Time")
        or raw_data.get("Router Time")
    )
    cpu_usage = _parse_usage_percentage(
        _pick_first_value(
            raw_data,
            "CPU Usage",
            "CPU Load",
            "CPU Utilization",
            "Processor Usage",
            "CPU Used",
            "CPU",
        )
    )
    ram_usage = _parse_usage_percentage(
        _pick_first_value(
            raw_data,
            "RAM Usage",
            "Memory Usage",
            "Memory Utilization",
            "Memory Used",
            "RAM Used",
            "RAM",
            "Memory",
        )
    )
    label_cpu_usage, label_ram_usage = _usage_labels_from_html(input_html)
    if cpu_usage is None:
        cpu_usage = label_cpu_usage
    if ram_usage is None:
        ram_usage = label_ram_usage

    return {
        "uptime": {"value": uptime_seconds},
        "local_time": {"value": local_time},
        "firmware_version": {"value": firmware},
        "cpu_usage": {"value": cpu_usage},
        "ram_usage": {"value": ram_usage},
    }


def parse_data_usage(input_html: str) -> dict[str, Any]:
    """Parses data usage/statistics page."""
    raw_data = parse_tables(input_html)

    return {
        "current_traffic": {"value": parse_data_size(raw_data.get("Current Traffic:"))},
        "monthly_traffic": {"value": parse_data_size(raw_data.get("Monthly Traffic:"))},
        "total_traffic": {"value": parse_data_size(raw_data.get("Total Traffic:"))},
    }


def _looks_like_login_page(input_html: str) -> bool:
    """Return whether the HTML looks like the LuCI login form."""
    if not input_html:
        return False

    soup = BeautifulSoup(input_html, "html.parser")
    form = soup.find("form")
    if form is None:
        return False

    return (
        form.find("input", attrs={"name": "luci_password"}) is not None
        and form.find("input", attrs={"id": "luci_password2"}) is not None
    )


def _find_sms_row_value(row: Any, suffix: str) -> str | None:
    """Read a deduplicated text value from a table-row div suffix."""
    element = row.find("div", attrs={"id": re.compile(rf"-{re.escape(suffix)}$")})
    if element is None:
        return None

    values = _clean_cell_strings(element)
    if not values:
        return None
    return " ".join(values)


def _find_sms_cfg(row: Any) -> str | None:
    """Extract the LuCI cfg identifier from a message row."""
    for button in row.find_all("button"):
        onclick = button.get("onclick", "")
        if "readsms" not in onclick.lower():
            continue

        match = re.search(r"cfg=([^&\"']+)", onclick)
        if match:
            return urllib.parse.unquote(match.group(1))

    return None


def _find_sms_read_state(row: Any) -> bool | None:
    """Extract the read/unread state from an inbox row."""
    icon = row.find("i", attrs={"class": re.compile(r"icon-(?:unread|read)sms")})
    if icon is None:
        return None

    icon_classes = set(icon.get("class", []))
    if "icon-unreadsms" in icon_classes:
        return False
    if "icon-readsms" in icon_classes:
        return True
    return None


def parse_sms_list(input_html: str, smsbox: str) -> list[dict[str, Any]] | None:
    """Parse the SMS inbox or outbox list page."""
    if not input_html or _looks_like_login_page(input_html):
        return None

    soup = BeautifulSoup(input_html, "html.parser")
    if soup.find("table") is None:
        return None

    folder = "inbox" if smsbox == "rec" else "outbox"
    direction = "From" if smsbox == "rec" else "To"
    messages: list[dict[str, Any]] = []

    for row in soup.select("tbody tr[id^='cbi-table-']"):
        index = as_int(_find_sms_row_value(row, "idx"))
        phone = _find_sms_row_value(row, "phone")
        preview = _find_sms_row_value(row, "content")
        timestamp = _find_sms_row_value(row, "timestamp")
        cfg = _find_sms_cfg(row)
        read = _find_sms_read_state(row) if smsbox == "rec" else None

        if not any(value not in (None, "") for value in (phone, preview, timestamp, cfg, index)):
            continue

        messages.append(
            {
                "folder": folder,
                "direction": direction,
                "index": index,
                "phone": phone,
                "preview": preview,
                "timestamp": timestamp,
                "cfg": cfg,
                "read": read,
            }
        )

    return messages


def parse_sms_detail(input_html: str) -> dict[str, Any] | None:
    """Parse an SMS detail modal and extract the full message text."""
    if not input_html or _looks_like_login_page(input_html):
        return None

    soup = BeautifulSoup(input_html, "html.parser")
    header = soup.find("h4", class_="modal-title")
    text_area = soup.find("textarea", attrs={"name": re.compile(r"\.text$")})
    phone_input = soup.find("input", attrs={"name": re.compile(r"\.phone$")})

    if header is None and text_area is None and phone_input is None:
        return None

    header_text = " ".join(header.stripped_strings) if header else ""
    direction = None
    phone = phone_input.get("value", "").strip() if phone_input else None
    timestamp = None

    header_match = _SMS_MODAL_HEADER_RE.match(header_text)
    if header_match:
        direction = header_match.group(1)
        phone = header_match.group(2).strip() or phone
        timestamp = header_match.group(3).strip() or None

    text = None
    if text_area is not None:
        text = text_area.get_text("\n", strip=False).strip() or None

    if not any(value not in (None, "") for value in (direction, phone, timestamp, text)):
        return None

    return {
        "direction": direction,
        "phone": phone,
        "timestamp": timestamp,
        "text": text,
    }


def _sms_counts_by_row_position(input_html: str) -> tuple[int | None, int | None]:
    """Read inbox/outbox counts from the first two body rows, ignoring labels."""
    soup = BeautifulSoup(input_html, "html.parser")
    counts: list[int | None] = []
    for row in soup.find_all("tr", id=re.compile(r"^cbi-table-\d+$")):
        cells = [
            (cell.find("p") or cell).get_text(strip=True) for cell in row.find_all("td")
        ]
        cells = [cell for cell in cells if cell]
        counts.append(as_int(cells[1]) if len(cells) >= 2 else None)
    counts += [None, None]
    return counts[0], counts[1]


def parse_sms_status(input_html: str) -> dict[str, Any] | None:
    """Parses SMS status page."""
    raw_data = parse_tables(input_html)
    inbox_count = as_int(raw_data.get("Inbox") or raw_data.get("Posteingang"))
    outbox_count = as_int(raw_data.get("Outbox") or raw_data.get("Postausgang"))

    if inbox_count is None and outbox_count is None:
        # Translated routers localise the row labels; the rows themselves are
        # always inbox first, outbox second.
        inbox_count, outbox_count = _sms_counts_by_row_position(input_html)

    if inbox_count is None and outbox_count is None:
        return None

    # Parse new message count from header (look for "New Message" with number)
    new_messages = 0
    soup = BeautifulSoup(input_html, "html.parser")
    header = soup.find("th", class_=re.compile(r"text-(?:primary|success)"))
    if header:
        next_th = header.find_next_sibling("th")
        if next_th:
            try:
                new_messages = int(next_th.text.strip())
            except ValueError:
                pass

    return {
        "inbox_count": {"value": inbox_count},
        "outbox_count": {"value": outbox_count},
        "unread_count": {"value": new_messages},
    }


def parse_wifi_status(input_html: str) -> dict[str, Any]:
    """Parses WiFi status page."""
    raw_data = parse_tables(input_html)

    # Check if enabled from header
    enabled = "Enabled" in input_html

    return {
        "ssid": {"value": raw_data.get("SSID")},
        "channel": {"value": as_int(raw_data.get("Channel"))},
        "enabled": {"value": enabled},
    }


def parse_lan_status(input_html: str) -> dict[str, Any]:
    """Parses LAN status page."""
    raw_data = parse_tables(input_html)

    return {
        "ip_address": {"value": raw_data.get("IP Address")},
        "mac_address": {"value": raw_data.get("MAC-Address")},
        "bytes_received": {
            "value": parse_data_size_bytes(
                raw_data.get("Bytes Received")
                or raw_data.get("RX Bytes")
                or raw_data.get("Received Bytes")
            )
        },
        "bytes_sent": {
            "value": parse_data_size_bytes(
                raw_data.get("Bytes Sent")
                or raw_data.get("TX Bytes")
                or raw_data.get("Sent Bytes")
            )
        },
    }


def _first_int(raw_data: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    """Return the first integer found under any of the keys, keeping zero."""
    for key in keys:
        value = as_int(raw_data.get(key))
        if value is not None:
            return value
    return None


def _devices_status_header_total(input_html: str) -> int | None:
    """Read the total from a ``Devices | <count>`` table header row."""
    if not input_html:
        return None
    soup = BeautifulSoup(input_html, "html.parser")
    for row in soup.select("thead tr"):
        cells = [cell.get_text(strip=True) for cell in row.find_all("th")]
        cells = [cell for cell in cells if cell]
        if len(cells) == 2 and cells[0].lower() in ("devices", "clients"):
            return as_int(cells[1])
    return None


def parse_devices_status(input_html: str) -> dict[str, Any]:
    """Parses connected devices status summary."""
    raw_data = parse_tables(input_html)

    _LOGGER.debug("Devices status parsed keys: %s", list(raw_data.keys()))
    # Log actual values for debugging
    for k in ["2.4G WiFi", "5G WiFi", "2.4G Clients", "5G Clients", "Wired", "Total"]:
        if k in raw_data:
            _LOGGER.debug("Devices status %s = '%s'", k, raw_data.get(k))

    # Try multiple possible key names for client counts
    wifi_2g = _first_int(
        raw_data,
        (
            "2.4G Clients",
            "2.4G clients",
            "2.4GHz Clients",
            "WiFi 2.4G Clients",
            "Wireless 2.4G",
            "2.4G",
            "2.4 GHz",
            "2.4GHz",
            "WLAN 2.4G",
            "Wi-Fi 2.4G",
            "2.4G WiFi",  # Cudy P5 format
        ),
    )
    wifi_5g = _first_int(
        raw_data,
        (
            "5G Clients",
            "5G clients",
            "5GHz Clients",
            "WiFi 5G Clients",
            "Wireless 5G",
            "5G",
            "5 GHz",
            "5GHz",
            "WLAN 5G",
            "Wi-Fi 5G",
            "5G WiFi",  # Cudy P5 format
        ),
    )
    wifi_6g = _first_int(raw_data, ("6G WiFi", "6G Clients", "6GHz Clients", "Wi-Fi 6G"))
    wired = as_int(raw_data.get("Wired"))
    mesh = as_int(raw_data.get("Mesh"))
    # Guest rows such as "2.4G Guest Network" only appear while guests are connected
    guest_counts = [as_int(value) for key, value in raw_data.items() if "guest" in key.lower()]
    guest = sum(count for count in guest_counts if count is not None) if guest_counts else None
    total = _first_int(
        raw_data,
        (
            "Total Clients",
            "Total clients",
            "Total",
            "Connected Clients",
            "Online Clients",
            "All Clients",
            "Clients",
            "Online",
            "Connected",
        ),
    )
    if total is None:
        total = _devices_status_header_total(input_html)

    # Try to extract from JavaScript if table parsing didn't work
    if input_html and (wifi_2g is None and wifi_5g is None and total is None):
        # Look for client counts in JS variables or JSON data
        patterns_2g = [
            r'["\']?(?:wifi_?2g|wlan_?2g|clients_?2g|2g_?clients)["\']?\s*[=:]\s*(\d+)',
            r"2\.4[Gg].*?(\d+)\s*(?:client|device)",
        ]
        patterns_5g = [
            r'["\']?(?:wifi_?5g|wlan_?5g|clients_?5g|5g_?clients)["\']?\s*[=:]\s*(\d+)',
            r"5[Gg].*?(\d+)\s*(?:client|device)",
        ]
        patterns_total = [
            r'["\']?(?:total_?clients|clients_?total|online_?clients)["\']?\s*[=:]\s*(\d+)',
            r"(?:total|all).*?(\d+)\s*(?:client|device)",
        ]

        for pattern in patterns_2g:
            match = re.search(pattern, input_html, re.IGNORECASE)
            if match:
                wifi_2g = as_int(match.group(1))
                break

        for pattern in patterns_5g:
            match = re.search(pattern, input_html, re.IGNORECASE)
            if match:
                wifi_5g = as_int(match.group(1))
                break

        for pattern in patterns_total:
            match = re.search(pattern, input_html, re.IGNORECASE)
            if match:
                total = as_int(match.group(1))
                break

    # Calculate total if not provided explicitly but we have 2G and 5G counts
    if total is None and (wifi_2g is not None or wifi_5g is not None):
        total = sum(count or 0 for count in (wifi_2g, wifi_5g, wifi_6g, wired, mesh, guest))

    _LOGGER.debug(
        "Devices status parsed: wifi_2g=%s, wifi_5g=%s, wifi_6g=%s, wired=%s, mesh=%s, guest=%s, total=%s",
        wifi_2g,
        wifi_5g,
        wifi_6g,
        wired,
        mesh,
        guest,
        total,
    )

    data = {
        "wifi_2g_clients": {"value": wifi_2g},
        "wifi_5g_clients": {"value": wifi_5g},
        "wired_clients": {"value": wired},
        "total_clients": {"value": total},
    }
    if wifi_6g is not None:
        data["wifi_6g_clients"] = {"value": wifi_6g}
    if guest is not None:
        data["status_guest_clients"] = {"value": guest}
    return data


def parse_data_size_bytes(size_str: str) -> int | None:
    """Parse a data size string like '219.49 GB' to bytes."""
    if not size_str:
        return None

    normalized = str(size_str).strip().replace(",", "")
    if re.fullmatch(r"\d+", normalized):
        return int(normalized)

    match = re.match(r"([\d.]+)\s*(B|KB|KIB|MB|MIB|GB|GIB|TB|TIB|BYTES?)", normalized, re.IGNORECASE)
    if not match:
        return None

    value = float(match.group(1))
    unit = match.group(2).upper()
    if unit in {"BYTE", "BYTES"}:
        unit = "B"
    if unit in {"KIB", "MIB", "GIB", "TIB"}:
        unit = unit.replace("I", "")
    multipliers = {
        "B": 1,
        "KB": 1024,
        "MB": 1024**2,
        "GB": 1024**3,
        "TB": 1024**4,
    }
    return int(round(value * multipliers[unit]))


def _generate_pseudo_mac(name: str) -> str:
    """Generate a deterministic pseudo-MAC address from a device name.

    Uses MD5 hash which is deterministic across Python sessions.
    """
    import hashlib

    # Use MD5 for deterministic hash (not for security, just for consistency)
    name_bytes = name.encode("utf-8")
    hash_bytes = hashlib.md5(name_bytes).digest()
    # Take first 6 bytes and format as MAC address
    # Set locally administered bit (second nibble = 2, 6, A, or E)
    mac_bytes = list(hash_bytes[:6])
    mac_bytes[0] = (mac_bytes[0] & 0xFC) | 0x02  # Set locally administered, unicast
    return ":".join(f"{b:02X}" for b in mac_bytes)


def parse_mesh_devices(input_html: str) -> dict[str, Any]:
    """Parses mesh devices page to extract mesh router information.

    Returns a dict with:
    - mesh_count: number of mesh devices (satellites only)
    - mesh_devices: dict of mesh devices keyed by MAC address
    - main_router_name: the device name set for the main router in mesh settings
    """
    data: dict[str, Any] = {
        "mesh_count": {"value": 0},
        "mesh_devices": {},
        "main_router_name": None,
    }

    if not input_html:
        _LOGGER.debug("Mesh: No HTML to parse")
        return data

    _LOGGER.debug("Mesh HTML length: %d chars", len(input_html))

    soup = BeautifulSoup(input_html, "html.parser")
    mesh_devices: list[dict[str, Any]] = []

    # First try to parse tables to see what data is available
    raw_data = parse_tables(input_html)
    if raw_data:
        _LOGGER.debug("Mesh page table keys: %s", list(raw_data.keys()))
        # Log the actual values for debugging
        for key, value in raw_data.items():
            _LOGGER.debug(
                "Mesh table: %s = %s",
                key,
                value[:100] if len(str(value)) > 100 else value,
            )

    # Check if this is a Cudy mesh page with "Device Name" and "Mesh Units"
    if raw_data.get("Device Name") or raw_data.get("Mesh Units"):
        # This appears to be a simple mesh status page
        device_name = raw_data.get("Device Name")
        mesh_units = raw_data.get("Mesh Units")
        _LOGGER.debug("Mesh: Device Name=%s, Mesh Units=%s", device_name, mesh_units)

        # Try to extract mesh unit count (subtract 1 for main router which is already added)
        if mesh_units:
            try:
                mesh_count = int(mesh_units)
                # Mesh count represents satellite devices only (exclude main router)
                satellite_count = max(0, mesh_count - 1)
                data["mesh_count"] = {"value": satellite_count}
            except (ValueError, TypeError):
                pass

        # Store the main router's device name from mesh settings
        # This can be used to name the main device in Home Assistant
        if device_name:
            data["main_router_name"] = device_name

        # NOTE: We do NOT add the "Main Router" as a mesh device here
        # because it's already represented by the main integration device.
        # Only satellite/additional mesh devices should be added.

    # Pattern 1: Look for mesh device cards/panels (common layout)
    # Mesh devices are often in div panels with device info
    # Look for complete panel structures, not individual panel parts
    panels = soup.find_all("div", class_="panel")
    _LOGGER.debug("Mesh: Found %d complete panel divs", len(panels))

    for i, panel in enumerate(panels):
        panel_text = panel.get_text(separator=" ", strip=True)[:300]
        _LOGGER.debug("Mesh panel %d text preview: %s", i, panel_text)

        device_info = _extract_mesh_device_info(panel)
        if device_info and device_info.get("mac_address"):
            mesh_devices.append(device_info)
        else:
            # Try Cudy-specific extraction without requiring MAC
            device_info = _extract_cudy_mesh_device(panel, i)
            if device_info:
                mesh_devices.append(device_info)

    # Pattern 2: Look in tables for mesh device rows
    if not mesh_devices:
        tables = soup.find_all("table")
        _LOGGER.debug("Mesh: Found %d tables", len(tables))
        for table in tables:
            for row in table.find_all("tr"):
                device_info = _extract_mesh_device_from_row(row)
                if device_info and device_info.get("mac_address"):
                    mesh_devices.append(device_info)

    # Pattern 3: Look for mesh topology/list divs
    if not mesh_devices:
        for div in soup.find_all("div", id=re.compile(r"mesh|node|satellite", re.IGNORECASE)):
            device_info = _extract_mesh_device_info(div)
            if device_info and device_info.get("mac_address"):
                mesh_devices.append(device_info)

    # Pattern 4: Parse from JavaScript data if present
    if not mesh_devices:
        mesh_devices = _extract_mesh_from_script(input_html)

    # Remove duplicates by MAC address and filter out main router devices
    seen_macs: set[str] = set()
    unique_devices: list[dict[str, Any]] = []
    for device in mesh_devices:
        mac = device.get("mac_address", "").upper()
        name = (device.get("name") or "").lower()

        # Skip the main router - it's already represented by the main integration device
        if device.get("is_main_router"):
            continue
        if name in ["main router", "mainrouter", "main_router", "router"]:
            continue

        if mac and mac not in seen_macs:
            seen_macs.add(mac)
            unique_devices.append(device)

    # Update mesh count to reflect only satellite devices
    if unique_devices:
        data["mesh_count"] = {"value": len(unique_devices)}

    data["mesh_devices"] = {device.get("mac_address", f"mesh_{i}"): device for i, device in enumerate(unique_devices)}

    if unique_devices:
        _LOGGER.debug(
            "Found %d mesh devices: %s",
            len(unique_devices),
            [d.get("name") or d.get("mac_address") for d in unique_devices],
        )

    return data


_MESH_CLIENT_MAC_RE = re.compile(r"(?<![0-9A-Fa-f:])((?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2})(?![0-9A-Fa-f:])")


def parse_mesh_node_client_macs(devlist_html: str | None) -> list[str]:
    """Return the MAC addresses of the clients a mesh node lists on its device-list page.

    The page is admin/network/mesh/client/devlist?embedded=&client=<node MAC>. Each client is a
    table row (the same rows parse_mesh_client_status counts), and the MAC is read from anywhere
    in the row rather than from one column, so a different column layout still works.
    """
    if not devlist_html:
        return []
    soup = BeautifulSoup(devlist_html, "html.parser")
    rows = soup.find_all("tr", id=re.compile(r"^cbi-table-\d+$")) or soup.find_all("tr")
    macs: list[str] = []
    for row in rows:
        for match in _MESH_CLIENT_MAC_RE.findall(row.get_text(" ")):
            mac = match.replace("-", ":").upper()
            if mac not in macs:
                macs.append(mac)
    return macs


def parse_mesh_client_status(devstatus_html: str, devlist_html: str | None = None) -> dict[str, Any] | None:
    """Parse mesh client device status page to extract detailed info.

    Args:
        devstatus_html: HTML from /admin/network/mesh/client/devstatus endpoint
        devlist_html: Optional HTML from /admin/network/mesh/client/devlist endpoint

    Returns:
        Dict with device info: model, name, ip_address, mac_address, firmware_version,
        backhaul, connected_devices, status
    """
    if not devstatus_html:
        return None

    device_info: dict[str, Any] = {
        "model": None,
        "name": None,
        "ip_address": None,
        "mac_address": None,
        "firmware_version": None,
        "backhaul": None,
        "connected_devices": 0,
        "status": "online",
    }

    # Parse the status page table
    soup = BeautifulSoup(devstatus_html, "html.parser")

    # The status table has rows with "content" (label) and "data" (value) divs
    # Pattern: <td><div id="cbi-table-X-content">Label</div></td><td><div id="cbi-table-X-data">Value</div></td>
    for row in soup.find_all("tr"):
        content_div = row.find("div", id=re.compile(r"cbi-table-\d+-content"))
        data_div = row.find("div", id=re.compile(r"cbi-table-\d+-data"))

        if content_div and data_div:
            label = content_div.get_text(strip=True)
            value = data_div.get_text(strip=True)

            label_lower = label.lower()

            if label_lower == "model":
                device_info["model"] = value
            elif label_lower in ["device name", "name"]:
                device_info["name"] = value
            elif label_lower in ["ip address", "ip-address", "ipaddress"]:
                device_info["ip_address"] = value
            elif label_lower in ["mac-address", "mac address", "macaddress"]:
                device_info["mac_address"] = value.upper()
            elif label_lower in ["firmware version", "firmware"]:
                device_info["firmware_version"] = value
            elif label_lower == "backhaul":
                device_info["backhaul"] = value
            elif label_lower == "status":
                # Check if online/offline
                if "online" in value.lower():
                    device_info["status"] = "online"
                elif "offline" in value.lower():
                    device_info["status"] = "offline"

    # Parse connected devices count from devlist page
    if devlist_html:
        devlist_soup = BeautifulSoup(devlist_html, "html.parser")
        # Count rows in the device table (excluding header)
        device_rows = devlist_soup.find_all("tr", id=re.compile(r"cbi-table-\d+"))
        device_info["connected_devices"] = len(device_rows)
        _LOGGER.debug(
            "Mesh client %s has %d connected devices",
            device_info.get("name") or device_info.get("mac_address"),
            device_info["connected_devices"],
        )

    # Return if we found any meaningful data (name, mac, model, or connected_devices)
    if (
        device_info.get("name")
        or device_info.get("mac_address")
        or device_info.get("model")
        or device_info.get("connected_devices")
    ):
        _LOGGER.debug("Parsed mesh client status: %s", device_info)
        return device_info

    return None


def _extract_mesh_device_info(element) -> dict[str, Any] | None:
    """Extract mesh device information from a DOM element."""
    text_content = element.get_text(separator="\n", strip=True)

    # Look for MAC address pattern
    mac_match = re.search(r"([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}", text_content)
    if not mac_match:
        return None

    device_info: dict[str, Any] = {
        "mac_address": mac_match.group(0).upper().replace("-", ":"),
        "name": None,
        "model": None,
        "firmware_version": None,
        "status": "online",
        "ip_address": None,
    }

    # Try to find device name from various patterns
    name_patterns = [
        r"(?:Device\s*Name|Name|Hostname)[:\s]*([^\n]+)",
        r"(?:Node\s*Name)[:\s]*([^\n]+)",
    ]
    for pattern in name_patterns:
        match = re.search(pattern, text_content, re.IGNORECASE)
        if match:
            device_info["name"] = match.group(1).strip()
            break

    # Look for model
    model_patterns = [
        r"(?:Model|Device\s*Model|Product)[:\s]*([^\n]+)",
        r"(Cudy\s*[A-Z0-9]+)",
    ]
    for pattern in model_patterns:
        match = re.search(pattern, text_content, re.IGNORECASE)
        if match:
            device_info["model"] = match.group(1).strip()
            break

    # Look for firmware version
    firmware_patterns = [
        r"(?:Firmware|FW|Version|Firmware\s*Version)[:\s]*([^\n]+)",
        r"(\d+\.\d+\.\d+[^\n]*)",
    ]
    for pattern in firmware_patterns:
        match = re.search(pattern, text_content, re.IGNORECASE)
        if match:
            device_info["firmware_version"] = match.group(1).strip()
            break

    # Look for IP address
    ip_match = re.search(r"(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})", text_content)
    if ip_match:
        device_info["ip_address"] = ip_match.group(1)

    # Look for status
    if re.search(r"(?:offline|disconnected)", text_content, re.IGNORECASE):
        device_info["status"] = "offline"
    elif re.search(r"(?:online|connected)", text_content, re.IGNORECASE):
        device_info["status"] = "online"

    return device_info


def _extract_cudy_mesh_device(element, index: int) -> dict[str, Any] | None:
    """Extract Cudy mesh device info without requiring MAC address.

    Cudy mesh pages may show devices without MAC addresses visible.

    NOTE: Cudy routers typically only provide device names for satellite mesh units
    in the static HTML. Firmware version, IP address, and model information are often
    loaded via JavaScript/AJAX and not available in the page source. These fields
    will show as None/Unknown for satellite devices.
    """
    text_content = element.get_text(separator="\n", strip=True)
    text_lower = text_content.lower().strip()

    # Check if this is a short panel with just a device name (common for Cudy satellites)
    # Satellite devices may just show as "Mesh", "Satellite", "Node1", etc.
    short_device_names = ["mesh", "satellite", "node", "extender", "repeater"]
    is_short_device_name = any(text_lower == name or text_lower.startswith(name + " ") for name in short_device_names)

    # Skip if this doesn't look like a device panel (too short or no useful content)
    # BUT allow short valid device names
    if len(text_content) < 20 and not is_short_device_name:
        return None

    # Skip navigation/menu/header panels
    skip_patterns = ["logout", "menu", "settings", "wizard", "more details"]
    if any(skip in text_lower for skip in skip_patterns):
        # But check if it ALSO contains an actual device name like "Main Router"
        if not re.search(r"(Main\s*Router|Satellite|Node\s*\d+|^Mesh$)", text_content, re.IGNORECASE):
            return None

    # Skip if this is just a label panel without actual device data
    # These panels just contain duplicate headers like "Device Name Device Name"
    if text_lower.count("device name") > 1 and "main router" not in text_lower:
        return None

    device_info: dict[str, Any] = {
        "mac_address": None,
        "name": None,
        "model": None,
        "firmware_version": None,
        "status": "online",
        "ip_address": None,
    }

    # Look for MAC address (might be present in some layouts)
    mac_match = re.search(r"([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}", text_content)
    if mac_match:
        device_info["mac_address"] = mac_match.group(0).upper().replace("-", ":")

    # Try to find actual device names (not labels)
    # First check if this is a short panel with just a device name like "Mesh"
    if is_short_device_name:
        # The panel text IS the device name
        device_info["name"] = text_content.strip()
        _LOGGER.debug("Mesh: Found short device name panel: %s", device_info["name"])
    else:
        # Look for specific device type names first
        specific_name_match = re.search(r"(Main\s*Router|Satellite|Node\s*\d+|^Mesh$)", text_content, re.IGNORECASE)
        if specific_name_match:
            device_info["name"] = specific_name_match.group(1).strip()
        else:
            # Try to extract from "Device Name: Value" pattern
            # Match pattern where we have Device Name followed by an actual value
            name_match = re.search(
                r"Device\s*Name[:\s]+([A-Za-z][A-Za-z0-9\s\-_]+?)(?:\s+(?:Mesh|Device|Status|More)|$)",
                text_content,
                re.IGNORECASE,
            )
            if name_match:
                potential_name = name_match.group(1).strip()
                # Skip if the "name" is just another label
                if potential_name.lower() not in [
                    "device name",
                    "name",
                    "hostname",
                    "device",
                ]:
                    device_info["name"] = potential_name

    # Look for model (Cudy models often like M1800, P5, etc.)
    model_match = re.search(r"((?:Cudy\s*)?[A-Z]?\d{3,4}[A-Z]?)", text_content)
    if model_match:
        device_info["model"] = model_match.group(1).strip()

    # Look for firmware version
    fw_match = re.search(r"(\d+\.\d+\.\d+(?:\.\d+)?)", text_content)
    if fw_match:
        device_info["firmware_version"] = fw_match.group(1)

    # Look for IP address
    ip_match = re.search(r"(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})", text_content)
    if ip_match:
        device_info["ip_address"] = ip_match.group(1)

    # Look for status
    if re.search(r"(?:offline|disconnected|down)", text_content, re.IGNORECASE):
        device_info["status"] = "offline"
    elif re.search(r"(?:online|connected|up)", text_content, re.IGNORECASE):
        device_info["status"] = "online"

    # Only proceed if we found an actual device name
    if not device_info.get("name"):
        return None

    # Generate a pseudo-MAC if needed (based on name)
    if not device_info["mac_address"]:
        device_info["mac_address"] = _generate_pseudo_mac(device_info["name"])

    return device_info


def _extract_mesh_device_from_row(row) -> dict[str, Any] | None:
    """Extract mesh device info from a table row."""
    cells = row.find_all(["td", "th"])
    if len(cells) < 2:
        return None

    text_content = " ".join(cell.get_text(strip=True) for cell in cells)

    # Must have a MAC address to be a mesh device entry
    mac_match = re.search(r"([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}", text_content)
    if not mac_match:
        return None

    device_info: dict[str, Any] = {
        "mac_address": mac_match.group(0).upper().replace("-", ":"),
        "name": None,
        "model": None,
        "firmware_version": None,
        "status": "online",
        "ip_address": None,
    }

    # Try to extract name (usually first column)
    if cells:
        first_cell = cells[0].get_text(strip=True)
        # If first cell doesn't look like a MAC address, use it as name
        if not re.match(r"([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}", first_cell):
            device_info["name"] = first_cell

    # Look for IP in any cell
    for cell in cells:
        cell_text = cell.get_text(strip=True)
        ip_match = re.search(r"(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})", cell_text)
        if ip_match:
            device_info["ip_address"] = ip_match.group(1)
            break

    # Look for model patterns
    model_match = re.search(r"(Cudy\s*[A-Z0-9]+|M[0-9]{4})", text_content, re.IGNORECASE)
    if model_match:
        device_info["model"] = model_match.group(1)

    # Look for firmware version
    fw_match = re.search(r"(\d+\.\d+\.\d+)", text_content)
    if fw_match:
        device_info["firmware_version"] = fw_match.group(1)

    return device_info


def _extract_mesh_from_script(html: str) -> list[dict[str, Any]]:
    """Extract mesh devices from embedded JavaScript data."""
    devices: list[dict[str, Any]] = []

    # Look for JSON-like mesh data in scripts
    # Common patterns: meshNodes = [...], nodes: [...], devices: [...]
    patterns = [
        r"(?:meshNodes|mesh_nodes|nodes)\s*[=:]\s*(\[[\s\S]*?\])\s*[;,]",
        r"(?:satellites|mesh_devices)\s*[=:]\s*(\[[\s\S]*?\])\s*[;,]",
        r"(?:unit_list|mesh_units)\s*[=:]\s*(\[[\s\S]*?\])\s*[;,]",
        r'"nodes"\s*:\s*(\[[\s\S]*?\])',
        r'"devices"\s*:\s*(\[[\s\S]*?\])',
    ]

    for pattern in patterns:
        match = re.search(pattern, html, re.IGNORECASE)
        if match:
            try:
                import json

                data = json.loads(match.group(1))
                if isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict):
                            mac = item.get("mac") or item.get("mac_address") or item.get("macAddress") or ""
                            if mac:
                                devices.append(
                                    {
                                        "mac_address": mac.upper().replace("-", ":"),
                                        "name": item.get("name") or item.get("hostname"),
                                        "model": item.get("model") or item.get("device_model"),
                                        "firmware_version": item.get("firmware")
                                        or item.get("fw_version")
                                        or item.get("version"),
                                        "status": item.get("status", "online"),
                                        "ip_address": item.get("ip") or item.get("ip_address"),
                                    }
                                )
            except (json.JSONDecodeError, ValueError):
                pass

    return devices
